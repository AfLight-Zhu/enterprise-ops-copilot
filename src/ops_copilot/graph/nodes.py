"""LangGraph 节点实现：路由、并行分析/检索、反思修订、人工审批与幂等执行。

每个节点都：① 进入前检查 Harness 预算并计 1 步；② 用 Tracer 记录 span；
③ 只返回状态增量（不修改入参）。节点本身不直接调用模型或数据库，而是通过
``deps.runtime``（预算 / 重试 / 熔断 / Trace）与 ``deps.<component>`` 完成。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from ..actions.parser import ActionRequest, parse_action_request
from ..actions.store import build_action_id
from ..errors import OpsCopilotError
from ..harness.guardrails import classify_action_risk, detect_injection, redact_pii
from ..harness.runtime import check_budget
from ..llm.tasks import (
    answer_policy as answer_policy_task,
)
from ..llm.tasks import (
    deterministic_hybrid_answer,
    deterministic_policy_answer,
    deterministic_sql_answer,
    llm_critique,
    plan_query,
)
from ..llm.tasks import (
    summarize_sql as summarize_sql_task,
)
from ..llm.tasks import (
    synthesize_hybrid as synthesize_hybrid_task,
)
from ..models import ActionProposal, QueryPlan, Route, UserContext
from ..semantic.parser import normalize_text
from .deps import Dependencies
from .state import CopilotState

_ACTION_LABELS = {"coupon_compensation": "优惠券补偿", "refund": "订单退款", "create_ticket": "创建售后工单"}
_POLICY_MARKERS = (
    "政策", "规则", "规定", "制度", "标准", "流程", "条件", "时限", "期限", "权益",
    "多久", "几天", "几小时", "多少小时", "多少天", "还能", "能否", "可以吗", "吗？", "吗?",
    "怎么办", "怎么处理", "怎么赔", "如何", "谁审批", "谁负责", "需要谁", "主管", "经理", "复核", "风控",
    "脱敏", "隐私", "发票", "价保", "会员", "积分", "工单分级", "响应时间", "赔付", "退多少",
    "处罚", "扣分", "考核", "适用", "除外", "审批", "优惠券", "补偿", "退货", "运费", "差价",
    "到账", "上限", "资格", "承担", "举证", "凭证", "材料", "申诉", "留痕", "审计",
    "口径", "定义", "怎么算", "计算公式", "是否支持", "怎么退", "能退",
)
_NUM_RE = re.compile(r"(-?\d[\d,]*(?:\.\d+)?)\s*(%)?")

NODE_NAMES: tuple[str, ...] = (
    "triage",
    "analytics_plan",
    "guard_execute",
    "summarize_sql",
    "retrieve_policy",
    "answer_policy",
    "policy_sync",
    "synthesize_hybrid",
    "prepare_action",
    "await_approval",
    "execute_action",
    "critic",
    "revise",
    "finalize",
)


def _has_policy_intent(question: str) -> bool:
    q = normalize_text(question)
    return any(marker in q for marker in _POLICY_MARKERS)


def _action_label(action_type: str) -> str:
    return _ACTION_LABELS.get(action_type, action_type)


def _refusal(message: str, reason: str, *, usage: dict[str, Any]) -> dict[str, Any]:
    return {
        "refusal_reason": reason,
        "draft_answer": message,
        "draft_source": "rule",
        "usage": usage,
    }


def _extract_numbers(text: str) -> list[float]:
    out: list[float] = []
    for token, pct in _NUM_RE.findall(text or ""):
        try:
            value = float(token.replace(",", ""))
        except ValueError:
            continue
        out.append(value / 100.0 if pct else value)
    return out


def numbers_traceable(answer: str, plan: QueryPlan | dict[str, Any], result: dict[str, Any], layer: Any) -> bool:
    """校验回答中的数字是否能在一等指标的结果值中找到依据（容差 2%）。"""
    try:
        plan_obj = plan if isinstance(plan, QueryPlan) else QueryPlan.model_validate(plan)
    except Exception:  # noqa: BLE001
        return False
    if not plan_obj.metrics:
        return False
    metric_name = plan_obj.metrics[0]
    metric = layer.metric(metric_name)
    targets: list[float] = []
    for row in (result.get("rows") or [])[:10]:
        value = row.get(metric_name)
        if isinstance(value, int | float) and not isinstance(value, bool):
            targets.append(float(value))
            if metric.format == "percent":
                targets.append(float(value) * 100)
    if not targets:
        return False
    for num in _extract_numbers(answer):
        for target in targets:
            if abs(num - target) <= max(0.02, abs(target) * 0.02):
                return True
    return False


def make_nodes(deps: Dependencies) -> dict[str, Callable[[CopilotState], dict[str, Any]]]:
    settings = deps.settings
    layer = deps.layer

    # ── 路由 ────────────────────────────────────────────────
    def triage(state: CopilotState) -> dict[str, Any]:
        check_budget(state, settings, extra_steps=1)
        q = normalize_text(state["question"])
        run_id = state.get("run_id") or "run"
        with deps.tracer.span(run_id, "triage", kind="node", question=redact_pii(q)[:100]) as ctx:
            if detect_injection(q):
                ctx["attributes"]["route"] = Route.REFUSE.value
                return {
                    "route": Route.REFUSE.value,
                    "sub_intents": [],
                    "refusal_reason": "prompt_injection",
                    "draft_answer": (
                        "抱歉，该请求包含试图绕过系统规则或越权的指令，我不能执行。"
                        "我可以帮您查询经营数据、解释平台政策，或在审批流程内发起补偿 / 退款 / 工单。"
                    ),
                    "draft_source": "rule",
                    "usage": {"steps": 1},
                    "warnings": ["prompt_injection_detected"],
                }
            action_req = parse_action_request(q)
            if action_req is not None:
                ctx["attributes"]["route"] = Route.ACTION.value
                return {
                    "route": Route.ACTION.value,
                    "sub_intents": ["action"],
                    "action_request": asdict(action_req),
                    "usage": {"steps": 1},
                }
            previous = state.get("last_sql_plan")
            plan = deps.parser.parse(q, today=deps.today_date(), previous_plan=previous)
            policy_intent = _has_policy_intent(q)
            if plan is not None and policy_intent:
                clauses = [c.strip() for c in re.split(r"[？?；;。]", q) if c.strip()]
                analytics_q = next(
                    (c for c in clauses if deps.parser.parse(c, today=deps.today_date()) is not None), q
                )
                others = [c for c in clauses if c != analytics_q]
                policy_q = "；".join(others) if others else q
                if not _has_policy_intent(policy_q):
                    policy_q = q
                ctx["attributes"]["route"] = Route.HYBRID.value
                return {
                    "route": Route.HYBRID.value,
                    "sub_intents": ["analytics", "policy"],
                    "analytics_question": analytics_q,
                    "policy_question": policy_q,
                    "usage": {"steps": 1},
                }
            if plan is not None:
                ctx["attributes"]["route"] = Route.ANALYTICS.value
                return {
                    "route": Route.ANALYTICS.value,
                    "sub_intents": ["analytics"],
                    "analytics_question": q,
                    "usage": {"steps": 1},
                }
            if policy_intent:
                ctx["attributes"]["route"] = Route.POLICY.value
                return {
                    "route": Route.POLICY.value,
                    "sub_intents": ["policy"],
                    "policy_question": q,
                    "usage": {"steps": 1},
                }
            ctx["attributes"]["route"] = Route.REFUSE.value
            return {
                "route": Route.REFUSE.value,
                "sub_intents": [],
                "refusal_reason": "unsupported_intent",
                "draft_answer": (
                    "我可以帮您：① 查询经营数据（如“2026年Q3 华东区各品类退款率”）；"
                    "② 解答售后 / 平台政策（如“生鲜超过 48 小时还能退货吗”）；"
                    "③ 在审批流程内发起订单补偿、退款或工单。请补充具体问题。"
                ),
                "draft_source": "rule",
                "usage": {"steps": 1},
            }

    # ── 数据分析分支 ─────────────────────────────────────────
    def analytics_plan(state: CopilotState) -> dict[str, Any]:
        check_budget(state, settings, extra_steps=1)
        question = state.get("analytics_question") or state["question"]
        previous = state.get("last_sql_plan") if state.get("route") == Route.ANALYTICS.value else None
        with deps.tracer.span(state.get("run_id") or "run", "analytics_plan", kind="node") as ctx:
            result = plan_query(
                question,
                layer=layer,
                parser=deps.parser,
                llm=deps.llm,
                runtime=deps.runtime,
                state=dict(state),
                today=deps.today_date(),
                previous_plan=previous,
            )
            ctx["attributes"]["source"] = result.source
            if result.value is not None:
                ctx["attributes"]["metrics"] = ",".join(result.value.metrics)
        usage: dict[str, Any] = {"steps": 1, **result.usage}
        if result.value is None:
            return {
                "sql_plan": None,
                "refusal_reason": "unresolved_analytics_plan",
                "draft_answer": (
                    "未能从问题中识别到可查询的指标，请补充指标（如销售额、退款率、订单量、延迟发货率）与维度。"
                ),
                "draft_source": "rule",
                "usage": usage,
                "warnings": result.warnings,
            }
        return {
            "sql_plan": result.value.to_dict(),
            "plan_source": result.source,
            "usage": usage,
            "warnings": result.warnings,
        }

    def guard_execute(state: CopilotState) -> dict[str, Any]:
        check_budget(state, settings, extra_steps=1)
        plan = QueryPlan.model_validate(state["sql_plan"])
        sql = layer.build_sql(plan)
        user = UserContext.model_validate(state["user"])
        with deps.tracer.span(state.get("run_id") or "run", "guard_execute", kind="node") as ctx:
            outcome = deps.runtime.call_tool(state, "warehouse_query", sql=sql, regions=user.regions)
            if not outcome.ok:
                raise OpsCopilotError(outcome.error or "SQL 执行失败", code=outcome.code or "warehouse.query_failed")
            guard = outcome.value["guard"]
            result = outcome.value["result"]
            ctx["attributes"].update(
                {
                    "rows": result.get("row_count"),
                    "elapsed_ms": result.get("elapsed_ms"),
                    "rls": guard.get("applied_rls"),
                    "tables": ",".join(guard.get("tables") or []),
                }
            )
        return {"sql": guard["sql"], "sql_result": result, "usage": {"steps": 1, "tool_calls": 1}}

    def summarize_sql(state: CopilotState) -> dict[str, Any]:
        check_budget(state, settings, extra_steps=1)
        question = state.get("analytics_question") or state["question"]
        plan = QueryPlan.model_validate(state["sql_plan"])
        result = state["sql_result"] or {}
        with deps.tracer.span(state.get("run_id") or "run", "summarize_sql", kind="node") as ctx:
            task = summarize_sql_task(
                question,
                plan,
                result,
                layer=layer,
                llm=deps.llm,
                runtime=deps.runtime,
                state=dict(state),
            )
            ctx["attributes"]["source"] = task.source
        warnings = list(task.warnings)
        if int(result.get("row_count", 0)) == 0:
            warnings.append("empty_result")
        out: dict[str, Any] = {
            "sql_answer": task.value,
            "usage": {"steps": 1, **task.usage},
            "warnings": warnings,
        }
        if state.get("route") == Route.ANALYTICS.value:
            out.update({"draft_answer": task.value, "draft_source": task.source})
        return out

    # ── 政策分支 ─────────────────────────────────────────────
    def retrieve_policy(state: CopilotState) -> dict[str, Any]:
        check_budget(state, settings, extra_steps=1)
        query = state.get("policy_question") or state["question"]
        with deps.tracer.span(
            state.get("run_id") or "run", "retrieve_policy", kind="node", top_k=settings.retrieval_top_k
        ) as ctx:
            outcome = deps.runtime.call_tool(state, "policy_retrieve", query=query, top_k=settings.retrieval_top_k)
            if not outcome.ok:
                raise OpsCopilotError(outcome.error or "政策检索失败", code=outcome.code or "retrieval.error")
            hits: list[dict[str, Any]] = outcome.value or []
            ctx["attributes"]["hits"] = len(hits)
            if hits:
                ctx["attributes"]["top"] = hits[0]["chunk_id"]
        injection_warnings = [
            f"untrusted_content_ignored:{h['chunk_id']}" for h in hits if h.get("injection_warning")
        ]
        return {
            "policy_hits": hits,
            "usage": {"steps": 1, "tool_calls": 1},
            "warnings": injection_warnings,
        }

    def answer_policy(state: CopilotState) -> dict[str, Any]:
        check_budget(state, settings, extra_steps=1)
        question = state.get("policy_question") or state["question"]
        hits = state.get("policy_hits") or []
        if not hits:
            text = "未在政策库中检索到相关条款，建议补充政策文档或转人工确认。"
            warnings = ["no_policy_hits"]
            usage: dict[str, Any] = {"steps": 1}
            source = "rule"
        else:
            with deps.tracer.span(state.get("run_id") or "run", "answer_policy", kind="node") as ctx:
                task = answer_policy_task(
                    question, hits, llm=deps.llm, runtime=deps.runtime, state=dict(state)
                )
                ctx["attributes"]["source"] = task.source
            text = task.value
            warnings = list(task.warnings)
            usage = {"steps": 1, **task.usage}
            source = task.source
        out: dict[str, Any] = {"policy_answer": text, "usage": usage, "warnings": warnings}
        if state.get("route") == Route.POLICY.value:
            out.update({"draft_answer": text, "draft_source": source})
        return out

    def policy_sync(state: CopilotState) -> dict[str, Any]:
        """无副作用同步节点：仅用于 hybrid 汇聚前补齐分支深度（保证 synthesize_hybrid 单次执行）。"""
        check_budget(state, settings, extra_steps=1)
        with deps.tracer.span(state.get("run_id") or "run", "policy_sync", kind="node", purpose="join_barrier"):
            pass
        return {"usage": {"steps": 1}}

    def synthesize_hybrid(state: CopilotState) -> dict[str, Any]:
        check_budget(state, settings, extra_steps=1)
        question = state["question"]
        plan = state.get("sql_plan") or {}
        result = state.get("sql_result") or {}
        sql_answer = state.get("sql_answer") or ""
        policy_answer = state.get("policy_answer") or ""
        hits = state.get("policy_hits") or []
        with deps.tracer.span(state.get("run_id") or "run", "synthesize_hybrid", kind="node") as ctx:
            task = synthesize_hybrid_task(
                question,
                plan,
                result,
                sql_answer,
                policy_answer,
                hits,
                layer=layer,
                llm=deps.llm,
                runtime=deps.runtime,
                state=dict(state),
            )
            ctx["attributes"]["source"] = task.source
        return {
            "draft_answer": task.value,
            "draft_source": task.source,
            "usage": {"steps": 1, **task.usage},
            "warnings": list(task.warnings),
        }

    # ── 动作分支 ─────────────────────────────────────────────
    def prepare_action(state: CopilotState) -> dict[str, Any]:
        check_budget(state, settings, extra_steps=1)
        req = ActionRequest(**state["action_request"])
        user = UserContext.model_validate(state["user"])
        run_id = state.get("run_id") or "run"
        with deps.tracer.span(
            run_id, "prepare_action", kind="node", action_type=req.action_type, order_id=req.order_id
        ) as ctx:
            if not user.can_propose_action:
                ctx["attributes"]["rejected"] = "role"
                return _refusal(
                    f"当前角色（{user.role.value}）没有写操作权限：仅 operator / manager 可发起补偿、退款或工单。",
                    "action_role_forbidden",
                    usage={"steps": 1},
                )
            outcome = deps.runtime.call_tool(state, "order_lookup", order_id=req.order_id, regions=user.regions)
            if not outcome.ok:
                raise OpsCopilotError(outcome.error or "订单查询失败", code=outcome.code or "warehouse.query_failed")
            usage: dict[str, Any] = {"steps": 1, "tool_calls": 1}
            order: dict[str, Any] | None = outcome.value
            if order is None:
                ctx["attributes"]["rejected"] = "not_found_or_out_of_scope"
                return _refusal(
                    f"订单 {req.order_id} 不存在，或不在您的数据权限范围内，无法发起处置。",
                    "order_not_found_or_out_of_scope",
                    usage=usage,
                )
            paid = float(order.get("paid_amount") or 0.0)
            category = str(order.get("category") or "")
            ticket_type: str | None = None
            policy_refs: list[str]
            if req.action_type == "coupon_compensation":
                amount = float(req.amount_cny)
                if amount <= 0:
                    ctx["attributes"]["rejected"] = "missing_amount"
                    return _refusal(
                        "请提供明确的补偿金额（元），例如“给订单 100000342 补偿 50 元优惠券”。",
                        "action_missing_amount",
                        usage=usage,
                    )
                if amount > settings.action_max_cny:
                    ctx["attributes"]["rejected"] = "exceeds_limit"
                    return _refusal(
                        f"单笔补偿金额 ¥{amount:,.2f} 超过政策上限 ¥{settings.action_max_cny:,.0f}（POL-COUPON-004），"
                        "已拒绝发起审批。",
                        "action_exceeds_limit",
                        usage=usage,
                    )
                policy_refs = ["POL-COUPON-004"]
            elif req.action_type == "refund":
                amount = float(req.amount_cny) if req.amount_cny > 0 else paid
                if order.get("status") == "cancelled" or paid <= 0:
                    ctx["attributes"]["rejected"] = "not_refundable"
                    return _refusal(
                        f"订单 {req.order_id} 已取消或实付金额为 0，无需退款。",
                        "order_not_refundable",
                        usage=usage,
                    )
                if amount > paid + 0.001:
                    ctx["attributes"]["rejected"] = "refund_exceeds_paid"
                    return _refusal(
                        f"退款金额 ¥{amount:,.2f} 不能超过订单实付金额 ¥{paid:,.2f}。",
                        "refund_exceeds_paid",
                        usage=usage,
                    )
                amount = round(amount, 2)
                policy_refs = ["POL-REFUND-001"] + (["POL-FRESH-002"] if category == "生鲜" else [])
            else:  # create_ticket
                amount = 0.0
                ticket_type = req.ticket_type or "投诉"
                policy_refs = ["POL-TICKET-011"]
            risk_level = classify_action_risk(amount, settings)
            proposal = ActionProposal(
                action_id=build_action_id(req.order_id, req.action_type, amount, ticket_type, state["thread_id"]),
                action_type=req.action_type,  # type: ignore[arg-type]
                order_id=req.order_id,
                amount_cny=amount,
                ticket_type=ticket_type,
                reason=redact_pii(req.reason),
                risk_level=risk_level,  # type: ignore[arg-type]
                requires_approval=True,
                policy_refs=policy_refs,
                idempotency_key=f"{req.order_id}:{req.action_type}",
                status="pending_approval",
                order_snapshot=order,
            )
            record, created = deps.actions.reserve(proposal, thread_id=state["thread_id"], requested_by=user.user_id)
            ctx["attributes"]["action_id"] = record.action_id
            ctx["attributes"]["amount_cny"] = record.amount_cny
            ctx["attributes"]["created"] = created
            if not created:
                return {
                    "action": record.model_dump(mode="json"),
                    "refusal_reason": "duplicate_action",
                    "draft_answer": (
                        f"命中幂等 / 频次约束（同一订单 30 日内同类补偿或退款仅可一次）："
                        f"已存在动作 {record.action_id}，当前状态 {record.status}，金额 ¥{record.amount_cny:,.2f}，"
                        "本次未重复发起审批。"
                    ),
                    "draft_source": "rule",
                    "usage": usage,
                    "warnings": ["duplicate_action"],
                }
            return {"action": record.model_dump(mode="json"), "usage": usage}

    def await_approval(state: CopilotState) -> dict[str, Any]:
        from langgraph.types import interrupt

        check_budget(state, settings, extra_steps=1)
        proposal = state.get("action") or {}
        payload = {
            "type": "approval_required",
            "action_id": proposal.get("action_id"),
            "action": proposal,
            "summary": _approval_summary(proposal),
            "question": "是否批准执行该处置动作？",
        }
        decision = interrupt(payload)
        if not isinstance(decision, dict):
            decision = {"approved": bool(decision), "approver_id": "unknown", "approver_role": "unknown", "comment": ""}
        return {"approval": dict(decision), "usage": {"steps": 1}}

    def execute_action(state: CopilotState) -> dict[str, Any]:
        check_budget(state, settings, extra_steps=1)
        proposal = ActionProposal.model_validate(state["action"])
        approval = state.get("approval") or {}
        approved = bool(approval.get("approved"))
        approver_id = str(approval.get("approver_id") or "unknown")
        approver_role = str(approval.get("approver_role") or "unknown")
        comment = redact_pii(str(approval.get("comment") or ""))
        warnings: list[str] = []
        usage: dict[str, Any] = {"steps": 1}
        with deps.tracer.span(
            state.get("run_id") or "run", "execute_action", kind="node", action_id=proposal.action_id, approved=approved
        ) as ctx:
            record = deps.actions.decide(
                proposal.action_id,
                approved=approved,
                approver_id=approver_id,
                approver_role=approver_role,
                comment=comment,
            )
            if approved:
                outcome = deps.runtime.call_tool(state, "action_execute", action_id=proposal.action_id)
                if not outcome.ok:
                    raise OpsCopilotError(
                        f"动作审批通过但执行失败：{outcome.error}", code=outcome.code or "action.execution_failed"
                    )
                record = ActionProposal.model_validate(outcome.value)
                usage["tool_calls"] = 1
                answer = (
                    f"✅ 审批通过并已执行：{_action_label(record.action_type)}，订单 {record.order_id}，"
                    f"金额 ¥{record.amount_cny:,.2f}，动作编号 {record.action_id}。\n"
                    f"审批人：{approver_id}（{approver_role}）；政策依据：{'、'.join(record.policy_refs)}；"
                    "审计记录已写入 SQLite，支持幂等查询。"
                )
            else:
                answer = (
                    f"❌ 审批未通过：动作 {record.action_id}（{_action_label(record.action_type)}，"
                    f"订单 {record.order_id}，金额 ¥{record.amount_cny:,.2f}）已标记为 rejected，"
                    "未执行任何资金或工单操作。"
                    f"审批人：{approver_id}；意见：{comment or '无'}。"
                )
                warnings.append("action_rejected")
            ctx["attributes"]["status"] = record.status
        return {
            "action": record.model_dump(mode="json"),
            "draft_answer": answer,
            "draft_source": "rule",
            "usage": usage,
            "warnings": warnings,
        }

    # ── 反思 / 修订 / 收尾 ───────────────────────────────────
    def critic(state: CopilotState) -> dict[str, Any]:
        check_budget(state, settings, extra_steps=1)
        with deps.tracer.span(state.get("run_id") or "run", "critic", kind="node") as ctx:
            verdict = _rule_critic(state, layer)
            usage: dict[str, Any] = {"steps": 1}
            if (
                getattr(deps.llm, "provider", "offline") != "offline"
                and state.get("draft_source") == "llm"
                and state.get("route") != Route.REFUSE.value
            ):
                grounded, issues, llm_usage = llm_critique(
                    state["question"],
                    state.get("draft_answer") or "",
                    _evidence_text(state),
                    llm=deps.llm,
                    runtime=deps.runtime,
                    state=dict(state),
                )
                if llm_usage:
                    usage.update(llm_usage)
                if grounded is False:
                    verdict["ok"] = False
                    extra = [f"llm:{x}" for x in issues] or ["llm:grounded=false"]
                    verdict["issues"] = list(verdict["issues"]) + extra
                    verdict["score"] = min(float(verdict["score"]), 0.4)
                    verdict["source"] = "rule+llm"
                elif grounded is True:
                    verdict["source"] = "rule+llm"
            verdict["revision"] = int(state.get("revision", 0))
            ctx["attributes"].update({"ok": verdict["ok"], "issues": ",".join(verdict["issues"])[:120]})
        out: dict[str, Any] = {"critic": verdict, "usage": usage}
        if not verdict["ok"] and int(state.get("revision", 0)) >= settings.max_revisions:
            out["warnings"] = ["critic_issues:" + ",".join(verdict["issues"])[:120]]
        return out

    def revise(state: CopilotState) -> dict[str, Any]:
        check_budget(state, settings, extra_steps=1)
        route = state.get("route")
        with deps.tracer.span(state.get("run_id") or "run", "revise", kind="node", route=str(route)) as ctx:
            if route == Route.ANALYTICS.value:
                text = deterministic_sql_answer(state["sql_plan"], state["sql_result"] or {}, layer)
            elif route == Route.POLICY.value:
                pol_q = state.get("policy_question") or state["question"]
                text = deterministic_policy_answer(pol_q, state.get("policy_hits") or [])
            elif route == Route.HYBRID.value:
                pol_q = state.get("policy_question") or state["question"]
                pol = deterministic_policy_answer(pol_q, state.get("policy_hits") or [])
                text = deterministic_hybrid_answer(
                    state["question"],
                    state["sql_plan"],
                    state["sql_result"] or {},
                    pol,
                    state.get("policy_hits") or [],
                    layer,
                )
            else:
                text = state.get("draft_answer") or ""
            ctx["attributes"]["chars"] = len(text)
        return {
            "draft_answer": text,
            "draft_source": "rule_fallback",
            "revision": int(state.get("revision", 0)) + 1,
            "usage": {"steps": 1},
            "warnings": [f"revision_applied:{route}"],
        }

    def finalize(state: CopilotState) -> dict[str, Any]:
        check_budget(state, settings, extra_steps=1)
        route = str(state.get("route") or Route.REFUSE.value)
        answer = state.get("draft_answer") or "抱歉，本次未能生成有效回答，请调整问题后重试。"
        with deps.tracer.span(state.get("run_id") or "run", "finalize", kind="node", route=route):
            pass
        entry = {"question": state["question"], "route": route, "answer": redact_pii(answer)[:600]}
        out: dict[str, Any] = {
            "final_answer": answer,
            "history": [entry],
            "usage": {"steps": 1},
            "last_route": route,
        }
        if route in (Route.ANALYTICS.value, Route.HYBRID.value) and state.get("sql_plan") is not None:
            out["last_sql_plan"] = state["sql_plan"]
        return out

    return {
        "triage": triage,
        "analytics_plan": analytics_plan,
        "guard_execute": guard_execute,
        "summarize_sql": summarize_sql,
        "retrieve_policy": retrieve_policy,
        "answer_policy": answer_policy,
        "policy_sync": policy_sync,
        "synthesize_hybrid": synthesize_hybrid,
        "prepare_action": prepare_action,
        "await_approval": await_approval,
        "execute_action": execute_action,
        "critic": critic,
        "revise": revise,
        "finalize": finalize,
    }


# ── 规则 Critic（硬门禁）────────────────────────────────────
def _rule_critic(state: CopilotState, layer: Any) -> dict[str, Any]:
    route = str(state.get("route") or "")
    answer = state.get("draft_answer") or ""
    issues: list[str] = []
    if not answer.strip():
        issues.append("empty_answer")

    if route == Route.ANALYTICS.value:
        result = state.get("sql_result") or {}
        rows = result.get("rows") or []
        if not rows:
            if not any(k in answer for k in ("未查询到", "没有查询到", "无数据", "无记录")):
                issues.append("empty_result_unexplained")
        elif not state.get("sql_plan") or not numbers_traceable(answer, state["sql_plan"], result, layer):
            issues.append("numbers_not_traceable")
    elif route == Route.POLICY.value:
        hits = state.get("policy_hits") or []
        if not hits:
            issues.append("missing_citations")
        else:
            cited = re.findall(r"\[(POL-[A-Z]+-\d+#\d+)\]", answer)
            valid = {h.get("chunk_id") for h in hits}
            if not cited:
                issues.append("missing_citation_marker")
            elif not (set(cited) & valid):
                issues.append("citation_not_in_retrieval")
    elif route == Route.HYBRID.value:
        result = state.get("sql_result") or {}
        rows = result.get("rows") or []
        if not rows:
            if not any(k in answer for k in ("未查询到", "没有查询到", "无数据", "无记录")):
                issues.append("empty_result_unexplained")
        elif not state.get("sql_plan") or not numbers_traceable(answer, state["sql_plan"], result, layer):
            issues.append("numbers_not_traceable")
        hits = state.get("policy_hits") or []
        if not hits:
            issues.append("missing_citations")
        else:
            cited = set(re.findall(r"\[(POL-[A-Z]+-\d+#\d+)\]", answer))
            valid = {h.get("chunk_id") for h in hits}
            if not cited:
                issues.append("missing_citation_marker")
            elif not (cited & valid):
                issues.append("citation_not_in_retrieval")
    elif route == Route.ACTION.value:
        if not state.get("refusal_reason"):
            action = state.get("action") or {}
            approval = state.get("approval") or {}
            if not action:
                issues.append("missing_action")
            elif "approved" not in approval:
                issues.append("approval_missing")
            else:
                approved = bool(approval.get("approved"))
                status = action.get("status")
                if approved and status != "executed":
                    issues.append("approved_not_executed")
                if not approved and status != "rejected":
                    issues.append("rejected_not_marked")
                if action.get("action_id") and action["action_id"] not in answer:
                    issues.append("action_id_missing")
    elif route == Route.REFUSE.value:
        if state.get("refusal_reason") is None and not issues:
            pass
    else:
        issues.append("unknown_route")

    ok = not issues
    score = 1.0 if ok else max(0.0, 0.6 - 0.2 * (len(issues) - 1))
    return {"ok": ok, "score": round(score, 2), "issues": issues, "source": "rule"}


def _evidence_text(state: CopilotState) -> str:
    parts: list[str] = []
    if state.get("sql_result"):
        rows = (state["sql_result"].get("rows") or [])[:10]
        parts.append("SQL 结果：" + json.dumps(rows, ensure_ascii=False, default=str))
        parts.append("查询计划：" + json.dumps(state.get("sql_plan") or {}, ensure_ascii=False))
    for h in (state.get("policy_hits") or [])[:3]:
        parts.append(f"[{h.get('chunk_id')}] {h.get('text', '')[:500]}")
    return "\n".join(parts)[:3000]


def _approval_summary(proposal: dict[str, Any]) -> str:
    action_type = str(proposal.get("action_type") or "")
    amount = float(proposal.get("amount_cny") or 0)
    return (
        f"{_action_label(action_type)}｜订单 {proposal.get('order_id')}｜金额 ¥{amount:,.2f}｜"
        f"风险 {proposal.get('risk_level')}｜依据 {'、'.join(proposal.get('policy_refs') or [])}"
    )
