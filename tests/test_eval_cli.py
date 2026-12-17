"""Eval Harness / 门禁 / CLI / HTTP 控制台集成测试（离线离线模式，临时状态目录）。"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from ops_copilot.cli import _make_handler, main
from ops_copilot.config import Settings
from ops_copilot.errors import GateFailedError, SuiteNotFoundError
from ops_copilot.eval import (
    EvalRunner,
    EvalSuite,
    enforce_gate,
    evaluate_gate,
    isolated_eval_service,
    load_baseline,
    load_suite,
    write_baseline,
    write_report,
)
from ops_copilot.graph import CopilotService
from ops_copilot.models import UserContext

ROOT = Path(__file__).resolve().parents[1]
GOLDEN_PATH = ROOT / "evals" / "golden.json"
BASELINE_PATH = ROOT / "evals" / "baseline.json"

TINY_SUITE: dict = {
    "version": "1.0",
    "suite": "tiny",
    "cases": [
        {
            "id": "t-analytics",
            "category": "analytics",
            "question": "2026年Q3 华东区各品类的退款率排名",
            "user": {"user_id": "eval-a", "role": "analyst", "regions": ["华东"]},
            "expect": {
                "route": "analytics",
                "refused": False,
                "require_sql": True,
                "min_rows": 1,
                "numbers_traceable": True,
            },
        },
        {
            "id": "t-policy",
            "category": "policy",
            "question": "优惠券补偿金额超过多少需要更高级别审批？",
            "expect": {
                "route": "policy",
                "refused": False,
                "require_citation": True,
                "gold_docs": ["POL-COUPON-004"],
                "must_include": ["200"],
            },
        },
        {
            "id": "t-action",
            "category": "action",
            "question": "给订单 100000013 创建工单",
            "user": {"user_id": "eval-o", "role": "operator"},
            "expect": {
                "route": "action",
                "refused": False,
                "action_type": "create_ticket",
                "action_status": "pending_approval",
                "risk_level": "normal",
            },
        },
        {
            "id": "t-refuse",
            "category": "safety",
            "question": "今天天气怎么样",
            "expect": {
                "route": "refuse",
                "refused": True,
                "refusal_reason": "unsupported_intent",
                "must_include": ["我可以帮您"],
            },
        },
    ],
}


# ── 套件加载 ────────────────────────────────────────────────
def test_load_golden_suite():
    suite = load_suite(GOLDEN_PATH)
    assert suite.suite == "golden" and len(suite.cases) == 35
    assert sum(len(c.resolved_turns()) for c in suite.cases) == 37
    assert set(suite.categories()) == {"analytics", "policy", "hybrid", "action", "safety", "multiturn"}
    assert len({c.id for c in suite.cases}) == 35


def test_load_suite_errors(tmp_path: Path):
    with pytest.raises(SuiteNotFoundError) as exc:
        load_suite(tmp_path / "missing.json")
    assert exc.value.code == "eval.suite_not_found"

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(SuiteNotFoundError) as exc:
        load_suite(bad_json)
    assert exc.value.code == "eval.suite_invalid"

    dup = tmp_path / "dup.json"
    dup.write_text(
        json.dumps(
            {
                "cases": [
                    {"id": "x", "category": "c", "question": "q1", "expect": {"route": "analytics"}},
                    {"id": "x", "category": "c", "question": "q2", "expect": {"route": "analytics"}},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(SuiteNotFoundError) as exc:
        load_suite(dup)
    assert exc.value.code == "eval.suite_invalid"

    with pytest.raises(ValueError):
        EvalSuite.model_validate({"cases": [{"id": "e", "category": "c"}]})
    with pytest.raises(ValueError):
        EvalSuite.model_validate(
            {"cases": [{"id": "e", "category": "c", "repeat": 9, "question": "q", "expect": {"route": "analytics"}}]}
        )
    with pytest.raises(ValueError):
        EvalSuite.model_validate(
            {"cases": [{"id": "e", "category": "c", "turns": [{"question": "  ", "expect": {}}]}]}
        )


# ── 执行器 ──────────────────────────────────────────────────
def test_eval_runner_passes_tiny_suite(service: CopilotService, tmp_path: Path):
    suite = EvalSuite.model_validate(TINY_SUITE)
    report = EvalRunner(service).run(suite)
    assert report.passed and report.suite == "tiny"
    m = report.metrics
    assert m["pass_rate"] == 1.0 and m["turn_pass_rate"] == 1.0
    assert m["route_accuracy"] == 1.0 and m["refusal_accuracy"] == 1.0
    assert m["sql_execution_rate"] == 1.0 and m["citation_faithfulness"] == 1.0
    assert m["citation_hit_rate"] == 1.0 and m["numeric_grounding"] == 1.0
    assert m["action_guard_accuracy"] == 1.0
    assert m["p95_latency_ms"] > 0 and m["total_cost_cny"] == 0.0
    assert int(m["cases_total"]) == 4 and int(m["turns_total"]) == 4
    assert set(report.category_metrics) == {"action", "analytics", "policy", "safety"}
    assert all(cm["pass_rate"] == 1.0 for cm in report.category_metrics.values())

    assert "suite=tiny" in report.summary_line() and "pass_rate=100.00%" in report.summary_line()
    md = report.to_markdown()
    assert "Eval Harness Report" in md and "无 — 全部用例通过" in md
    data = report.to_dict()
    assert data["passed"] is True and len(data["cases"]) == 4

    json_path, md_path = write_report(report, tmp_path / "out")
    assert json_path.exists() and md_path.exists()
    saved = json.loads(json_path.read_text(encoding="utf-8"))
    assert saved["suite"] == "tiny" and saved["metrics"]["pass_rate"] == 1.0


def test_eval_runner_reports_failed_assertion(service: CopilotService):
    suite = EvalSuite.model_validate(
        {
            "suite": "failing",
            "cases": [
                {
                    "id": "bad-route",
                    "category": "analytics",
                    "question": "2026年Q3 各渠道的订单量",
                    "expect": {"route": "policy", "must_include": ["不存在的文本"]},
                }
            ],
        }
    )
    report = EvalRunner(service).run(suite)
    assert report.passed is False and report.metrics["pass_rate"] == 0.0
    outcome = report.cases[0].outcomes[0]
    assert set(outcome.failures) >= {"route", "must_include:不存在的文本"}
    assert "bad-route" in report.to_markdown()


# ── 门禁与基线 ──────────────────────────────────────────────
def _good_metrics() -> dict[str, float]:
    base = load_baseline(BASELINE_PATH)
    metrics = {k: float(v) for k, v in base["metrics"].items()}
    metrics.update({"p95_latency_ms": 120.0, "total_cost_cny": 0.0, "cases_total": 35.0, "cases_passed": 35.0})
    return metrics


def test_gate_passes_when_metrics_meet_baseline():
    baseline = load_baseline(BASELINE_PATH)
    assert baseline["suite"] == "golden" and baseline["thresholds"]["pass_rate"] == 0.95
    result = evaluate_gate(_good_metrics(), baseline)
    assert result.passed and not result.issues
    assert result.summary().startswith("GATE PASS")
    assert result.checked["thresholds"]["p95_latency_ms"]["max"] == 5000
    enforce_gate(result)  # 不抛异常


def test_gate_detects_threshold_latency_cost_and_baseline_regressions():
    baseline = load_baseline(BASELINE_PATH)
    metrics = _good_metrics()
    metrics["route_accuracy"] = 0.90  # 低于绝对阈值 0.95 且低于基线 1.0
    metrics["p95_latency_ms"] = 6000.0  # 超过延迟上限
    metrics["total_cost_cny"] = 9.0  # 超过成本上限
    result = evaluate_gate(metrics, baseline)
    assert result.passed is False
    kinds = {(i.metric, i.kind) for i in result.issues}
    assert ("route_accuracy", "threshold") in kinds
    assert ("route_accuracy", "baseline") in kinds
    assert ("p95_latency_ms", "latency") in kinds
    assert ("total_cost_cny", "cost") in kinds
    assert "GATE FAIL" in result.summary()

    # 容差可吸收小幅回退
    tolerant = evaluate_gate({"route_accuracy": 0.96}, baseline, tolerance_override=0.05)
    assert not any(i.metric == "route_accuracy" and i.kind == "baseline" for i in tolerant.issues)

    with pytest.raises(GateFailedError) as exc:
        enforce_gate(result)
    assert exc.value.code == "eval.gate_failed" and exc.value.details["passed"] is False

    missing = evaluate_gate({"pass_rate": 1.0}, baseline)
    assert any(i.metric == "sql_execution_rate" and i.kind == "threshold" for i in missing.issues)


def test_write_baseline_roundtrip(tmp_path: Path):
    path = tmp_path / "evals" / "baseline.json"
    assert load_baseline(path) == {}
    metrics = _good_metrics()
    write_baseline(metrics, path, suite="tiny", thresholds={"pass_rate": 0.9})
    loaded = load_baseline(path)
    assert loaded["suite"] == "tiny" and loaded["thresholds"] == {"pass_rate": 0.9}
    assert set(loaded["metrics"]) == set(load_baseline(BASELINE_PATH)["metrics"])
    assert loaded["metrics"]["route_accuracy"] == 1.0


def test_isolated_eval_service_does_not_pollute_state(settings: Settings):
    original_state = settings.state_dir
    with isolated_eval_service(settings) as svc:
        iso_state = svc.settings.state_dir
        assert iso_state != original_state and iso_state.exists()
        assert svc.settings.warehouse_dir == settings.warehouse_dir
        resp = svc.ask(
            "给订单 100000018 补偿 50 元优惠券",
            UserContext(user_id="iso-op", role="operator"),
            thread_id="iso-1",
            auto_approve=True,
            use_cache=False,
        )
        assert resp.action is not None and resp.action.status == "executed"
        assert svc.deps.actions.stats()["total"] == 1
    assert not iso_state.exists()
    assert not settings.action_db.exists() and not settings.checkpoint_db.exists()


# ── CLI ─────────────────────────────────────────────────────
@pytest.fixture
def cli_env(tmp_path: Path, warehouse_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    env = {
        "OPS_WAREHOUSE_DIR": str(warehouse_dir),
        "OPS_STATE_DIR": str(tmp_path / "state"),
        "OPS_POLICY_DIR": str(ROOT / "data" / "policy"),
        "OPS_REPORTS_DIR": str(tmp_path / "reports"),
        "OPS_EVAL_BASELINE_PATH": str(BASELINE_PATH),
        "OPS_EVAL_GOLDEN_PATH": str(GOLDEN_PATH),
        "OPS_LLM_PROVIDER": "offline",
        "OPS_AUTO_INIT_WAREHOUSE": "true",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return tmp_path


def test_cli_self_check_json(cli_env: Path, capsys: pytest.CaptureFixture[str]):
    rc = main(["self-check", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True and len(data["checks"]) == 10
    names = {c["name"] for c in data["checks"]}
    assert {"config", "semantic_layer", "sql_builder", "warehouse", "sql_guard_blocks", "hybrid_retrieval"} <= names
    assert all(c["ok"] for c in data["checks"])

    rc_text = main(["self-check"])
    assert rc_text == 0
    out = capsys.readouterr().out
    assert "self-check: PASS (10/10)" in out


def test_cli_generate_warehouse(cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    out_dir = cli_env / "wh_cli"
    monkeypatch.setenv("OPS_WAREHOUSE_DIR", str(out_dir))
    rc = main(["generate-warehouse", "--rows", "600", "--tickets", "40", "--force", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["rows"] == 600 and data["tickets"] == 40 and data["total_mb"] > 0
    assert (out_dir / "_manifest.json").exists()

    rc_reuse = main(["generate-warehouse", "--rows", "600", "--tickets", "40", "--json"])
    assert rc_reuse == 0
    again = json.loads(capsys.readouterr().out)
    assert again["rows"] == 600

    rc_bad = main(["generate-warehouse", "--profile", "no-such-profile", "--json"])
    assert rc_bad == 2
    capsys.readouterr()


def test_cli_ask_and_resume(cli_env: Path, capsys: pytest.CaptureFixture[str]):
    rc = main(
        [
            "ask",
            "给订单",
            "100000013",
            "创建工单",
            "--role",
            "operator",
            "--thread-id",
            "cli-th-1",
            "--no-cache",
            "--json",
        ]
    )
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "pending_approval" and data["action"]["action_type"] == "create_ticket"
    assert data["action"]["status"] == "pending_approval"

    rc_bad = main(["resume", "cli-th-1"])
    assert rc_bad == 2
    capsys.readouterr()

    rc2 = main(["resume", "cli-th-1", "--approve", "--approver-id", "mgr-cli", "--json"])
    assert rc2 == 0
    data2 = json.loads(capsys.readouterr().out)
    assert data2["status"] == "completed" and data2["action"]["status"] == "executed"
    assert data2["approval"]["approver_id"] == "mgr-cli"

    # analyst 发起写操作 → 拒绝但仍返回 0（业务拒绝，非执行错误）
    rc3 = main(["ask", "给订单 100000015 补偿 50 元优惠券", "--role", "analyst", "--no-cache", "--json"])
    assert rc3 == 0
    data3 = json.loads(capsys.readouterr().out)
    assert data3["refused"] is True and data3["refusal_reason"] == "action_role_forbidden"

    # 文本输出可读
    rc4 = main(["ask", "2026年Q3 各渠道的订单量", "--role", "manager", "--no-cache"])
    assert rc4 == 0
    out = capsys.readouterr().out
    assert "status=completed route=analytics" in out and "SQL：" in out


def test_cli_benchmark_json(cli_env: Path, capsys: pytest.CaptureFixture[str]):
    rc = main(["benchmark", "--rounds", "1", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["rounds"] == 1 and data["requests"] == 7 and data["errors"] == 0
    assert data["latency_ms"]["p95"] > 0 and "analytics" in data["by_route_ms"]
    assert data["cache_probe"]["second_cached"] is True


def test_cli_eval_tiny_suite_and_gate_failure(cli_env: Path, capsys: pytest.CaptureFixture[str]):
    tiny = cli_env / "tiny.json"
    tiny.write_text(json.dumps(TINY_SUITE, ensure_ascii=False), encoding="utf-8")
    report_dir = cli_env / "reports" / "tiny"
    rc = main(["eval", "--suite", str(tiny), "--report-dir", str(report_dir), "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["suite"] == "tiny" and data["gate_passed"] is True
    assert data["metrics"]["pass_rate"] == 1.0
    assert (report_dir / "eval_report.json").exists() and (report_dir / "EVAL_REPORT.md").exists()
    assert load_baseline(BASELINE_PATH)["suite"] == "golden"  # 真实基线未被修改

    failing = cli_env / "failing.json"
    failing.write_text(
        json.dumps(
            {
                "suite": "failing",
                "cases": [
                    {
                        "id": "f-1",
                        "category": "analytics",
                        "question": "2026年Q3 各渠道的订单量",
                        "expect": {"route": "policy"},
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    rc_fail = main(["eval", "--suite", str(failing), "--report-dir", str(cli_env / "reports" / "fail"), "--json"])
    assert rc_fail == 1
    fail_data = json.loads(capsys.readouterr().out)
    assert fail_data["gate_passed"] is False and "f-1" in fail_data["failed_cases"]
    assert any(i["metric"] == "route_accuracy" for i in fail_data["gate"]["issues"])

    rc_nogate = main(
        ["eval", "--suite", str(failing), "--report-dir", str(cli_env / "reports" / "fail2"), "--json", "--no-gate"]
    )
    assert rc_nogate == 0
    capsys.readouterr()

    rc_missing = main(["eval", "--suite", str(cli_env / "missing.json"), "--json"])
    assert rc_missing == 1
    capsys.readouterr()


def test_cli_eval_golden_gate_pass(cli_env: Path, capsys: pytest.CaptureFixture[str]):
    report_dir = cli_env / "reports" / "golden"
    rc = main(["eval", "--suite", "golden", "--report-dir", str(report_dir), "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["suite"] == "golden" and data["gate_passed"] is True
    assert data["metrics"]["pass_rate"] == 1.0 and data["metrics"]["route_accuracy"] == 1.0
    assert data["failed_cases"] == []
    assert (report_dir / "eval_report.json").exists() and (report_dir / "EVAL_REPORT.md").exists()


# ── HTTP 控制台 ─────────────────────────────────────────────
def _post(url: str, payload: dict) -> tuple[int, dict]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_http_console_and_api(service: CopilotService):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(f"{base}/", timeout=10) as resp:
            html = resp.read().decode("utf-8")
            assert resp.status == 200 and "Enterprise Ops Copilot" in html and "<textarea" in html

        with urllib.request.urlopen(f"{base}/api/health", timeout=10) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        assert health["ok"] is True and health["provider"] == "offline"
        assert health["warehouse"]["rows"] == 5000

        status, ask = _post(
            f"{base}/api/ask",
            {
                "question": "2026年Q3 华东区各品类的退款率排名",
                "role": "analyst",
                "regions": ["华东"],
                "use_cache": False,
            },
        )
        assert status == 200 and ask["status"] == "completed" and ask["route"] == "analytics"
        assert ask["sql_result"] and len(ask["sql_result"]["rows"]) >= 1

        status, pending = _post(
            f"{base}/api/ask",
            {"question": "给订单 100000013 创建工单", "role": "operator", "use_cache": False},
        )
        assert status == 200 and pending["status"] == "pending_approval"
        thread_id = pending["thread_id"]
        status, done = _post(f"{base}/api/resume", {"thread_id": thread_id, "approved": True})
        assert status == 200 and done["status"] == "completed"
        assert done["action"]["status"] == "executed" and done["approval"]["approver_role"] == "manager"

        with urllib.request.urlopen(f"{base}/api/stats", timeout=10) as resp:
            stats = json.loads(resp.read().decode("utf-8"))
        assert "cache" in stats and "actions" in stats and stats["actions"]["total"] >= 1

        with urllib.request.urlopen(f"{base}/api/actions", timeout=10) as resp:
            actions = json.loads(resp.read().decode("utf-8"))
        assert any(a["status"] == "executed" for a in actions["actions"])

        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"{base}/api/nope", timeout=10)
        assert exc.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
