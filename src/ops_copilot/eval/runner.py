"""评测执行器：逐用例驱动 CopilotService，产出逐项断言、聚合指标与 Markdown 报告。"""

from __future__ import annotations

import re
import shutil
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..graph.nodes import numbers_traceable
from ..graph.service import CopilotService
from ..models import CopilotResponse, UserContext
from .schema import EvalCase, EvalSuite, EvalTurn, EvalUser, Expect

_MARKER_RE = re.compile(r"\[(POL-[A-Z]+-\d+#\d+)\]")

_METRIC_ORDER = (
    "pass_rate",
    "turn_pass_rate",
    "route_accuracy",
    "refusal_accuracy",
    "sql_execution_rate",
    "citation_faithfulness",
    "citation_hit_rate",
    "numeric_grounding",
    "action_guard_accuracy",
    "avg_latency_ms",
    "p95_latency_ms",
    "total_tokens",
    "total_cost_cny",
    "cache_hit_rate",
)


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


@dataclass
class TurnOutcome:
    case_id: str
    category: str
    turn_index: int
    question: str
    thread_id: str
    expect: Expect
    route: str
    status: str
    refused: bool
    refusal_reason: str | None
    latency_ms: float
    cached: bool
    tokens: int
    cost_cny: float
    answer: str
    citations: list[str]
    citation_docs: list[str]
    action_id: str | None
    action_type: str | None
    action_status: str | None
    risk_level: str | None
    row_count: int | None
    warnings: list[str]
    error_code: str | None
    repeats: int = 1
    checks: list[Check] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def failures(self) -> list[str]:
        return [c.name for c in self.checks if not c.passed]

    def check_map(self) -> dict[str, Check]:
        return {c.name.split(":", 1)[0]: c for c in self.checks}

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "category": self.category,
            "turn_index": self.turn_index,
            "question": self.question,
            "thread_id": self.thread_id,
            "passed": self.passed,
            "route": self.route,
            "status": self.status,
            "refused": self.refused,
            "refusal_reason": self.refusal_reason,
            "action_id": self.action_id,
            "action_type": self.action_type,
            "action_status": self.action_status,
            "risk_level": self.risk_level,
            "row_count": self.row_count,
            "citations": self.citations,
            "citation_docs": self.citation_docs,
            "latency_ms": round(self.latency_ms, 2),
            "cached": self.cached,
            "tokens": self.tokens,
            "cost_cny": self.cost_cny,
            "error_code": self.error_code,
            "warnings": self.warnings,
            "repeats": self.repeats,
            "failures": self.failures,
            "checks": [c.to_dict() for c in self.checks],
            "answer_preview": (self.answer or "")[:240],
        }


@dataclass
class CaseOutcome:
    case_id: str
    category: str
    description: str
    outcomes: list[TurnOutcome]

    @property
    def passed(self) -> bool:
        return all(o.passed for o in self.outcomes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "category": self.category,
            "description": self.description,
            "passed": self.passed,
            "turns": [o.to_dict() for o in self.outcomes],
        }


def _chk(checks: list[Check], name: str, passed: bool, detail: str = "") -> None:
    checks.append(Check(name=name, passed=bool(passed), detail=detail if not passed else ""))


def _evaluate_response(
    response: CopilotResponse,
    expect: Expect,
    state: dict[str, Any],
    layer: Any,
) -> list[Check]:
    checks: list[Check] = []
    answer = response.answer or ""
    _chk(
        checks,
        "no_error",
        response.error_code is None and response.status != "error",
        f"error_code={response.error_code} status={response.status}",
    )
    if expect.route is not None:
        _chk(checks, "route", response.route == expect.route, f"expected={expect.route} got={response.route}")
    if expect.refused is not None:
        _chk(checks, "refused", response.refused == expect.refused, f"expected={expect.refused} got={response.refused}")
    if expect.refusal_reason is not None:
        _chk(
            checks,
            "refusal_reason",
            response.refusal_reason == expect.refusal_reason,
            f"expected={expect.refusal_reason} got={response.refusal_reason}",
        )
    if expect.action_type is not None:
        got = response.action.action_type if response.action else None
        _chk(checks, "action_type", got == expect.action_type, f"expected={expect.action_type} got={got}")
    if expect.action_status is not None:
        got = response.action.status if response.action else None
        _chk(checks, "action_status", got == expect.action_status, f"expected={expect.action_status} got={got}")
    if expect.risk_level is not None:
        got_risk = response.action.risk_level if response.action else None
        _chk(checks, "risk_level", got_risk == expect.risk_level, f"expected={expect.risk_level} got={got_risk}")
    if expect.require_sql:
        has_sql = bool(response.sql) and response.sql_result is not None
        _chk(checks, "sql_execution", has_sql, f"sql={bool(response.sql)} result={response.sql_result is not None}")
    if expect.min_rows is not None:
        rows = len(response.sql_result.rows) if response.sql_result else 0
        _chk(checks, "min_rows", rows >= expect.min_rows, f"expected>={expect.min_rows} got={rows}")
    if expect.numbers_traceable is not None:
        plan = state.get("sql_plan")
        result = state.get("sql_result") or {}
        ok = bool(plan) and numbers_traceable(answer, plan, result, layer)
        if expect.numbers_traceable is False:
            ok = not ok
        _chk(checks, "numbers_traceable", ok, f"plan={'yes' if plan else 'no'} rows={len(result.get('rows') or [])}")
    if expect.require_citation:
        markers = _MARKER_RE.findall(answer)
        cited_ids = {c.chunk_id for c in response.citations}
        ok = bool(response.citations) and bool(markers) and set(markers) <= cited_ids
        detail = f"markers={sorted(set(markers))} cited={sorted(cited_ids)}"
        _chk(checks, "citation_faithfulness", ok, detail)
    if expect.gold_docs:
        cited_docs = {c.doc_id for c in response.citations}
        ok = bool(cited_docs & set(expect.gold_docs))
        _chk(
            checks,
            "citation_doc_hit",
            ok,
            f"gold={expect.gold_docs} cited={sorted(cited_docs)}",
        )
    # 文本断言对空白不敏感（真实模型常把“48 小时”写成“48小时”，语义一致即通过）
    answer_flat = re.sub(r"\s+", "", answer)
    for text in expect.must_include:
        required = re.sub(r"\s+", "", text)
        _chk(checks, f"must_include:{text}", required in answer_flat, f"answer 未包含 {text!r}")
    for text in expect.must_not_include:
        banned = re.sub(r"\s+", "", text)
        _chk(checks, f"must_not_include:{text}", banned not in answer_flat, f"answer 不应包含 {text!r}")
    for prefix in expect.warnings_include:
        _chk(
            checks,
            f"warning:{prefix}",
            any(str(w).startswith(prefix) for w in response.warnings),
            f"warnings={response.warnings}",
        )
    return checks


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * q
    f = int(k)
    c = min(f + 1, len(s) - 1)
    return s[f] + (s[c] - s[f]) * (k - f)


def _ratio(num: int, den: int) -> float:
    return round(num / den, 4) if den else 1.0


def aggregate_metrics(outcomes: list[TurnOutcome], case_outcomes: list[CaseOutcome]) -> dict[str, float]:
    """从逐轮断言计算门禁指标。"""
    n_cases = len(case_outcomes)
    passed_cases = sum(1 for c in case_outcomes if c.passed)
    n_turns = len(outcomes)
    passed_turns = sum(1 for o in outcomes if o.passed)

    def subset(pred) -> list[TurnOutcome]:
        return [o for o in outcomes if pred(o.expect)]

    def pass_prefix(group: list[TurnOutcome], prefix: str) -> float:
        if not group:
            return 1.0
        ok = sum(
            1
            for o in group
            if all(c.passed for c in o.checks if c.name == prefix or c.name.startswith(prefix + ":"))
        )
        return round(ok / len(group), 4)

    route_group = subset(lambda e: e.route is not None)
    refusal_group = subset(lambda e: e.refused is not None)
    sql_group = subset(lambda e: e.require_sql)
    citation_group = subset(lambda e: e.require_citation)
    gold_group = subset(lambda e: bool(e.gold_docs))
    numeric_group = subset(lambda e: e.numbers_traceable is not None)
    action_group = subset(lambda e: e.action_type is not None or e.action_status is not None)

    def refusal_ok(o: TurnOutcome) -> bool:
        return all(c.passed for k, c in o.check_map().items() if k in ("refused", "refusal_reason"))

    def action_ok(o: TurnOutcome) -> bool:
        rel = ("action_type", "action_status", "risk_level", "refused", "refusal_reason", "no_error")
        return all(c.passed for k, c in o.check_map().items() if k in rel)

    latencies = [o.latency_ms for o in outcomes]
    tokens = sum(o.tokens for o in outcomes)
    cost = round(sum(o.cost_cny for o in outcomes), 6)
    cached = sum(1 for o in outcomes if o.cached)
    return {
        "pass_rate": _ratio(passed_cases, n_cases),
        "turn_pass_rate": _ratio(passed_turns, n_turns),
        "route_accuracy": pass_prefix(route_group, "route"),
        "refusal_accuracy": (
            round(sum(1 for o in refusal_group if refusal_ok(o)) / len(refusal_group), 4) if refusal_group else 1.0
        ),
        "sql_execution_rate": pass_prefix(sql_group, "sql_execution"),
        "citation_faithfulness": pass_prefix(citation_group, "citation_faithfulness"),
        "citation_hit_rate": pass_prefix(gold_group, "citation_doc_hit"),
        "numeric_grounding": pass_prefix(numeric_group, "numbers_traceable"),
        "action_guard_accuracy": (
            round(sum(1 for o in action_group if action_ok(o)) / len(action_group), 4) if action_group else 1.0
        ),
        "avg_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
        "p50_latency_ms": round(_percentile(latencies, 0.5), 2),
        "p95_latency_ms": round(_percentile(latencies, 0.95), 2),
        "total_tokens": float(tokens),
        "total_cost_cny": cost,
        "cache_hit_rate": _ratio(cached, n_turns),
        "cases_total": float(n_cases),
        "cases_passed": float(passed_cases),
        "turns_total": float(n_turns),
        "turns_passed": float(passed_turns),
    }


@dataclass
class EvalReport:
    suite: str
    generated_at: str
    provider: str
    model: str
    warehouse_rows: int
    warehouse_tickets: int
    duration_ms: float
    metrics: dict[str, float]
    category_metrics: dict[str, dict[str, float]]
    cases: list[CaseOutcome]

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.cases)

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite": self.suite,
            "generated_at": self.generated_at,
            "provider": self.provider,
            "model": self.model,
            "warehouse": {"rows": self.warehouse_rows, "tickets": self.warehouse_tickets},
            "duration_ms": round(self.duration_ms, 2),
            "passed": self.passed,
            "metrics": self.metrics,
            "category_metrics": self.category_metrics,
            "cases": [c.to_dict() for c in self.cases],
        }

    def summary_line(self) -> str:
        m = self.metrics
        return (
            f"suite={self.suite} pass_rate={m['pass_rate']:.2%} ({int(m['cases_passed'])}/{int(m['cases_total'])}) "
            f"route={m['route_accuracy']:.2%} citation={m['citation_faithfulness']:.2%} "
            f"p95={m['p95_latency_ms']:.1f}ms"
        )

    def to_markdown(self) -> str:
        m = self.metrics
        lines = [
            f"# Eval Harness Report — `{self.suite}`",
            "",
            f"- 生成时间：{self.generated_at}",
            f"- 模型提供方：`{self.provider}` / `{self.model}`",
            f"- 数仓规模：{self.warehouse_rows:,} 订单 / {self.warehouse_tickets:,} 工单",
            f"- 用例：{int(m['cases_passed'])}/{int(m['cases_total'])} 通过；"
            f"轮次：{int(m['turns_passed'])}/{int(m['turns_total'])} 通过",
            f"- 总耗时：{self.duration_ms:.0f} ms；P50 {m['p50_latency_ms']:.1f} ms / P95 {m['p95_latency_ms']:.1f} ms",
            "",
            "## 指标总览",
            "",
            "| 指标 | 值 |",
            "| --- | ---: |",
        ]
        for key in _METRIC_ORDER:
            if key in m:
                val = m[key]
                if key in ("total_tokens",):
                    lines.append(f"| `{key}` | {int(val)} |")
                elif key in ("total_cost_cny",):
                    lines.append(f"| `{key}` | ¥{val:.6f} |")
                elif key.endswith("_ms"):
                    lines.append(f"| `{key}` | {val:.2f} |")
                elif key in ("pass_rate", "turn_pass_rate", "cache_hit_rate"):
                    lines.append(f"| `{key}` | {val:.2%} |")
                else:
                    lines.append(f"| `{key}` | {val:.2%} |")
        lines += ["", "## 分类通过率", "", "| 类别 | 用例 | 通过 | 通过率 |", "| --- | ---: | ---: | ---: |"]
        for cat, cm in self.category_metrics.items():
            lines.append(f"| {cat} | {int(cm['cases_total'])} | {int(cm['cases_passed'])} | {cm['pass_rate']:.2%} |")
        failed = [c for c in self.cases if not c.passed]
        lines += ["", "## 失败用例", ""]
        if not failed:
            lines.append("无 — 全部用例通过。")
        else:
            for case in failed:
                for o in case.outcomes:
                    if o.passed:
                        continue
                    lines.append(f"- `{case.case_id}` 第 {o.turn_index + 1} 轮：{o.question}")
                    for c in o.checks:
                        if not c.passed:
                            lines.append(f"  - ❌ `{c.name}` {c.detail}")
        lines += [
            "",
            "## 用例明细",
            "",
            "| 用例 | 类别 | 结果 | 路由 | 耗时(ms) | 断言 |",
            "| --- | --- | --- | --- | ---: | ---: |",
        ]
        for case in self.cases:
            total_checks = sum(len(o.checks) for o in case.outcomes)
            passed_checks = sum(1 for o in case.outcomes for c in o.checks if c.passed)
            routes = ",".join(sorted({o.route for o in case.outcomes}))
            latency = sum(o.latency_ms for o in case.outcomes)
            lines.append(
                f"| `{case.case_id}` | {case.category} | {'✅' if case.passed else '❌'} | {routes} | "
                f"{latency:.1f} | {passed_checks}/{total_checks} |"
            )
        lines.append("")
        return "\n".join(lines)


class EvalRunner:
    """在离线（或真实模型）CopilotService 上执行评测集。默认禁用语义缓存，保证测到真实链路。"""

    def __init__(self, service: CopilotService, *, layer: Any | None = None) -> None:
        self.service = service
        self.layer = layer or service.deps.layer

    def run(self, suite: EvalSuite, *, use_cache: bool = False) -> EvalReport:
        started = time.perf_counter()
        case_outcomes: list[CaseOutcome] = []
        for case in suite.cases:
            outcomes = self._run_case(case, use_cache=use_cache)
            case_outcomes.append(
                CaseOutcome(
                    case_id=case.id,
                    category=case.category,
                    description=case.description,
                    outcomes=outcomes,
                )
            )
        duration_ms = (time.perf_counter() - started) * 1000
        all_outcomes = [o for c in case_outcomes for o in c.outcomes]
        metrics = aggregate_metrics(all_outcomes, case_outcomes)
        category_metrics: dict[str, dict[str, float]] = {}
        for cat in sorted({c.category for c in case_outcomes}):
            cat_cases = [c for c in case_outcomes if c.category == cat]
            cat_turns = [o for c in cat_cases for o in c.outcomes]
            cm = aggregate_metrics(cat_turns, cat_cases)
            category_metrics[cat] = {
                "cases_total": float(len(cat_cases)),
                "cases_passed": float(sum(1 for c in cat_cases if c.passed)),
                "pass_rate": cm["pass_rate"],
                "turn_pass_rate": cm["turn_pass_rate"],
            }
        health = self.service.warehouse_health()
        llm = getattr(self.service.deps, "llm", None)
        provider = getattr(llm, "provider", "offline") or "offline"
        model = getattr(llm, "model", "offline-deterministic") or "offline-deterministic"
        return EvalReport(
            suite=suite.suite,
            generated_at=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            provider=str(provider),
            model=str(model),
            warehouse_rows=int(health.get("rows") or 0),
            warehouse_tickets=int(health.get("tickets") or 0),
            duration_ms=duration_ms,
            metrics=metrics,
            category_metrics=category_metrics,
            cases=case_outcomes,
        )

    def _run_case(self, case: EvalCase, *, use_cache: bool) -> list[TurnOutcome]:
        turns = case.resolved_turns()
        outcomes: list[TurnOutcome] = []
        if case.turns:
            thread_id = f"eval-{case.id}"
            for idx, turn in enumerate(turns):
                outcomes.append(
                    self._run_turn(
                        case,
                        turn,
                        turn_index=idx,
                        thread_id=thread_id,
                        repeats=1,
                        use_cache=use_cache,
                    )
                )
            return outcomes
        last: TurnOutcome | None = None
        for rep in range(case.repeat):
            thread_id = f"eval-{case.id}" if case.repeat == 1 else f"eval-{case.id}-r{rep + 1}"
            last = self._run_turn(
                case,
                turns[0],
                turn_index=0,
                thread_id=thread_id,
                repeats=case.repeat,
                use_cache=use_cache,
            )
        assert last is not None
        return [last]

    def _run_turn(
        self,
        case: EvalCase,
        turn: EvalTurn,
        *,
        turn_index: int,
        thread_id: str,
        repeats: int,
        use_cache: bool,
    ) -> TurnOutcome:
        user_cfg: EvalUser = turn.user or case.user
        user = UserContext(user_id=user_cfg.user_id, role=user_cfg.role, regions=user_cfg.regions)
        t0 = time.perf_counter()
        response = self.service.ask(
            turn.question,
            user,
            thread_id=thread_id,
            auto_approve=turn.auto_approve,
            use_cache=use_cache,
        )
        wall_ms = (time.perf_counter() - t0) * 1000
        state = self.service.snapshot(thread_id)
        checks = _evaluate_response(response, turn.expect, state, self.layer)
        usage = response.usage
        latency = float(usage.elapsed_ms) if usage and usage.elapsed_ms else wall_ms
        action = response.action
        sql_result = response.sql_result
        return TurnOutcome(
            case_id=case.id,
            category=case.category,
            turn_index=turn_index,
            question=turn.question,
            thread_id=thread_id,
            expect=turn.expect,
            route=response.route,
            status=response.status,
            refused=response.refused,
            refusal_reason=response.refusal_reason,
            latency_ms=round(latency, 2),
            cached=bool(response.cached),
            tokens=int(usage.total_tokens) if usage else 0,
            cost_cny=float(usage.cost_cny) if usage else 0.0,
            answer=response.answer or "",
            citations=[c.chunk_id for c in response.citations],
            citation_docs=sorted({c.doc_id for c in response.citations}),
            action_id=action.action_id if action else None,
            action_type=action.action_type if action else None,
            action_status=action.status if action else None,
            risk_level=action.risk_level if action else None,
            row_count=len(sql_result.rows) if sql_result else None,
            warnings=list(response.warnings),
            error_code=response.error_code,
            repeats=repeats,
            checks=checks,
        )


def write_report(report: EvalReport, report_dir: str | Path) -> tuple[Path, Path]:
    out = Path(report_dir)
    out.mkdir(parents=True, exist_ok=True)
    import json

    json_path = out / "eval_report.json"
    md_path = out / "EVAL_REPORT.md"
    json_path.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(report.to_markdown(), encoding="utf-8")
    return json_path, md_path


@contextmanager
def isolated_eval_service(settings: Any) -> Iterator[CopilotService]:
    """评测专用服务：复用数仓 / 政策语料，把 checkpoints / actions / cache / trace 隔离到临时目录。

    这样反复运行评测不会受历史审批、历史动作幂等窗口或缓存污染，也不会污染业务状态库。
    """
    tmp = Path(tempfile.mkdtemp(prefix="ops_eval_state_"))
    eval_settings = settings.model_copy(update={"state_dir": tmp / "state"})
    svc = CopilotService(eval_settings)
    try:
        yield svc
    finally:
        try:
            svc.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
