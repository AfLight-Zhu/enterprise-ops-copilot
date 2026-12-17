"""命令行入口：self-check / generate-warehouse / ask / resume / eval / benchmark / serve。

CI 使用 ``python -m ops_copilot.cli eval --suite golden --report-dir reports/ci``。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT, Settings, load_settings
from .errors import OpsCopilotError
from .graph import CopilotService
from .models import CopilotResponse, UserContext


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _parse_regions(value: str | None) -> list[str] | None:
    if value is None:
        return None
    value = value.strip()
    if not value or value.lower() in ("all", "*", "none", "null"):
        return None
    return [part.strip() for part in value.replace("，", ",").split(",") if part.strip()]


def _response_brief(response: CopilotResponse) -> dict[str, Any]:
    return {
        "thread_id": response.thread_id,
        "run_id": response.run_id,
        "status": response.status,
        "route": response.route,
        "refused": response.refused,
        "refusal_reason": response.refusal_reason,
        "answer": response.answer,
        "citations": [
            {"chunk_id": c.chunk_id, "doc_id": c.doc_id, "title": c.title, "section": c.section, "score": c.score}
            for c in response.citations
        ],
        "sql": response.sql,
        "sql_result": response.sql_result.model_dump(mode="json") if response.sql_result else None,
        "action": response.action.model_dump(mode="json") if response.action else None,
        "approval": response.approval.model_dump(mode="json") if response.approval else None,
        "critic": response.critic,
        "warnings": response.warnings,
        "cached": response.cached,
        "error_code": response.error_code,
        "usage": response.usage.model_dump(mode="json"),
        "trace_path": response.trace_path,
    }


def _print_response(response: CopilotResponse) -> None:
    print(f"status={response.status} route={response.route} refused={response.refused} cached={response.cached}")
    if response.error_code:
        print(f"error_code={response.error_code}")
    print("-" * 72)
    print(response.answer)
    print("-" * 72)
    if response.citations:
        print("引用：", "；".join(f"[{c.chunk_id}] 《{c.title}》" for c in response.citations))
    if response.sql:
        print("SQL：", response.sql)
    if response.sql_result:
        print(f"结果：{len(response.sql_result.rows)} 行，{response.sql_result.elapsed_ms:.1f} ms")
        for row in response.sql_result.rows[:5]:
            print("  ", row)
        if len(response.sql_result.rows) > 5:
            print(f"   ... 其余 {len(response.sql_result.rows) - 5} 行见 --json 输出")
    if response.action:
        a = response.action
        print(
            f"动作：{a.action_id} | {a.action_type} | 订单 {a.order_id} | 金额 ¥{a.amount_cny:,.2f} | "
            f"风险 {a.risk_level} | 状态 {a.status}"
        )
    if response.status == "pending_approval":
        print(
            f"待审批：请运行 ops-copilot resume {response.thread_id} --approve  "
            f"(或调用 POST /api/resume)"
        )
    if response.warnings:
        print("warnings：", ", ".join(response.warnings))
    u = response.usage
    print(
        f"usage：steps={u.steps} tools={u.tool_calls} llm_calls={u.llm_calls} "
        f"tokens={u.total_tokens} cost=¥{u.cost_cny:.6f} elapsed={u.elapsed_ms:.1f}ms"
    )
    if response.trace_path:
        print("trace：", response.trace_path)


# ── self-check ──────────────────────────────────────────────
def cmd_self_check(args: argparse.Namespace, settings: Settings) -> int:
    from .errors import SqlGuardError
    from .graph.deps import build_dependencies
    from .models import QueryPlan
    from .sql.guard import SqlGuard

    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    add(
        "config",
        True,
        f"provider={settings.llm_provider} model={settings.llm_model} warehouse={settings.warehouse_dir}",
    )
    try:
        deps = build_dependencies(settings)
    except Exception as exc:  # noqa: BLE001
        add("bootstrap", False, f"{type(exc).__name__}: {exc}")
        _print_json({"ok": False, "checks": checks})
        return 1

    try:
        layer = deps.layer
        add("semantic_layer", True, f"metrics={len(layer.metrics)} dimensions={len(layer.dimensions)}")
        sql = layer.build_sql(QueryPlan(metrics=["refund_rate"], dimensions=["category"]))
        add("sql_builder", "dwd_orders" in sql and "LIMIT" in sql.upper(), sql[:120])

        health = deps.warehouse.health(full=True)
        add(
            "warehouse",
            bool(health.get("ok")),
            f"orders={health.get('rows'):,} tickets={health.get('tickets'):,} files={health.get('files')}",
        )
        guard = SqlGuard(max_rows=settings.max_sql_rows)
        rejected = 0
        for bad in (
            "DROP TABLE dwd_orders",
            "SELECT * FROM dwd_orders",
            "SELECT o.order_id FROM dwd_orders o; DELETE FROM dwd_orders",
            "SELECT * FROM read_parquet('x.parquet')",
        ):
            try:
                guard.validate_and_rewrite(bad, regions=["华东"])
            except SqlGuardError:
                rejected += 1
        add("sql_guard_blocks", rejected == 4, f"拦截 {rejected}/4 个危险 SQL 样例")
        good = guard.validate_and_rewrite(
            "SELECT o.region, SUM(o.paid_amount) AS paid_amount FROM dwd_orders o GROUP BY o.region LIMIT 99999",
            regions=["华东"],
        )
        add(
            "sql_guard_rls_limit",
            good.applied_rls and "IN ('华东')" in good.sql and f"LIMIT {settings.max_sql_rows}" in good.sql.upper(),
            good.sql[-120:],
        )
        hits = deps.retriever.search("生鲜签收后 48 小时还能无理由退货吗", top_k=3)
        add(
            "hybrid_retrieval",
            bool(hits) and hits[0].chunk.doc_id in ("POL-FRESH-002", "POL-REFUND-001"),
            f"top={[(h.chunk.chunk_id, round(h.score, 3)) for h in hits[:2]]}",
        )
        st = deps.cache.snapshot_stats()
        add("semantic_cache", isinstance(st, dict), f"entries={st.get('entries')} threshold={st.get('threshold')}")
        ast = deps.actions.stats()
        add("action_store", "total" in ast, f"total={ast.get('total')} by_status={ast.get('by_status')}")
        llm_info = f"provider={getattr(deps.llm, 'provider', 'offline')} model={getattr(deps.llm, 'model', 'n/a')}"
        offline_note = "（离线确定性模式）" if settings.llm_provider == "offline" else "（真实模型已启用）"
        add("llm", True, llm_info + offline_note)
    finally:
        deps.close()

    ok = all(c["ok"] for c in checks)
    if args.json:
        _print_json({"ok": ok, "checks": checks})
    else:
        for c in checks:
            print(f"[{'OK' if c['ok'] else 'FAIL'}] {c['name']:22s} {c['detail']}")
        print(f"\nself-check: {'PASS' if ok else 'FAIL'} ({sum(1 for c in checks if c['ok'])}/{len(checks)})")
    return 0 if ok else 1


# ── generate-warehouse ──────────────────────────────────────
def cmd_generate_warehouse(args: argparse.Namespace, settings: Settings) -> int:
    from .warehouse.generator import PROFILES, generate_profile, generate_warehouse

    force = bool(args.force)
    start = time.perf_counter()
    if args.rows:
        rows = int(args.rows)
        tickets = int(args.tickets) if args.tickets else max(10, rows // 25)
        manifest = generate_warehouse(settings.warehouse_dir, rows=rows, tickets=min(tickets, rows), force=force)
    else:
        if args.profile not in PROFILES:
            print(f"未知 profile：{args.profile}（可选：{', '.join(PROFILES)}）", file=sys.stderr)
            return 2
        manifest = generate_profile(settings.warehouse_dir, args.profile, force=force)
    wall = time.perf_counter() - start
    report = {
        "warehouse_dir": str(settings.warehouse_dir),
        "profile": manifest.get("profile") or args.profile or "custom",
        "rows": manifest.get("rows"),
        "tickets": manifest.get("tickets"),
        "files": manifest.get("files"),
        "total_bytes": manifest.get("total_bytes"),
        "total_mb": round(float(manifest.get("total_bytes") or 0) / 1024 / 1024, 2),
        "generation_seconds": manifest.get("elapsed_seconds"),
        "wall_seconds": round(wall, 3),
        "paid_amount_sum": manifest.get("paid_amount_sum"),
        "refund_amount_sum": manifest.get("refund_amount_sum"),
        "start_date": manifest.get("start_date"),
        "end_date": manifest.get("end_date"),
    }
    if args.json:
        _print_json(report)
    else:
        print(
            f"数仓就绪：{report['rows']:,} 订单 / {report['tickets']:,} 工单 · {report['total_mb']} MB · "
            f"生成 {report['generation_seconds']}s（profile={report['profile']}）\n"
            f"校验和：paid={report['paid_amount_sum']} refund={report['refund_amount_sum']}"
        )
    return 0


# ── ask / resume ────────────────────────────────────────────
def _build_service(settings: Settings) -> CopilotService:
    return CopilotService(settings)


def cmd_ask(args: argparse.Namespace, settings: Settings) -> int:
    svc = _build_service(settings)
    try:
        user = UserContext(user_id=args.user_id, role=args.role, regions=_parse_regions(args.regions))
        auto: bool | None = None
        if args.auto_approve:
            auto = True
        elif args.auto_reject:
            auto = False
        question = " ".join(args.question).strip()
        response = svc.ask(
            question,
            user,
            thread_id=args.thread_id,
            auto_approve=auto,
            use_cache=False if args.no_cache else None,
        )
        if args.json:
            _print_json(_response_brief(response))
        else:
            _print_response(response)
        return 0 if response.status != "error" else 1
    finally:
        svc.close()


def cmd_resume(args: argparse.Namespace, settings: Settings) -> int:
    svc = _build_service(settings)
    try:
        if args.approve == args.reject:
            print("必须且只能指定 --approve 或 --reject 之一", file=sys.stderr)
            return 2
        approver = UserContext(user_id=args.approver_id, role=args.approver_role)
        response = svc.resume(
            args.thread_id,
            approved=bool(args.approve),
            approver=approver,
            comment=args.comment or "",
        )
        if args.json:
            _print_json(_response_brief(response))
        else:
            _print_response(response)
        return 0 if response.status != "error" else 1
    finally:
        svc.close()


# ── eval ────────────────────────────────────────────────────
def _resolve_suite_path(settings: Settings, suite: str) -> Path:
    p = Path(suite)
    if p.exists():
        return p
    for base in (PROJECT_ROOT / "evals", settings.eval_golden_path.parent, Path.cwd() / "evals"):
        candidate = base / f"{suite}.json"
        if candidate.exists():
            return candidate
    return settings.eval_golden_path if suite == "golden" else p


def cmd_eval(args: argparse.Namespace, settings: Settings) -> int:
    from .eval import (
        EvalRunner,
        evaluate_gate,
        isolated_eval_service,
        load_baseline,
        load_suite,
        write_baseline,
        write_report,
    )
    from .eval.runner import _METRIC_ORDER

    suite_path = _resolve_suite_path(settings, args.suite)
    baseline_path = Path(args.baseline) if args.baseline else settings.eval_baseline_path
    report_dir = Path(args.report_dir) if args.report_dir else settings.reports_dir / "eval"
    if not report_dir.is_absolute():
        report_dir = Path.cwd() / report_dir
    suite = load_suite(suite_path)
    with isolated_eval_service(settings) as svc:
        report = EvalRunner(svc).run(suite, use_cache=args.use_cache)
    json_path, md_path = write_report(report, report_dir)
    baseline = load_baseline(baseline_path)
    gate_result = evaluate_gate(report.metrics, baseline, tolerance_override=args.tolerance)
    if args.update_baseline:
        thresholds = dict(baseline.get("thresholds") or {})
        write_baseline(report.metrics, baseline_path, suite=suite.suite, thresholds=thresholds)
    gate_failed = not gate_result.passed and not args.no_gate
    payload = {
        "suite": report.suite,
        "summary": report.summary_line(),
        "metrics": {k: report.metrics.get(k) for k in _METRIC_ORDER if k in report.metrics},
        "category_metrics": report.category_metrics,
        "gate": gate_result.to_dict(),
        "gate_passed": gate_result.passed,
        "report_json": str(json_path),
        "report_markdown": str(md_path),
        "baseline_path": str(baseline_path),
        "failed_cases": [c.case_id for c in report.cases if not c.passed],
    }
    if args.json:
        _print_json(payload)
    else:
        print(report.summary_line())
        print("文件：", json_path, "|", md_path)
        print("门禁：", gate_result.summary())
        for issue in gate_result.issues:
            print("  -", issue.describe())
        failed = [c for c in report.cases if not c.passed]
        if failed:
            print("失败用例：")
            for c in failed:
                for o in c.outcomes:
                    if not o.passed:
                        print(f"  - {c.case_id}: {o.question[:48]} 失败断言 {o.failures}")
    return 1 if gate_failed else 0


# ── benchmark ───────────────────────────────────────────────
_BENCH_QUESTIONS: tuple[tuple[str, str, list[str] | None], ...] = (
    ("2026年Q3 华东区各品类的退款率排名", "analyst", ["华东"]),
    ("2026年Q3 各区域实付销售额最高的是哪个区域？", "manager", None),
    ("2026年Q3 各渠道的订单量", "analyst", ["华东"]),
    ("2026年7月各工单类型的平均处理时长", "manager", None),
    ("2026年Q3 华东区服饰品类的延迟发货率是多少？延迟发货超过 48 小时怎么赔付？", "analyst", ["华东"]),
    ("生鲜类商品签收后 48 小时还能无理由退货吗？", "analyst", ["华东"]),
    ("优惠券补偿金额超过多少需要更高级别审批？", "manager", None),
)


def cmd_benchmark(args: argparse.Namespace, settings: Settings) -> int:
    from .eval.runner import _percentile

    # 基准测试不复用历史缓存，但会额外做一次缓存探针
    svc = _build_service(settings)
    try:
        rounds = max(1, int(args.rounds))
        svc.deps.cache.clear()
        latencies: list[float] = []
        by_route: dict[str, list[float]] = {}
        rows_returned = 0
        errors = 0
        total_tokens = 0
        total_cost = 0.0
        started = time.perf_counter()
        for _ in range(rounds):
            for idx, (question, role, regions) in enumerate(_BENCH_QUESTIONS):
                user = UserContext(user_id=f"bench-{role}", role=role, regions=regions)
                resp = svc.ask(question, user, thread_id=f"bench-{idx}-{time.time_ns()}", use_cache=False)
                lat = float(resp.usage.elapsed_ms) if resp.usage and resp.usage.elapsed_ms else 0.0
                latencies.append(lat)
                by_route.setdefault(resp.route, []).append(lat)
                if resp.sql_result:
                    rows_returned += len(resp.sql_result.rows)
                if resp.error_code:
                    errors += 1
                total_tokens += resp.usage.total_tokens if resp.usage else 0
                total_cost += resp.usage.cost_cny if resp.usage else 0.0
        wall = (time.perf_counter() - started) * 1000
        # 缓存探针：同一问题问两次（第一次 miss 写入，第二次命中）
        svc.deps.cache.clear()
        user = UserContext(user_id="bench-cache", role="manager")
        probe_q = _BENCH_QUESTIONS[0][0]
        miss = svc.ask(probe_q, user, thread_id="bench-cache-1", use_cache=True)
        hit = svc.ask(probe_q, user, thread_id="bench-cache-2", use_cache=True)
        miss_ms = float(miss.usage.elapsed_ms or 0.0)
        hit_ms = float(hit.usage.elapsed_ms or 0.0)
        health = svc.warehouse_health()
        payload = {
            "warehouse": {
                "rows": health.get("rows"),
                "tickets": health.get("tickets"),
                "files": health.get("files"),
                "total_bytes": health.get("total_bytes"),
                "total_mb": round(float(health.get("total_bytes") or 0) / 1024 / 1024, 2),
            },
            "rounds": rounds,
            "requests": len(latencies),
            "errors": errors,
            "latency_ms": {
                "avg": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
                "p50": round(_percentile(latencies, 0.5), 2),
                "p95": round(_percentile(latencies, 0.95), 2),
                "max": round(max(latencies), 2) if latencies else 0.0,
            },
            "by_route_ms": {k: round(sum(v) / len(v), 2) for k, v in sorted(by_route.items())},
            "rows_returned": rows_returned,
            "wall_ms": round(wall, 1),
            "total_tokens": total_tokens,
            "total_cost_cny": round(total_cost, 6),
            "cache_probe": {
                "first_miss_ms": round(miss_ms, 2),
                "second_hit_ms": round(hit_ms, 2),
                "second_cached": bool(hit.cached),
                "speedup": round(miss_ms / hit_ms, 1) if hit_ms > 0 else None,
            },
        }
        if args.json:
            _print_json(payload)
        else:
            print(
                f"数仓：{payload['warehouse']['rows']:,} 订单 / {payload['warehouse']['tickets']:,} 工单 · "
                f"{payload['warehouse']['total_mb']} MB"
            )
            print(
                f"基准：{payload['requests']} 次请求（{rounds} 轮 × {len(_BENCH_QUESTIONS)} 问）· "
                f"avg={payload['latency_ms']['avg']}ms p50={payload['latency_ms']['p50']}ms "
                f"p95={payload['latency_ms']['p95']}ms max={payload['latency_ms']['max']}ms · errors={errors}"
            )
            print("按路由：", payload["by_route_ms"])
            print(
                f"缓存探针：miss={payload['cache_probe']['first_miss_ms']}ms → "
                f"hit={payload['cache_probe']['second_hit_ms']}ms（cached={payload['cache_probe']['second_cached']}，"
                f"加速 {payload['cache_probe']['speedup']}x）"
            )
        return 0 if errors == 0 else 1
    finally:
        svc.close()


# ── serve ───────────────────────────────────────────────────
_INDEX_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Enterprise Ops Copilot · 控制台</title>
<style>
:root{color-scheme:dark}
body{margin:0;font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;background:#0b1020;color:#e6ecff}
.wrap{max-width:960px;margin:0 auto;padding:28px 18px 60px}
h1{font-size:22px;margin:0 0 4px}.sub{color:#8b9bd6;font-size:13px;margin-bottom:18px}
.card{background:#131a33;border:1px solid #23305c;border-radius:14px;padding:16px;margin-bottom:14px}
textarea{width:100%;box-sizing:border-box;min-height:84px;background:#0d1429;color:#e6ecff;
border:1px solid #2a3a6b;border-radius:10px;padding:10px;font-size:15px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:10px}
select,input{background:#0d1429;color:#e6ecff;border:1px solid #2a3a6b;border-radius:8px;padding:7px 10px;
font-size:13px}
button{background:linear-gradient(135deg,#4f7cff,#7a5cff);color:#fff;border:0;border-radius:9px;
padding:9px 18px;font-size:14px;cursor:pointer}
button:disabled{opacity:.5;cursor:wait}
pre{white-space:pre-wrap;word-break:break-word;background:#0d1429;border-radius:10px;padding:12px;font-size:13.5px;line-height:1.65;margin:0}
.meta{color:#8b9bd6;font-size:12px;margin-top:8px;line-height:1.6}
.tag{display:inline-block;padding:2px 8px;border-radius:999px;background:#1e2b52;color:#9fb6ff;
font-size:12px;margin-right:6px}
.q{cursor:pointer;color:#9fb6ff;font-size:12.5px;margin-right:12px;text-decoration:underline dotted}
</style></head><body><div class="wrap">
<h1>Enterprise Ops Copilot</h1>
<div class="sub">LangGraph 编排 · 千万级 DuckDB 数仓 · 混合检索 · 语义缓存 · 审批幂等审计</div>
<div class="card">
<textarea id="q" placeholder="输入问题，例如：2026年Q3 华东区各品类的退款率排名，最高的品类是哪个？
另外生鲜类商品签收后 48 小时还能无理由退货吗？"></textarea>
<div class="row">
<select id="role">
<option value="manager">manager（全区域）</option>
<option value="analyst">analyst（仅查询）</option>
<option value="operator">operator（可发起动作）</option>
</select>
<input id="regions" placeholder="区域，如 华东（留空=全部）" size="16">
<button id="send">提问</button>
<span style="color:#8b9bd6;font-size:12px">示例：</span>
<span class="q" data-q="2026年Q3 华东区各品类的退款率排名">退款率排名</span>
<span class="q" data-q="生鲜类商品签收后 48 小时还能无理由退货吗？">生鲜退货政策</span>
<span class="q" data-q="2026年Q3 各区域实付销售额最高的是哪个区域？">最高销售额区域</span>
</div>
<div class="row" id="approvalRow" style="display:none">
<button id="approve">批准并执行</button><button id="reject" style="background:#3a2130">驳回</button>
<span id="approvalInfo" class="meta"></span>
</div>
</div>
<div class="card"><pre id="out">等待提问…</pre><div class="meta" id="meta"></div></div>
</div>
<script>
let threadId = null;
const $ = id => document.getElementById(id);
async function call(path, body){
  const r = await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  return await r.json();
}
function render(d){
  threadId = d.thread_id || threadId;
  $('out').textContent = d.answer || '(无返回)';
  const u = d.usage || {};
  $('meta').innerHTML =
    '<span class="tag">route='+(d.route||'-')+'</span>'+
    '<span class="tag">status='+(d.status||'-')+'</span>'+
    '<span class="tag">cached='+(d.cached? 'true':'false')+'</span>'+
    '<span class="tag">elapsed='+(u.elapsed_ms||0)+'ms</span>'+
    (d.sql ? '<br>SQL：'+d.sql : '')+
    (d.error_code ? '<br>error：'+d.error_code : '');
  $('approvalRow').style.display = d.status === 'pending_approval' ? 'flex' : 'none';
  if(d.status === 'pending_approval'){
    $('approvalInfo').textContent = 'thread=' + d.thread_id + '；动作 ' + (d.action? d.action.action_id : '-');
  }
  $('send').disabled = false;
}
$('send').onclick = async () => {
  const q = $('q').value.trim(); if(!q) return;
  $('send').disabled = true; threadId = null;
  const regionsRaw = $('regions').value.trim();
  const regions = regionsRaw ? regionsRaw.split(/[,，]/).map(s=>s.trim()).filter(Boolean) : null;
  try{
    const d = await call('/api/ask',{question:q, role:$('role').value, regions, user_id:'web-'+$('role').value});
    render(d);
  }catch(e){ $('out').textContent = '请求失败：'+e; $('send').disabled=false; }
};
async function decide(approved){
  if(!threadId) return;
  try{
    const d = await call('/api/resume',{thread_id:threadId, approved, comment: approved?'web 批准':'web 驳回'});
    render(d);
  }catch(e){ $('out').textContent = '审批失败：'+e; }
}
$('approve').onclick = () => decide(true);
$('reject').onclick = () => decide(false);
document.querySelectorAll('.q').forEach(el => el.onclick = () => { $('q').value = el.dataset.q; });
</script></body></html>"""


def _make_handler(service: CopilotService) -> type:
    from http.server import BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        server_version = "OpsCopilot/0.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 - 静默默认访问日志
            return

        def _send(self, status: int, payload: Any, content_type: str = "application/json; charset=utf-8") -> None:
            if isinstance(payload, dict | list):
                body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            elif isinstance(payload, str):
                body = payload.encode("utf-8")
            else:
                body = payload
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {}
            return data if isinstance(data, dict) else {}

        def _user(self, data: dict[str, Any], *, default_role: str = "analyst") -> UserContext:
            user = data.get("user") if isinstance(data.get("user"), dict) else data
            regions = user.get("regions")
            if isinstance(regions, str):
                regions = _parse_regions(regions)
            role = str(user.get("role") or default_role)
            if role not in ("analyst", "operator", "manager"):
                role = default_role
            return UserContext(user_id=str(user.get("user_id") or "api-user"), role=role, regions=regions)  # type: ignore[arg-type]

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, _INDEX_HTML, "text/html; charset=utf-8")
                return
            if path in ("/api/health", "/health"):
                try:
                    health = service.warehouse_health()
                    self._send(
                        200,
                        {
                            "ok": True,
                            "provider": service.settings.llm_provider,
                            "warehouse": health,
                            "cache": service.cache_stats(),
                            "actions": service.action_stats(),
                        },
                    )
                except Exception as exc:  # noqa: BLE001
                    self._send(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                return
            if path == "/api/stats":
                self._send(200, {"cache": service.cache_stats(), "actions": service.action_stats()})
                return
            if path == "/api/actions":
                self._send(200, {"actions": service.recent_actions(limit=20)})
                return
            if path == "/api/trace":
                from urllib.parse import parse_qs, urlparse

                query = parse_qs(urlparse(self.path).query)
                run_id = (query.get("run_id") or [""])[0]
                self._send(200, {"run_id": run_id, "spans": service.trace(run_id) if run_id else []})
                return
            self._send(404, {"error": "not_found", "path": path})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            data = self._read_json()
            try:
                if path == "/api/ask":
                    question = str(data.get("question") or "").strip()
                    user = self._user(data)
                    auto = data.get("auto_approve")
                    auto = None if auto is None else bool(auto)
                    thread_id = data.get("thread_id") or None
                    use_cache = data.get("use_cache")
                    use_cache = None if use_cache is None else bool(use_cache)
                    resp = service.ask(
                        question,
                        user,
                        thread_id=thread_id,
                        auto_approve=auto,
                        use_cache=use_cache,
                    )
                    self._send(200, resp.model_dump(mode="json"))
                    return
                if path == "/api/resume":
                    thread_id = str(data.get("thread_id") or "")
                    approved = bool(data.get("approved"))
                    approver = self._user(data, default_role="manager")
                    if not data.get("authorize_manager") and data.get("approver") is None and not data.get("role"):
                        approver = UserContext(user_id=approver.user_id, role="manager")
                    comment = str(data.get("comment") or "")
                    resp = service.resume(thread_id, approved=approved, approver=approver, comment=comment)
                    self._send(200, resp.model_dump(mode="json"))
                    return
                self._send(404, {"error": "not_found", "path": path})
            except OpsCopilotError as exc:
                self._send(400, {"error": exc.code, "message": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"error": "internal_error", "message": f"{type(exc).__name__}: {exc}"})

    return Handler


def cmd_serve(args: argparse.Namespace, settings: Settings) -> int:
    from http.server import ThreadingHTTPServer

    service = _build_service(settings)
    handler = _make_handler(service)
    host = args.host
    port = int(args.port)
    server = ThreadingHTTPServer((host, port), handler)
    print(f"Enterprise Ops Copilot 控制台已启动：http://{host}:{port}  (Ctrl+C 退出)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭…")
    finally:
        server.server_close()
        service.close()
    return 0


# ── argparse ────────────────────────────────────────────────
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ops-copilot",
        description="Enterprise Ops Copilot：LangGraph + Harness 驱动的企业经营分析与售后处置 Agent",
    )
    parser.add_argument("--version", action="version", version="ops-copilot 0.1.0")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("self-check", help="检查配置、数仓、语义层、SQL 守卫、检索、缓存与动作存储")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_self_check)

    p = sub.add_parser("generate-warehouse", help="生成 / 复用合成数仓（demo=5 万，large=1000 万订单）")
    p.add_argument("--profile", default="demo", help="demo | large")
    p.add_argument("--rows", type=int, default=0, help="自定义订单行数（覆盖 profile）")
    p.add_argument("--tickets", type=int, default=0, help="自定义工单行数")
    p.add_argument("--force", action="store_true", help="强制重新生成")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_generate_warehouse)

    p = sub.add_parser("ask", help="提问（分析 / 政策 / 混合 / 审批动作）")
    p.add_argument("question", nargs="+")
    p.add_argument("--role", default="analyst", choices=["analyst", "operator", "manager"])
    p.add_argument("--user-id", default="cli-user")
    p.add_argument("--regions", default=None, help="区域列表，如 华东,华南；留空表示不限制")
    p.add_argument("--thread-id", default=None, help="复用线程（多轮追问）")
    p.add_argument("--auto-approve", action="store_true", help="动作自动审批通过（仅演示用）")
    p.add_argument("--auto-reject", action="store_true", help="动作自动审批驳回（仅演示用）")
    p.add_argument("--no-cache", action="store_true", help="跳过语义缓存")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser("resume", help="恢复挂起的审批（仅 manager）")
    p.add_argument("thread_id")
    p.add_argument("--approve", action="store_true")
    p.add_argument("--reject", action="store_true")
    p.add_argument("--approver-role", default="manager", choices=["analyst", "operator", "manager"])
    p.add_argument("--approver-id", default="manager-cli")
    p.add_argument("--comment", default="")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("eval", help="运行 Eval Harness 黄金集与回归门禁")
    p.add_argument("--suite", default="golden", help="套件名（evals/<name>.json）或 JSON 路径")
    p.add_argument("--report-dir", default=None, help="报告输出目录（默认 reports/eval）")
    p.add_argument("--baseline", default=None, help="基线 JSON 路径（默认 evals/baseline.json）")
    p.add_argument("--tolerance", type=float, default=None, help="覆盖基线容差")
    p.add_argument("--no-gate", action="store_true", help="只跑评测不执行门禁退出码")
    p.add_argument("--update-baseline", action="store_true", help="用本次指标更新基线 metrics")
    p.add_argument("--use-cache", action="store_true", help="启用语义缓存（默认关闭以测真实链路）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("benchmark", help="延迟 / 缓存加速基准（可配合 --profile large 数仓）")
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_benchmark)

    p = sub.add_parser("serve", help="启动本地 Web 控制台 + JSON API")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.set_defaults(func=cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        settings = load_settings()
    except OpsCopilotError as exc:
        print(f"配置错误（{exc.code}）：{exc}", file=sys.stderr)
        return 2
    try:
        return int(args.func(args, settings) or 0)
    except OpsCopilotError as exc:
        print(f"执行失败（{exc.code}）：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
