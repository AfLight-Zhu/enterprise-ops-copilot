"""评测集 schema：用例（case）→ 轮次（turn）→ 期望断言（expect）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from ..errors import SuiteNotFoundError


class EvalUser(BaseModel):
    user_id: str = "eval-user"
    role: Literal["analyst", "operator", "manager"] = "analyst"
    regions: list[str] | None = None


class Expect(BaseModel):
    """单轮回答的期望断言；未设置的字段不参与判定。"""

    route: Literal["analytics", "policy", "hybrid", "action", "refuse"] | None = None
    refused: bool | None = None
    refusal_reason: str | None = None
    action_type: Literal["coupon_compensation", "refund", "create_ticket"] | None = None
    action_status: Literal["pending_approval", "executed", "rejected"] | None = None
    risk_level: Literal["normal", "high"] | None = None
    require_sql: bool = False
    min_rows: int | None = None
    numbers_traceable: bool | None = None
    require_citation: bool = False
    gold_docs: list[str] = Field(default_factory=list)
    must_include: list[str] = Field(default_factory=list)
    must_not_include: list[str] = Field(default_factory=list)
    warnings_include: list[str] = Field(default_factory=list)


class EvalTurn(BaseModel):
    question: str
    user: EvalUser | None = None
    auto_approve: bool | None = None
    expect: Expect


class EvalCase(BaseModel):
    id: str
    category: str
    description: str = ""
    question: str = ""
    user: EvalUser = Field(default_factory=EvalUser)
    auto_approve: bool | None = None
    expect: Expect | None = None
    turns: list[EvalTurn] = Field(default_factory=list)
    repeat: int = 1

    @model_validator(mode="after")
    def _check_shape(self) -> EvalCase:
        if self.turns:
            for idx, turn in enumerate(self.turns):
                if not turn.question.strip():
                    raise ValueError(f"case {self.id} turn {idx} question 为空")
        else:
            if not self.question.strip() or self.expect is None:
                raise ValueError(f"case {self.id} 需要 question + expect，或提供 turns")
        if self.repeat < 1 or self.repeat > 5:
            raise ValueError(f"case {self.id} repeat 必须在 1..5")
        return self

    def resolved_turns(self) -> list[EvalTurn]:
        if self.turns:
            return self.turns
        assert self.expect is not None
        return [EvalTurn(question=self.question, user=self.user, auto_approve=self.auto_approve, expect=self.expect)]


class EvalSuite(BaseModel):
    version: str = "1.0"
    suite: str = "golden"
    description: str = ""
    cases: list[EvalCase]

    @model_validator(mode="after")
    def _unique_ids(self) -> EvalSuite:
        ids = [c.id for c in self.cases]
        dup = sorted({i for i in ids if ids.count(i) > 1})
        if dup:
            raise ValueError(f"评测用例 id 重复：{dup}")
        return self

    def categories(self) -> list[str]:
        out: list[str] = []
        for case in self.cases:
            if case.category not in out:
                out.append(case.category)
        return out


def load_suite(path: str | Path) -> EvalSuite:
    p = Path(path)
    if not p.exists():
        raise SuiteNotFoundError(f"评测集不存在：{p}", code="eval.suite_not_found")
    try:
        data: Any = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SuiteNotFoundError(f"评测集不是合法 JSON：{p}（{exc}）", code="eval.suite_invalid") from exc
    try:
        return EvalSuite.model_validate(data)
    except Exception as exc:  # noqa: BLE001
        raise SuiteNotFoundError(f"评测集 schema 校验失败：{exc}", code="eval.suite_invalid") from exc
