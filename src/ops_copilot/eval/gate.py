"""回归门禁：把评测指标与基线 / 绝对阈值比较，任一不达标即 GateFailedError。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import GateFailedError

# 参与回归对比的核心指标（延迟/成本类指标单独按上限检查，不做“越低越好”的基线回归）
GATED_METRICS = (
    "pass_rate",
    "turn_pass_rate",
    "route_accuracy",
    "refusal_accuracy",
    "sql_execution_rate",
    "citation_faithfulness",
    "citation_hit_rate",
    "numeric_grounding",
    "action_guard_accuracy",
)

COST_METRICS = ("p95_latency_ms", "total_cost_cny")


@dataclass
class GateIssue:
    metric: str
    actual: float
    required: float
    kind: str  # threshold | baseline | cases | latency | cost

    def to_dict(self) -> dict[str, Any]:
        return {"metric": self.metric, "actual": self.actual, "required": self.required, "kind": self.kind}

    def describe(self) -> str:
        return f"[{self.kind}] {self.metric}: actual={self.actual:.4f} required>={self.required:.4f}"


@dataclass
class GateResult:
    passed: bool
    issues: list[GateIssue] = field(default_factory=list)
    checked: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "issues": [i.to_dict() for i in self.issues],
            "checked": self.checked,
        }

    def summary(self) -> str:
        if self.passed:
            return "GATE PASS · 所有指标满足基线与阈值"
        return "GATE FAIL · " + "; ".join(i.describe() for i in self.issues)


def load_baseline(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def write_baseline(
    report_metrics: dict[str, float],
    path: str | Path,
    *,
    suite: str,
    thresholds: dict[str, float] | None = None,
) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": "1.0",
        "suite": suite,
        "tolerance": 0.0,
        "thresholds": thresholds or {},
        "metrics": {k: report_metrics.get(k, 0.0) for k in GATED_METRICS},
    }
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def evaluate_gate(
    metrics: dict[str, float],
    baseline: dict[str, Any] | None,
    *,
    tolerance_override: float | None = None,
    min_pass_rate: float | None = None,
) -> GateResult:
    baseline = baseline or {}
    tolerance = float(baseline.get("tolerance", 0.0) if tolerance_override is None else tolerance_override)
    issues: list[GateIssue] = []
    checked: dict[str, Any] = {"tolerance": tolerance, "thresholds": {}, "baseline": {}}

    thresholds: dict[str, float] = dict(baseline.get("thresholds") or {})
    if min_pass_rate is not None:
        thresholds["pass_rate"] = max(float(thresholds.get("pass_rate", 0.0)), float(min_pass_rate))
    for key, required in thresholds.items():
        if key in ("p95_latency_ms", "avg_latency_ms") and key in metrics:
            # 延迟类阈值视为上限
            actual = float(metrics[key])
            checked["thresholds"][key] = {"actual": actual, "max": float(required)}
            if actual > float(required):
                issues.append(GateIssue(key, actual, float(required), "latency"))
            continue
        if key == "total_cost_cny" and key in metrics:
            actual = float(metrics[key])
            checked["thresholds"][key] = {"actual": actual, "max": float(required)}
            if actual > float(required):
                issues.append(GateIssue(key, actual, float(required), "cost"))
            continue
        if key in metrics:
            actual = float(metrics[key])
            need = float(required) - tolerance
            checked["thresholds"][key] = {"actual": actual, "required": float(required)}
            if actual < need:
                issues.append(GateIssue(key, actual, float(required), "threshold"))
        else:
            issues.append(GateIssue(key, 0.0, float(required), "threshold"))

    base_metrics: dict[str, float] = dict(baseline.get("metrics") or {})
    for key, base_value in base_metrics.items():
        if key not in metrics:
            continue
        actual = float(metrics[key])
        need = float(base_value) - tolerance
        checked["baseline"][key] = {"actual": actual, "baseline": float(base_value)}
        if actual < need - 1e-9:
            issues.append(GateIssue(key, actual, float(base_value), "baseline"))

    return GateResult(passed=not issues, issues=issues, checked=checked)


def enforce_gate(result: GateResult) -> None:
    if not result.passed:
        raise GateFailedError(
            "评测门禁未通过：" + "; ".join(i.describe() for i in result.issues),
            details=result.to_dict(),
        )
