"""LangGraph 工作流状态定义（可被 SQLite Checkpointer 序列化）。"""

from __future__ import annotations

from typing import Annotated, Any, TypedDict

from ..harness.runtime import add_usage

RESET_TOKEN = "__reset__"


def usage_reducer(left: dict[str, Any] | None, right: dict[str, Any] | None) -> dict[str, Any]:
    """用量按 key 累加；right 带 ``__reset__`` 时视为新一轮运行，清空旧值。"""
    if right and right.get(RESET_TOKEN):
        left = {}
        right = {k: v for k, v in right.items() if k != RESET_TOKEN}
    return add_usage(left or {}, right or {})


def warnings_reducer(left: list[str] | None, right: list[str] | None) -> list[str]:
    """告警去重合并；right 为 ``["__reset__"]`` 时清空（新一轮问答）。"""
    base: list[str] = [] if (right and RESET_TOKEN in right) else list(left or [])
    items = [w for w in (right or []) if w != RESET_TOKEN]
    merged = list(base)
    for item in items:
        if item not in merged:
            merged.append(item)
    return merged


def history_reducer(left: list[dict[str, Any]] | None, right: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return list(left or []) + list(right or [])


class CopilotState(TypedDict, total=False):
    # 输入
    question: str
    user: dict[str, Any]
    thread_id: str
    run_id: str
    started_at: float

    # 路由
    route: str
    sub_intents: list[str]
    analytics_question: str | None
    policy_question: str | None

    # 数据分析分支
    sql_plan: dict[str, Any] | None
    plan_source: str
    sql: str | None
    sql_result: dict[str, Any] | None
    sql_answer: str | None

    # 政策分支
    policy_hits: list[dict[str, Any]]
    policy_answer: str | None

    # 草稿 / 反思
    draft_answer: str | None
    draft_source: str
    critic: dict[str, Any] | None
    revision: int

    # 动作分支
    action_request: dict[str, Any] | None
    action: dict[str, Any] | None
    approval: dict[str, Any] | None

    # 输出与多轮上下文
    final_answer: str | None
    refusal_reason: str | None
    warnings: Annotated[list[str], warnings_reducer]
    usage: Annotated[dict[str, Any], usage_reducer]
    history: Annotated[list[dict[str, Any]], history_reducer]
    last_sql_plan: dict[str, Any] | None
    last_route: str | None
    cached: bool
