"""动作审计存储（SQLite）：预占 → 审批 → 执行，全链路留痕 + 幂等约束。

幂等规则：
1. 同一 ``action_id``（订单 + 动作类型 + 金额 + 工单类型 + 会话）重复提交返回已有记录；
2. 同一订单 30 日内的补偿 / 退款（pending / approved / executed）只允许一次；
3. 被拒绝（rejected）的记录不占用额度，可重新发起。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..errors import ActionError, ApprovalError
from ..models import ActionProposal

_IDEMPOTENT_TYPES = ("coupon_compensation", "refund")
_ACTIVE_STATUSES = ("pending_approval", "approved", "executed")


def _now_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).astimezone()
    return dt.isoformat(timespec="seconds")


def build_action_id(order_id: int, action_type: str, amount_cny: float, ticket_type: str | None, thread_id: str) -> str:
    raw = f"{order_id}:{action_type}:{amount_cny:.2f}:{ticket_type or '-'}:{thread_id}"
    return "ACT-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12].upper()


class ActionStore:
    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = ":memory:" if db_path is None else str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS actions (
                action_id TEXT PRIMARY KEY,
                thread_id TEXT NOT NULL,
                order_id INTEGER NOT NULL,
                action_type TEXT NOT NULL,
                amount_cny REAL NOT NULL,
                ticket_type TEXT,
                status TEXT NOT NULL,
                risk_level TEXT,
                reason TEXT,
                policy_refs TEXT,
                order_snapshot TEXT,
                idempotency_key TEXT,
                requested_by TEXT,
                approver_id TEXT,
                approver_role TEXT,
                comment TEXT,
                created_ts REAL NOT NULL,
                created_at TEXT NOT NULL,
                decided_at TEXT,
                executed_at TEXT
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_actions_order ON actions(order_id, action_type, status, created_ts)"
        )
        self._conn.commit()

    # ── 写入 ────────────────────────────────────────────────
    def reserve(
        self,
        proposal: ActionProposal,
        *,
        thread_id: str,
        requested_by: str,
        now: float | None = None,
        cooldown_days: int = 30,
    ) -> tuple[ActionProposal, bool]:
        """预占一条待审批动作；若命中幂等 / 频次约束则返回已有记录且 created=False。"""
        ts = float(now if now is not None else time.time())
        with self._lock:
            existing = self.get(proposal.action_id)
            if existing is not None:
                return existing, False
            if proposal.action_type in _IDEMPOTENT_TYPES:
                cutoff = ts - cooldown_days * 86400
                row = self._conn.execute(
                    """
                    SELECT * FROM actions
                    WHERE order_id = ? AND action_type = ? AND status IN (?,?,?) AND created_ts >= ?
                    ORDER BY created_ts DESC LIMIT 1
                    """,
                    (proposal.order_id, proposal.action_type, *_ACTIVE_STATUSES, cutoff),
                ).fetchone()
                if row is not None:
                    return self._row_to_proposal(row), False
            record = proposal.model_copy(update={"status": "pending_approval"})
            self._conn.execute(
                """
                INSERT INTO actions (
                    action_id, thread_id, order_id, action_type, amount_cny, ticket_type, status, risk_level,
                    reason, policy_refs, order_snapshot, idempotency_key, requested_by, created_ts, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    record.action_id,
                    thread_id,
                    record.order_id,
                    record.action_type,
                    float(record.amount_cny),
                    record.ticket_type,
                    record.status,
                    record.risk_level,
                    record.reason,
                    json.dumps(record.policy_refs, ensure_ascii=False),
                    json.dumps(record.order_snapshot, ensure_ascii=False, default=str),
                    record.idempotency_key,
                    requested_by,
                    ts,
                    _now_iso(ts),
                ),
            )
            self._conn.commit()
            return record, True

    def decide(
        self,
        action_id: str,
        *,
        approved: bool,
        approver_id: str,
        approver_role: str,
        comment: str = "",
        now: float | None = None,
    ) -> ActionProposal:
        ts = float(now if now is not None else time.time())
        with self._lock:
            current = self.get(action_id)
            if current is None:
                raise ActionError(f"动作不存在：{action_id}", details={"action_id": action_id})
            if current.status != "pending_approval":
                raise ApprovalError(f"动作当前状态为 {current.status}，不能重复审批", details={"action_id": action_id})
            status = "approved" if approved else "rejected"
            self._conn.execute(
                "UPDATE actions SET status = ?, approver_id = ?, approver_role = ?, comment = ?, "
                "decided_at = ? WHERE action_id = ?",
                (status, approver_id, approver_role, comment, _now_iso(ts), action_id),
            )
            self._conn.commit()
            updated = self.get(action_id)
            assert updated is not None
            return updated

    def mark_executed(self, action_id: str, *, now: float | None = None) -> ActionProposal:
        ts = float(now if now is not None else time.time())
        with self._lock:
            current = self.get(action_id)
            if current is None:
                raise ActionError(f"动作不存在：{action_id}", details={"action_id": action_id})
            if current.status != "approved":
                raise ApprovalError(
                    f"只有已批准的动作才可执行（当前：{current.status}）", details={"action_id": action_id}
                )
            self._conn.execute(
                "UPDATE actions SET status = 'executed', executed_at = ? WHERE action_id = ?",
                (_now_iso(ts), action_id),
            )
            self._conn.commit()
            updated = self.get(action_id)
            assert updated is not None
            return updated

    # ── 查询 ────────────────────────────────────────────────
    def get(self, action_id: str) -> ActionProposal | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM actions WHERE action_id = ?", (action_id,)).fetchone()
            return self._row_to_proposal(row) if row is not None else None

    def recent(self, limit: int = 20) -> list[ActionProposal]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM actions ORDER BY created_ts DESC LIMIT ?", (int(limit),)
            ).fetchall()
            return [self._row_to_proposal(r) for r in rows]

    def history_for_order(self, order_id: int) -> list[ActionProposal]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM actions WHERE order_id = ? ORDER BY created_ts DESC", (int(order_id),)
            ).fetchall()
            return [self._row_to_proposal(r) for r in rows]

    def detail(self, action_id: str) -> dict[str, Any] | None:
        """包含审批人 / 时间的完整审计记录（供审计与 UI 展示）。"""
        with self._lock:
            row = self._conn.execute("SELECT * FROM actions WHERE action_id = ?", (action_id,)).fetchone()
            return dict(row) if row is not None else None

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) FROM actions").fetchone()[0]
            by_status = {
                r["status"]: r["c"]
                for r in self._conn.execute("SELECT status, COUNT(*) AS c FROM actions GROUP BY status")
            }
            by_type = {
                r["action_type"]: r["c"]
                for r in self._conn.execute("SELECT action_type, COUNT(*) AS c FROM actions GROUP BY action_type")
            }
            return {"total": total, "by_status": by_status, "by_type": by_type}

    @staticmethod
    def _row_to_proposal(row: sqlite3.Row) -> ActionProposal:
        data = dict(row)
        return ActionProposal(
            action_id=data["action_id"],
            action_type=data["action_type"],
            order_id=int(data["order_id"]),
            amount_cny=float(data["amount_cny"]),
            ticket_type=data.get("ticket_type"),
            reason=data.get("reason") or "",
            risk_level=data.get("risk_level") or "normal",
            requires_approval=True,
            policy_refs=json.loads(data.get("policy_refs") or "[]"),
            idempotency_key=data.get("idempotency_key") or "",
            status=data["status"],
            order_snapshot=json.loads(data.get("order_snapshot") or "{}"),
        )

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass


def cooldown_cutoff(days: int = 30, now: float | None = None) -> float:
    base = datetime.fromtimestamp(now if now is not None else time.time(), tz=timezone.utc)
    return (base - timedelta(days=days)).timestamp()
