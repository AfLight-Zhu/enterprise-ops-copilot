"""配置、错误类型与核心 Pydantic 模型测试。"""

from __future__ import annotations

import pytest

from ops_copilot.config import PROJECT_ROOT, load_settings
from ops_copilot.errors import (
    ConfigError,
    GateFailedError,
    OpsCopilotError,
    SqlGuardError,
    UnknownMetricError,
)
from ops_copilot.models import FilterSpec, QueryPlan, UserContext


def test_offline_defaults_and_derived_paths(tmp_path, warehouse_dir):
    s = load_settings(
        warehouse_dir=str(warehouse_dir),
        state_dir=str(tmp_path / "state"),
        reports_dir=str(tmp_path / "reports"),
    )
    assert s.llm_provider == "offline"
    assert s.llm_enabled is False
    assert s.eval_golden_path == PROJECT_ROOT / "evals" / "golden.json"
    assert s.eval_baseline_path == PROJECT_ROOT / "evals" / "baseline.json"
    assert s.checkpoint_db == tmp_path / "state" / "checkpoints.sqlite"
    assert s.action_db == tmp_path / "state" / "actions.sqlite"
    assert s.cache_db == tmp_path / "state" / "semantic_cache.sqlite"
    assert s.trace_dir == tmp_path / "state" / "runs"
    s.ensure_dirs()
    assert s.state_dir.exists() and s.trace_dir.exists() and s.reports_dir.exists()


def test_relative_paths_are_resolved_against_project_root():
    s = load_settings(warehouse_dir="data/warehouse_test", state_dir="data/state_test")
    assert s.warehouse_dir == (PROJECT_ROOT / "data/warehouse_test").resolve()
    assert s.state_dir == (PROJECT_ROOT / "data/state_test").resolve()


@pytest.mark.parametrize("provider", ["deepseek", "openai_compat"])
def test_real_provider_requires_api_key(provider):
    with pytest.raises(ConfigError) as ei:
        load_settings(llm_provider=provider, llm_api_key="")
    assert ei.value.code == "config.invalid"
    with pytest.raises(ConfigError):
        load_settings(llm_provider=provider, llm_api_key="sk-REPLACE_ME")
    ok = load_settings(llm_provider=provider, llm_api_key="sk-test-123456")
    assert ok.llm_enabled is True


def test_config_validation_errors():
    with pytest.raises(ConfigError):
        load_settings(llm_base_url="ftp://bad")
    with pytest.raises(ConfigError):
        load_settings(action_high_risk_cny=600.0, action_max_cny=500.0)
    with pytest.raises(ConfigError):
        load_settings(demo_warehouse_rows=10)


def test_env_variables_override_defaults(monkeypatch):
    monkeypatch.setenv("OPS_LLM_PROVIDER", "offline")
    monkeypatch.setenv("OPS_DEMO_WAREHOUSE_ROWS", "1234")
    monkeypatch.setenv("OPS_MAX_STEPS", "9")
    s = load_settings()
    assert s.demo_warehouse_rows == 1234
    assert s.max_steps == 9


def test_error_hierarchy_and_payloads():
    e = SqlGuardError("bad sql", reason="star_not_allowed")
    assert isinstance(e, OpsCopilotError)
    assert e.code == "sql_guard.star_not_allowed"
    payload = e.to_dict()
    assert payload["code"] == e.code and payload["message"] == "bad sql"
    assert payload["details"] == {"reason": "star_not_allowed"}
    m = UnknownMetricError("未知指标", details={"metric": "x"})
    assert m.code == "semantic.unknown_metric"
    g = GateFailedError("gate failed", details={"x": 1})
    assert g.code == "eval.gate_failed"


def test_user_context_permissions_and_scope():
    analyst = UserContext(user_id="a", role="analyst", regions=["华东", "华南"])
    operator = UserContext(user_id="o", role="operator")
    manager = UserContext(user_id="m", role="manager", regions=None)
    assert analyst.scope_key == "analyst|华东,华南"
    assert operator.scope_key == "operator|ALL"
    assert analyst.can_propose_action is False and analyst.can_approve is False
    assert operator.can_propose_action is True and operator.can_approve is False
    assert manager.can_propose_action is True and manager.can_approve is True


def test_query_plan_validation_and_roundtrip():
    plan = QueryPlan(
        metrics=["refund_rate", "refund_rate", "order_count"],
        dimensions=["category"],
        filters=[FilterSpec(dimension="region", values=["华东"])],
        start_date="2026-07-01",
        end_date="2026-09-30",
        time_label="2026年Q3",
    )
    assert plan.metrics == ["refund_rate", "order_count"]
    assert QueryPlan.model_validate(plan.to_dict()).to_dict() == plan.to_dict()
    with pytest.raises(ValueError):
        QueryPlan(metrics=[])
    with pytest.raises(ValueError):
        QueryPlan(metrics=["refund_rate"], limit=0)
    with pytest.raises(ValueError):
        QueryPlan(metrics=["refund_rate"], limit=9999)
    with pytest.raises(ValueError):
        QueryPlan(metrics=["refund_rate"], order_dir="SIDEWAYS")
