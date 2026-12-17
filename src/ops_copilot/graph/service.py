"""CopilotService：对外统一入口（ask / resume / 历史 / 统计），管理 SQLite Checkpointer 与缓存。"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from ..actions.parser import parse_action_request
from ..config import Settings, load_settings
from ..errors import OpsCopilotError
from ..harness.guardrails import detect_injection, redact_pii, safe_error_message
from ..harness.runtime import normalize_usage
from ..models import ActionProposal, ApprovalDecision, Citation, CopilotResponse, Route, SqlResult, Usage, UserContext
from .builder import compile_graph
from .deps import Dependencies, build_dependencies
from .state import RESET_TOKEN

_CITATION_RE = re.compile(r"\[(POL-[A-Z]+-\d+#\d+)\]")
_RECURSION_LIMIT = 60


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class CopilotService:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        deps: Dependencies | None = None,
        checkpointer: Any | None = None,
    ) -> None:
        self.settings = settings or load_settings()
        self.deps = deps or build_dependencies(self.settings)
        self._lock = threading.RLock()
        self._own_conn: sqlite3.Connection | None = None
        if checkpointer is not None:
            self._saver = checkpointer
        else:
            self.settings.state_dir.mkdir(parents=True, exist_ok=True)
            self._own_conn = sqlite3.connect(str(self.settings.checkpoint_db), check_same_thread=False)
            self._saver = SqliteSaver(self._own_conn)
            setup = getattr(self._saver, "setup", None)
            if callable(setup):
                setup()
        self._graph = compile_graph(self.deps, checkpointer=self._saver)
        self._closed = False

    # ── 公开 API ────────────────────────────────────────────
    def ask(
        self,
        question: str,
        user: UserContext | None = None,
        *,
        thread_id: str | None = None,
        auto_approve: bool | None = None,
        use_cache: bool | None = None,
    ) -> CopilotResponse:
        """提问入口。``auto_approve=None`` 时遇审批动作返回 pending_approval；True/False 自动审批。"""
        question = (question or "").strip()
        user = user or UserContext()
        thread_id = thread_id or f"th-{uuid.uuid4().hex[:12]}"
        run_id = f"run-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        now = time.time()
        if not question:
            return CopilotResponse(
                thread_id=thread_id,
                run_id=run_id,
                status="error",
                error_code="graph.empty_question",
                answer="问题不能为空，请输入您想查询的数据、政策或处置请求。",
            )
        cache_enabled = self.settings.cache_enabled if use_cache is None else bool(use_cache)
        cacheable = (
            cache_enabled
            and len(question) <= 300
            and parse_action_request(question) is None
            and detect_injection(question) is None
        )
        if cacheable:
            payload = self.deps.cache.get(question, user.scope_key)
            if payload is not None:
                return self._response_from_cache(payload, question, thread_id, run_id, now)

        initial: dict[str, Any] = {
            "question": question,
            "user": user.model_dump(mode="json"),
            "thread_id": thread_id,
            "run_id": run_id,
            "started_at": now,
            "route": "",
            "sub_intents": [],
            "analytics_question": None,
            "policy_question": None,
            "sql_plan": None,
            "plan_source": "rule",
            "sql": None,
            "sql_result": None,
            "sql_answer": None,
            "policy_hits": [],
            "policy_answer": None,
            "draft_answer": None,
            "draft_source": "rule",
            "critic": None,
            "revision": 0,
            "action_request": None,
            "action": None,
            "approval": None,
            "final_answer": None,
            "refusal_reason": None,
            "warnings": [RESET_TOKEN],
            "usage": {RESET_TOKEN: True},
        }
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": _RECURSION_LIMIT}
        with self._lock:
            try:
                result = self._graph.invoke(initial, config)
                if "__interrupt__" in result:
                    if auto_approve is None:
                        return self._pending_response(result, thread_id, run_id, now)
                    decision = {
                        "approved": bool(auto_approve),
                        "approver_id": "auto-approver",
                        "approver_role": "manager",
                        "comment": "auto_approve",
                        "decided_at": _now_iso(),
                    }
                    result = self._graph.invoke(Command(resume=decision), config)
                response = self._to_response(result, thread_id, run_id, now)
            except OpsCopilotError as exc:
                return self._error_response(exc, thread_id, run_id, now, config)
            except Exception as exc:  # noqa: BLE001 - 对外返回结构化错误，避免服务崩溃
                return self._error_response(exc, thread_id, run_id, now, config)
            if cacheable and self._is_cacheable(response):
                self.deps.cache.set(question, user.scope_key, self._cache_payload(response))
            return response

    def resume(
        self,
        thread_id: str,
        *,
        approved: bool,
        approver: UserContext | None = None,
        comment: str = "",
    ) -> CopilotResponse:
        """恢复被 interrupt 挂起的审批：仅 manager 可审批；批准后幂等执行，拒绝则标记 rejected。"""
        approver = approver or UserContext(user_id="manager-demo", role="manager")
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": _RECURSION_LIMIT}
        started = time.time()
        with self._lock:
            snapshot = self._graph.get_state(config)
            values: dict[str, Any] = dict(snapshot.values or {})
            if not snapshot.next:
                return CopilotResponse(
                    thread_id=thread_id,
                    run_id=str(values.get("run_id") or f"run-{uuid.uuid4().hex[:8]}"),
                    status="error",
                    route=str(values.get("route") or "action"),
                    error_code="graph.no_pending_approval",
                    answer="当前会话没有待审批的操作（可能已处理或已过期），无需重复审批。",
                )
            proposal = ActionProposal.model_validate(values["action"]) if values.get("action") else None
            run_id = str(values.get("run_id") or f"run-{uuid.uuid4().hex[:8]}")
            if approver.role.value != "manager":
                return CopilotResponse(
                    thread_id=thread_id,
                    run_id=run_id,
                    status="error",
                    route=Route.ACTION.value,
                    action=proposal,
                    error_code="action.approval_forbidden",
                    answer=(
                        f"仅 manager 角色可审批写操作（当前角色：{approver.role.value}）。"
                        f"动作 {proposal.action_id if proposal else '-'} 仍处于待审批状态，未执行。"
                    ),
                    warnings=["approval_forbidden"],
                )
            decision = ApprovalDecision(
                approved=bool(approved),
                approver_id=approver.user_id,
                approver_role=approver.role.value,
                comment=redact_pii(comment or ""),
                decided_at=_now_iso(),
            ).model_dump(mode="json")
            try:
                result = self._graph.invoke(Command(resume=decision), config)
                if "__interrupt__" in result:  # 理论上不会再次中断
                    return self._pending_response(result, thread_id, run_id, started)
                return self._to_response(result, thread_id, run_id, values.get("started_at") or started)
            except OpsCopilotError as exc:
                return self._error_response(exc, thread_id, run_id, started, config)
            except Exception as exc:  # noqa: BLE001
                return self._error_response(exc, thread_id, run_id, started, config)

    def history(self, thread_id: str) -> list[dict[str, Any]]:
        config = {"configurable": {"thread_id": thread_id}}
        snapshot = self._graph.get_state(config)
        return list((snapshot.values or {}).get("history") or [])

    def snapshot(self, thread_id: str) -> dict[str, Any]:
        """返回某线程最新 checkpoint 状态（调试 / 评测 / 审计用，只读）。"""
        config = {"configurable": {"thread_id": thread_id}}
        try:
            snapshot = self._graph.get_state(config)
        except Exception:  # noqa: BLE001
            return {}
        return dict(snapshot.values or {})

    def cache_stats(self) -> dict[str, Any]:
        return self.deps.cache.snapshot_stats()

    def action_stats(self) -> dict[str, Any]:
        return self.deps.actions.stats()

    def recent_actions(self, limit: int = 10) -> list[dict[str, Any]]:
        return [a.model_dump(mode="json") for a in self.deps.actions.recent(limit)]

    def warehouse_health(self, *, full: bool = False) -> dict[str, Any]:
        return self.deps.warehouse.health(full=full)

    def trace(self, run_id: str) -> list[dict[str, Any]]:
        return self.deps.tracer.load(run_id)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.deps.close()
        if self._own_conn is not None:
            try:
                self._own_conn.close()
            except Exception:  # noqa: BLE001
                pass

    def __enter__(self) -> CopilotService:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ── 响应构造 ────────────────────────────────────────────
    def _is_cacheable(self, response: CopilotResponse) -> bool:
        return (
            response.status == "completed"
            and response.route in (Route.ANALYTICS.value, Route.POLICY.value, Route.HYBRID.value)
            and not response.refused
            and bool(response.answer)
        )

    @staticmethod
    def _cache_payload(response: CopilotResponse) -> dict[str, Any]:
        return {
            "route": response.route,
            "answer": response.answer,
            "citations": [c.model_dump(mode="json") for c in response.citations],
            "sql": response.sql,
            "sql_result": response.sql_result.model_dump(mode="json") if response.sql_result else None,
            "critic": (
                response.critic.model_dump(mode="json") if hasattr(response.critic, "model_dump") else response.critic
            ),
            "warnings": response.warnings,
        }

    def _response_from_cache(
        self, payload: dict[str, Any], question: str, thread_id: str, run_id: str, started: float
    ) -> CopilotResponse:
        citations = [Citation.model_validate(c) for c in payload.get("citations") or []]
        sql_result = SqlResult.model_validate(payload["sql_result"]) if payload.get("sql_result") else None
        elapsed = round((time.time() - started) * 1000, 1)
        return CopilotResponse(
            thread_id=thread_id,
            run_id=run_id,
            status="completed",
            route=str(payload.get("route") or Route.REFUSE.value),
            answer=payload.get("answer") or "",
            citations=citations,
            sql=payload.get("sql"),
            sql_result=sql_result,
            warnings=list(payload.get("warnings") or []),
            cached=True,
            critic=payload.get("critic"),
            usage=Usage(cache_hit=True, elapsed_ms=elapsed),
            trace_path=None,
        )

    def _pending_response(
        self, result: dict[str, Any], thread_id: str, run_id: str, started_at: float
    ) -> CopilotResponse:
        interrupts = result.get("__interrupt__") or []
        payload = getattr(interrupts[0], "value", None) if interrupts else None
        payload = payload if isinstance(payload, dict) else {}
        proposal = ActionProposal.model_validate(result["action"]) if result.get("action") else None
        summary = payload.get("summary") or (proposal.action_id if proposal else "写操作")
        answer = (
            "⏳ 该操作需要人工审批后才能执行：\n"
            f"{summary}\n"
            f"动作编号：{proposal.action_id if proposal else '-'}；状态：pending_approval（尚未执行任何写操作）。\n"
            f"请由 manager 角色调用 resume(thread_id=\"{thread_id}\", approved=true/false) 完成审批。"
        )
        usage = self._usage_from_state(result, started_at)
        return CopilotResponse(
            thread_id=thread_id,
            run_id=run_id,
            status="pending_approval",
            route=str(result.get("route") or Route.ACTION.value),
            answer=answer,
            action=proposal,
            usage=usage,
            warnings=list(result.get("warnings") or []),
            trace_path=self._trace_path(run_id),
        )

    def _to_response(
        self, state: dict[str, Any], thread_id: str, run_id: str, started_at: float | None
    ) -> CopilotResponse:
        route = str(state.get("route") or Route.REFUSE.value)
        answer = str(state.get("final_answer") or state.get("draft_answer") or "")
        hits = state.get("policy_hits") or []
        citations: list[Citation] = []
        if hits:
            cited = set(_CITATION_RE.findall(answer))
            selected = [h for h in hits if h.get("chunk_id") in cited] or hits[:2]
            citations = [
                Citation(
                    doc_id=h["doc_id"],
                    chunk_id=h["chunk_id"],
                    title=h["title"],
                    section=h.get("section") or "",
                    score=float(h.get("score") or 0.0),
                    rerank_score=float(h.get("rerank_score") or 0.0),
                    snippet=h.get("snippet") or "",
                )
                for h in selected
            ]
        proposal = ActionProposal.model_validate(state["action"]) if state.get("action") else None
        approval = ApprovalDecision.model_validate(state["approval"]) if state.get("approval") else None
        sql_result = SqlResult.model_validate(state["sql_result"]) if state.get("sql_result") else None
        critic = state.get("critic")
        if isinstance(critic, dict):
            critic = {k: v for k, v in critic.items() if k != "revision"}
        usage = self._usage_from_state(state, state.get("started_at") or started_at)
        return CopilotResponse(
            thread_id=thread_id,
            run_id=run_id,
            status="completed",
            route=route,
            answer=answer,
            citations=citations,
            sql=state.get("sql"),
            sql_result=sql_result,
            action=proposal,
            approval=approval,
            usage=usage,
            warnings=[str(w) for w in (state.get("warnings") or [])],
            cached=False,
            critic=critic,
            refusal_reason=state.get("refusal_reason"),
            trace_path=self._trace_path(run_id),
        )

    def _usage_from_state(self, state: dict[str, Any], started_at: float | None) -> Usage:
        raw = normalize_usage(state.get("usage"))
        elapsed = round((time.time() - float(started_at)) * 1000, 1) if started_at else 0.0
        return Usage(
            steps=int(raw.get("steps", 0)),
            tool_calls=int(raw.get("tool_calls", 0)),
            llm_calls=int(raw.get("llm_calls", 0)),
            prompt_tokens=int(raw.get("prompt_tokens", 0)),
            completion_tokens=int(raw.get("completion_tokens", 0)),
            cost_cny=round(float(raw.get("cost_cny", 0.0)), 6),
            elapsed_ms=elapsed,
            cache_hit=False,
        )

    def _trace_path(self, run_id: str) -> str | None:
        path = self.deps.tracer.path_for(run_id)
        return str(path) if path.exists() else None

    def _error_response(
        self,
        exc: Exception,
        thread_id: str,
        run_id: str,
        started_at: float,
        config: dict[str, Any],
    ) -> CopilotResponse:
        code = exc.code if isinstance(exc, OpsCopilotError) else "graph.internal_error"
        if isinstance(exc, OpsCopilotError):
            message = safe_error_message(exc)
        else:
            message = f"{type(exc).__name__}: {str(exc)[:200]}"
        values: dict[str, Any] = {}
        try:
            values = dict(self._graph.get_state(config).values or {})
        except Exception:  # noqa: BLE001
            pass
        usage = self._usage_from_state(values, values.get("started_at") or started_at) if values else Usage(
            elapsed_ms=round((time.time() - started_at) * 1000, 1)
        )
        proposal = None
        if values.get("action"):
            try:
                proposal = ActionProposal.model_validate(values["action"])
            except Exception:  # noqa: BLE001
                proposal = None
        return CopilotResponse(
            thread_id=thread_id,
            run_id=run_id,
            status="error",
            route=str(values.get("route") or ""),
            answer=f"处理失败（{code}）：{message}",
            action=proposal,
            usage=usage,
            warnings=[str(w) for w in (values.get("warnings") or [])],
            error_code=code,
            trace_path=self._trace_path(run_id),
        )


__all__ = ["CopilotService", "build_dependencies"]
