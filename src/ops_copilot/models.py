"""领域模型：请求 / 结果 / 引用 / 计划 / 动作提案 / 用量 / 响应。"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Route(str, Enum):
    """问题路由：数据分析 / 政策问答 / 混合分析 / 处置动作 / 拒绝。"""

    ANALYTICS = "analytics"
    POLICY = "policy"
    HYBRID = "hybrid"
    ACTION = "action"
    REFUSE = "refuse"


class Role(str, Enum):
    ANALYST = "analyst"
    OPERATOR = "operator"
    MANAGER = "manager"


class UserContext(BaseModel):
    """调用方身份：决定数据行级权限（regions）与动作权限（role）。"""

    model_config = ConfigDict(extra="forbid")

    user_id: str = "u-demo"
    role: Role = Role.ANALYST
    regions: list[str] | None = None  # None = 全部区域；列表 = 仅可访问这些区域（RLS）

    @field_validator("regions")
    @classmethod
    def _check_regions(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned = [v.strip() for v in value if v and v.strip()]
        if not cleaned:
            raise ValueError("regions 不能为空列表：无数据权限请直接拒绝访问（传 null 表示全部区域）")
        return sorted(set(cleaned))

    @property
    def can_propose_action(self) -> bool:
        return self.role in (Role.OPERATOR, Role.MANAGER)

    @property
    def can_approve(self) -> bool:
        return self.role == Role.MANAGER

    @property
    def scope_key(self) -> str:
        """缓存隔离键：不同角色 / 区域范围不得复用同一答案。"""
        regions = "ALL" if self.regions is None else ",".join(self.regions)
        return f"{self.role.value}|{regions}"


class FilterSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimension: str
    values: list[str]


class QueryPlan(BaseModel):
    """语义层查询计划：LLM / 规则解析只产出受限枚举，SQL 由语义层确定性构造。"""

    model_config = ConfigDict(extra="forbid")

    metrics: list[str] = Field(min_length=1)
    dimensions: list[str] = Field(default_factory=list)
    filters: list[FilterSpec] = Field(default_factory=list)
    start_date: str | None = None
    end_date: str | None = None
    time_label: str | None = None
    order_by: str | None = None
    order_dir: Literal["ASC", "DESC"] = "DESC"
    limit: int | None = Field(default=None, ge=1, le=200)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    @field_validator("metrics")
    @classmethod
    def _dedupe_metrics(cls, value: list[str]) -> list[str]:
        seen: list[str] = []
        for item in value:
            if item not in seen:
                seen.append(item)
        return seen


class Citation(BaseModel):
    doc_id: str
    chunk_id: str
    title: str
    section: str = ""
    score: float = 0.0
    rerank_score: float = 0.0
    snippet: str = ""


class SqlResult(BaseModel):
    sql: str
    columns: list[str]
    rows: list[dict[str, Any]]
    row_count: int
    truncated: bool = False
    elapsed_ms: float = 0.0


class ActionProposal(BaseModel):
    action_id: str
    action_type: Literal["coupon_compensation", "refund", "create_ticket"]
    order_id: int
    amount_cny: float = 0.0
    ticket_type: str | None = None
    reason: str = ""
    risk_level: Literal["normal", "high"] = "normal"
    requires_approval: bool = True
    policy_refs: list[str] = Field(default_factory=list)
    idempotency_key: str = ""
    status: str = "pending_approval"
    order_snapshot: dict[str, Any] = Field(default_factory=dict)


class ApprovalDecision(BaseModel):
    approved: bool
    approver_id: str
    approver_role: str
    comment: str = ""
    decided_at: str = ""


class CriticVerdict(BaseModel):
    ok: bool
    score: float = 1.0
    issues: list[str] = Field(default_factory=list)


class Usage(BaseModel):
    """单次运行用量：步数、工具调用、模型调用、token、估算成本、耗时。"""

    steps: int = 0
    tool_calls: int = 0
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_cny: float = 0.0
    elapsed_ms: float = 0.0
    cache_hit: bool = False

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class CopilotResponse(BaseModel):
    thread_id: str
    run_id: str
    status: Literal["completed", "pending_approval", "error"] = "completed"
    route: str = Route.REFUSE.value
    answer: str = ""
    citations: list[Citation] = Field(default_factory=list)
    sql: str | None = None
    sql_result: SqlResult | None = None
    action: ActionProposal | dict[str, Any] | None = None
    approval: ApprovalDecision | dict[str, Any] | None = None
    usage: Usage = Field(default_factory=Usage)
    warnings: list[str] = Field(default_factory=list)
    cached: bool = False
    critic: CriticVerdict | dict[str, Any] | None = None
    refusal_reason: str | None = None
    error_code: str | None = None
    trace_path: str | None = None

    @property
    def refused(self) -> bool:
        return bool(self.refusal_reason)
