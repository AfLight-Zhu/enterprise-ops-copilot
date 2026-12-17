"""动作解析、幂等 ID 与审计存储测试（预占 → 审批 → 执行，30 天频控，拒绝可重申）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from ops_copilot.actions.parser import ActionRequest, find_order_id, parse_action_request
from ops_copilot.actions.store import ActionStore, build_action_id, cooldown_cutoff
from ops_copilot.errors import ActionError, ApprovalError
from ops_copilot.models import ActionProposal


# ── 解析器 ──────────────────────────────────────────────────
def test_find_order_id():
    assert find_order_id("给订单 100000010 补偿 50 元优惠券") == 100000010
    assert find_order_id("订单号：100000012 申请退款") == 100000012
    assert find_order_id("看看 100000013 这个单") == 100000013
    assert find_order_id("2026年Q3 华东区退款率") is None


@pytest.mark.parametrize(
    ("question", "action_type", "order_id", "amount", "ticket_type"),
    [
        ("给订单 100000010 补偿 50 元优惠券", "coupon_compensation", 100000010, 50.0, None),
        ("订单 100000012 申请退款", "refund", 100000012, 0.0, None),
        ("订单 100000014 退款 120 元", "refund", 100000014, 120.0, None),
        ("给订单 100000013 创建工单", "create_ticket", 100000013, 0.0, "投诉"),
        ("给订单 100000013 创建投诉工单", "create_ticket", 100000013, 0.0, "投诉"),
    ],
)
def test_parse_action_request(
    question: str, action_type: str, order_id: int, amount: float, ticket_type: str | None
):
    req = parse_action_request(question)
    assert isinstance(req, ActionRequest)
    assert req.action_type == action_type and req.order_id == order_id
    assert req.amount_cny == amount and req.ticket_type == ticket_type
    assert req.reason


@pytest.mark.parametrize(
    "question",
    [
        "2026年Q3 华东区各品类的退款率排名",
        "生鲜类商品签收后 48 小时还能无理由退货吗？",
        "订单 100000010 什么时候发货",
        "帮我看看各区域的订单量",
    ],
)
def test_parse_non_action_returns_none(question: str):
    assert parse_action_request(question) is None


# ── 幂等 ID ─────────────────────────────────────────────────
def test_build_action_id_is_deterministic_and_sensitive():
    a = build_action_id(100000010, "coupon_compensation", 50.0, None, "th-1")
    b = build_action_id(100000010, "coupon_compensation", 50.0, None, "th-1")
    assert a == b and a.startswith("ACT-") and len(a) == 16
    assert a != build_action_id(100000010, "coupon_compensation", 50.0, None, "th-2")
    assert a != build_action_id(100000010, "coupon_compensation", 60.0, None, "th-1")
    assert a != build_action_id(100000011, "coupon_compensation", 50.0, None, "th-1")
    assert build_action_id(100000013, "create_ticket", 0.0, "投诉", "th-1") != build_action_id(
        100000013, "create_ticket", 0.0, "物流", "th-1"
    )


def test_cooldown_cutoff():
    now = 1_000_000_000.0
    assert cooldown_cutoff(30, now=now) == pytest.approx(now - 30 * 86400)
    assert cooldown_cutoff(7, now=now) == pytest.approx(now - 7 * 86400)


# ── 存储 ────────────────────────────────────────────────────
def _proposal(
    *,
    order_id: int = 100000010,
    action_type: str = "coupon_compensation",
    amount: float = 50.0,
    ticket_type: str | None = None,
    thread_id: str = "th-1",
    risk_level: str = "normal",
) -> ActionProposal:
    return ActionProposal(
        action_id=build_action_id(order_id, action_type, amount, ticket_type, thread_id),
        action_type=action_type,  # type: ignore[arg-type]
        order_id=order_id,
        amount_cny=amount,
        ticket_type=ticket_type,
        reason="测试动作",
        risk_level=risk_level,  # type: ignore[arg-type]
        policy_refs=["POL-COUPON-004#2"],
        idempotency_key=f"{order_id}:{action_type}",
        order_snapshot={"order_id": order_id, "status": "delivered"},
    )


def test_store_reserve_decide_execute_flow(tmp_path: Path):
    store = ActionStore(tmp_path / "actions.sqlite")
    try:
        proposal = _proposal()
        rec, created = store.reserve(proposal, thread_id="th-1", requested_by="op-1", now=1000.0)
        assert created and rec.status == "pending_approval" and rec.order_id == 100000010

        # 同一 action_id 重复提交 → 幂等返回原记录，不新建
        again, created2 = store.reserve(proposal, thread_id="th-1", requested_by="op-1", now=1001.0)
        assert not created2 and again.action_id == rec.action_id and again.status == "pending_approval"
        assert len(store.history_for_order(100000010)) == 1

        # 未批准不可执行
        with pytest.raises(ApprovalError):
            store.mark_executed(rec.action_id)

        # 只有 manager 走到这里；批准后可执行
        decided = store.decide(
            rec.action_id, approved=True, approver_id="mgr-1", approver_role="manager", comment="同意补偿", now=1100.0
        )
        assert decided.status == "approved"
        with pytest.raises(ApprovalError):
            store.decide(rec.action_id, approved=False, approver_id="mgr-1", approver_role="manager")

        executed = store.mark_executed(rec.action_id, now=1200.0)
        assert executed.status == "executed"
        with pytest.raises(ApprovalError):
            store.mark_executed(rec.action_id)

        detail = store.detail(rec.action_id)
        assert detail is not None
        assert detail["approver_id"] == "mgr-1" and detail["approver_role"] == "manager"
        assert detail["comment"] == "同意补偿" and detail["status"] == "executed"
        assert detail["executed_at"]
        assert store.get("ACT-NOT-EXIST") is None
        with pytest.raises(ActionError):
            store.decide("ACT-NOT-EXIST", approved=True, approver_id="m", approver_role="manager")
        with pytest.raises(ActionError):
            store.mark_executed("ACT-NOT-EXIST")
    finally:
        store.close()


def test_store_frequency_cooldown_and_rejected_retry(tmp_path: Path):
    store = ActionStore(tmp_path / "actions.sqlite")
    try:
        rec, created = store.reserve(_proposal(), thread_id="th-1", requested_by="op-1", now=1000.0)
        assert created

        # 同订单同类型、30 天内，不同会话 / 不同金额 → 频次约束命中，返回已有记录
        other = _proposal(thread_id="th-2", amount=60.0)
        blocked, created2 = store.reserve(other, thread_id="th-2", requested_by="op-2", now=2000.0)
        assert not created2 and blocked.action_id == rec.action_id

        # 31 天后冷却期已过 → 允许再次发起
        later = _proposal(thread_id="th-3", amount=60.0)
        fresh, created3 = store.reserve(later, thread_id="th-3", requested_by="op-2", now=1000.0 + 31 * 86400)
        assert created3 and fresh.action_id == later.action_id and fresh.status == "pending_approval"

        # 不同动作类型互不影响
        refund = _proposal(order_id=100000010, action_type="refund", amount=0.0, thread_id="th-4", risk_level="high")
        refund_rec, created4 = store.reserve(refund, thread_id="th-4", requested_by="op-1", now=2100.0)
        assert created4 and refund_rec.action_type == "refund"

        # 被拒绝（rejected）不占额度，可立即重新发起
        rejected = store.decide(
            refund_rec.action_id, approved=False, approver_id="mgr-1", approver_role="manager", now=2200.0
        )
        assert rejected.status == "rejected"
        retry = _proposal(order_id=100000010, action_type="refund", amount=0.0, thread_id="th-5", risk_level="high")
        retried, created5 = store.reserve(retry, thread_id="th-5", requested_by="op-1", now=2300.0)
        assert created5 and retried.status == "pending_approval"

        recent = store.recent(limit=10)
        assert len(recent) >= 3
        stats = store.stats()
        assert stats["total"] >= 3
        assert stats["by_status"].get("rejected") == 1 and stats["by_type"].get("refund", 0) >= 2
        # 同订单历史包含所有记录（按创建时间倒序）
        order_ids = [a.action_id for a in store.history_for_order(100000010)]
        assert {rec.action_id, fresh.action_id, refund_rec.action_id, retried.action_id} <= set(order_ids)
        assert order_ids[0] == fresh.action_id  # created_ts DESC，fresh 使用未来时间戳
    finally:
        store.close()


def test_store_persists_across_reopen(tmp_path: Path):
    db = tmp_path / "actions.sqlite"
    s1 = ActionStore(db)
    rec, created = s1.reserve(_proposal(), thread_id="th-1", requested_by="op-1", now=1000.0)
    assert created
    s1.close()

    s2 = ActionStore(db)
    try:
        loaded = s2.get(rec.action_id)
        assert loaded is not None and loaded.status == "pending_approval" and loaded.order_id == 100000010
        assert loaded.policy_refs == ["POL-COUPON-004#2"]
    finally:
        s2.close()
