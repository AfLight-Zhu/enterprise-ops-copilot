"""LangGraph StateGraph 装配：条件路由、并行 Send、反思循环、人工审批中断节点。"""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Send

from .deps import Dependencies
from .nodes import make_nodes
from .state import CopilotState


def compile_graph(deps: Dependencies, *, checkpointer: Any | None = None) -> CompiledStateGraph:
    """构建并编译工作流。

    图结构::

        START → triage ─┬─ analytics → analytics_plan → guard_execute → summarize_sql ─────────┐
                        ├─ policy    → retrieve_policy → answer_policy → critic                 │
                        ├─ hybrid    → Send(analytics_plan) ║ Send(retrieve_policy)           │
                        │             两分支等深：summarize_sql ║ policy_sync(noop) → synthesize_hybrid → critic
                        ├─ action    → prepare_action → await_approval(interrupt) → execute_action → critic
                        └─ refuse    → finalize → END
        critic ─(未通过且未超修订次数)→ revise → critic ；否则 → finalize → END

    hybrid 的 policy 分支比 analytics 分支少一步；增加无副作用 ``policy_sync`` 使两分支在同一
    superstep 完成，保证汇聚节点 ``synthesize_hybrid`` 只执行一次（而非每条分支各触发一次）。
    """
    settings = deps.settings
    nodes = make_nodes(deps)
    builder = StateGraph(CopilotState)
    for name, fn in nodes.items():
        builder.add_node(name, fn)

    def after_triage(state: CopilotState) -> Any:
        route = state.get("route")
        if route == "analytics":
            return "analytics_plan"
        if route == "policy":
            return "retrieve_policy"
        if route == "hybrid":
            return [Send("analytics_plan", state), Send("retrieve_policy", state)]
        if route == "action":
            return "prepare_action"
        return "finalize"

    def after_plan(state: CopilotState) -> str:
        return "guard_execute" if state.get("sql_plan") else "finalize"

    def after_sql_summary(state: CopilotState) -> str:
        return "critic" if state.get("route") == "analytics" else "synthesize_hybrid"

    def after_policy_answer(state: CopilotState) -> str:
        # 混合路由需要与 analytics 分支等深汇聚：policy_sync 作为无副作用同步节点
        if state.get("route") == "policy":
            return "critic"
        return "policy_sync"

    def after_prepare(state: CopilotState) -> str:
        return "finalize" if state.get("refusal_reason") else "await_approval"

    def after_critic(state: CopilotState) -> str:
        verdict = state.get("critic") or {}
        if verdict.get("ok") or int(state.get("revision", 0)) >= settings.max_revisions:
            return "finalize"
        return "revise"

    builder.add_edge(START, "triage")
    builder.add_conditional_edges("triage", after_triage)
    builder.add_conditional_edges("analytics_plan", after_plan)
    builder.add_edge("guard_execute", "summarize_sql")
    builder.add_conditional_edges("summarize_sql", after_sql_summary)
    builder.add_edge("retrieve_policy", "answer_policy")
    builder.add_conditional_edges("answer_policy", after_policy_answer)
    builder.add_edge("policy_sync", "synthesize_hybrid")
    builder.add_edge("synthesize_hybrid", "critic")
    builder.add_conditional_edges("prepare_action", after_prepare)
    builder.add_edge("await_approval", "execute_action")
    builder.add_edge("execute_action", "critic")
    builder.add_conditional_edges("critic", after_critic)
    builder.add_edge("revise", "critic")
    builder.add_edge("finalize", END)
    return builder.compile(checkpointer=checkpointer)
