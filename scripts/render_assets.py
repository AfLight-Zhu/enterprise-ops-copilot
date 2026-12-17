"""根据 reports/ 下的真实评测与基准结果生成 README 引用的 4 张 SVG 图。

用法：python scripts/render_assets.py
输出：assets/architecture.svg、langgraph-workflow.svg、benchmark-latency.svg、eval-scorecard.svg
"""

# ruff: noqa: E501 —— SVG 内联文案较长

from __future__ import annotations

import json
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
REPORTS = ROOT / "reports"

FONT = "Segoe UI, PingFang SC, Microsoft YaHei, Noto Sans SC, sans-serif"
INK = "#0f172a"
MUTED = "#475569"
LINE = "#cbd5e1"
CARD = "#ffffff"
BG = "#f8fafc"
INDIGO = "#4f46e5"
INDIGO_BG = "#eef2ff"
TEAL = "#0d9488"
TEAL_BG = "#ccfbf1"
AMBER = "#b45309"
AMBER_BG = "#fef3c7"
ROSE = "#be123c"
ROSE_BG = "#ffe4e6"
SLATE_BG = "#e2e8f0"


def text(x: float, y: float, s: str, size: int = 13, fill: str = INK, weight: str = "400", anchor: str = "start") -> str:
    return (
        f'<text x="{x}" y="{y}" font-family="{FONT}" font-size="{size}" font-weight="{weight}" '
        f'fill="{fill}" text-anchor="{anchor}">{escape(s)}</text>'
    )


def rect(
    x: float,
    y: float,
    w: float,
    h: float,
    fill: str = CARD,
    stroke: str = LINE,
    rx: float = 10,
    sw: float = 1.2,
    dash: str | None = None,
) -> str:
    extra = f' stroke-dasharray="{dash}"' if dash else ""
    return (
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" '
        f'stroke="{stroke}" stroke-width="{sw}"{extra}/>'
    )


def arrow(x1: float, y1: float, x2: float, y2: float, color: str = SLATE_BG, sw: float = 1.6, dash: str | None = None) -> str:
    extra = f' stroke-dasharray="{dash}"' if dash else ""
    return (
        f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="{sw}" '
        f'marker-end="url(#arrow)"{extra}/>'
    )


def svg_doc(w: int, h: int, body: str, defs_extra: str = "") -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img">\n'
        f"  <defs>\n"
        f'    <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">\n'
        f'      <path d="M0,0 L10,5 L0,10 z" fill="#94a3b8"/>\n'
        f"    </marker>\n{defs_extra}"
        f"  </defs>\n"
        f'  <rect x="0" y="0" width="{w}" height="{h}" rx="14" fill="{BG}"/>\n'
        f"  {body}\n"
        f"</svg>\n"
    )


def render_architecture() -> str:
    b: list[str] = []
    b.append(text(36, 44, "Enterprise Ops Copilot · 总体架构", 22, INK, "700"))
    b.append(text(36, 68, "LangGraph 编排 · Agent/Eval Harness · 千万级 DuckDB 数仓 · 混合检索 · 语义缓存 · 人工审批审计", 12, MUTED))

    # 接入层
    b.append(rect(36, 96, 190, 274, "#ffffff", LINE, 12))
    b.append(text(56, 122, "接入层", 14, INK, "700"))
    entries = [
        ("CLI · ops-copilot", "ask / resume / eval / serve"),
        ("HTTP · :8000", "/api/ask /api/resume"),
        ("Web 控制台", "serve · 内置 HTML/API"),
        ("Python API", "CopilotService"),
    ]
    for i, (t1, t2) in enumerate(entries):
        y = 140 + i * 55
        b.append(rect(52, y, 158, 46, INDIGO_BG, "#c7d2fe", 8))
        b.append(text(64, y + 19, t1, 12, INDIGO, "700"))
        b.append(text(64, y + 35, t2, 10, MUTED))

    # 编排层
    b.append(rect(252, 96, 610, 256, "#ffffff", "#a5b4fc", 12, 1.5))
    b.append(text(272, 124, "LangGraph 编排层 · StateGraph(CopilotState) · SqliteSaver 检查点 · recursion_limit=60", 13, INDIGO, "700"))
    # triage
    b.append(rect(480, 142, 150, 40, INDIGO, INDIGO, 8))
    b.append(text(555, 167, "triage 意图路由", 13, "#ffffff", "700", "middle"))
    routes = [
        ("analytics", "语义解析→SQL 守卫→执行", INDIGO_BG, "#4f46e5"),
        ("policy", "混合检索→引用作答", TEAL_BG, TEAL),
        ("hybrid", "Fork② → policy_sync → 综合", AMBER_BG, AMBER),
        ("action", "提案→审批 interrupt", ROSE_BG, ROSE),
    ]
    for i, (name, desc, fill, col) in enumerate(routes):
        x = 272 + i * 147
        b.append(rect(x, 212, 132, 58, fill, col, 8, 1.3))
        b.append(text(x + 12, 236, name, 13, col, "700"))
        b.append(text(x + 12, 255, desc, 10, MUTED))
        b.append(arrow(500 + i * 18, 182, x + 66, 212))
    b.append(rect(380, 292, 160, 36, "#e0e7ff", INDIGO, 8))
    b.append(text(460, 315, "critic 自检 + 有界修订", 12, INDIGO, "700", "middle"))
    b.append(rect(590, 292, 130, 36, INDIGO, INDIGO, 8))
    b.append(text(655, 315, "finalize 收口", 12, "#ffffff", "700", "middle"))
    b.append(arrow(540, 310, 590, 310, "#818cf8"))
    b.append(text(272, 344, "追问继承（thread_id）· 人工审批 Command(resume=decision) · 幂等 action_id", 11, MUTED))

    # Harness 列
    b.append(rect(886, 96, 278, 256, "#ffffff", "#fcd34d", 12, 1.5))
    b.append(text(906, 124, "Harness 运行时与护栏", 14, AMBER, "700"))
    items = [
        ("运行预算", "steps / tools / tokens / 成本 / 墙钟"),
        ("ToolRegistry", "超时 · 指数退避重试 · 熔断器"),
        ("Tracer", "JSONL span · 气泡时间线"),
        ("输入护栏", "PII 脱敏 · 注入检测 · 风险分级"),
    ]
    for i, (t1, t2) in enumerate(items):
        y = 142 + i * 50
        b.append(rect(902, y, 246, 40, AMBER_BG, "#fde68a", 8))
        b.append(text(914, y + 17, t1, 12, AMBER, "700"))
        b.append(text(914, y + 32, t2, 10, MUTED))

    # 底层四块
    cards = [
        ("语义层 & SQL Guard", ["9 指标 / 7 维度 · 自然语言→SQL", "单条只读 SELECT · 表白名单", "RLS: alias.region IN (…) · LIMIT 200"], INDIGO_BG, "#c7d2fe", INDIGO),
        ("DuckDB 数仓（千万级）", ["dwd_orders 10,000,000 行", "dwd_tickets 500,000 行", "4 个 parquet · 158.42 MB · 8.3 s 生成"], TEAL_BG, "#99f6e4", TEAL),
        ("混合检索（政策语料）", ["BM25(k1=1.2, b=0.75) + 512 维向量", "RRF 融合 + 启发式重排", "12 篇制度 / 16 chunks · [chunk_id] 引用"], AMBER_BG, "#fde68a", AMBER),
        ("动作审批与审计", ["parse_action_request · 30 天频控", "pending → approved / rejected → executed", "幂等 action_id · actions.sqlite 审计"], ROSE_BG, "#fecdd3", ROSE),
    ]
    for i, (title, lines, fill, stroke, col) in enumerate(cards):
        x = 36 + i * 286
        y = 388
        b.append(rect(x, y, 268, 132, "#ffffff", stroke, 12, 1.5))
        b.append(rect(x, y, 268, 34, fill, stroke, 12))
        b.append(text(x + 14, y + 22, title, 13, col, "700"))
        for j, line in enumerate(lines):
            b.append(text(x + 14, y + 58 + j * 24, line, 11, INK))

    # 缓存条
    b.append(rect(36, 538, 1128, 48, "#ffffff", "#a7f3d0", 10))
    b.append(text(56, 567, "语义缓存：NFKC + 同义词规范化 → 精确命中｜余弦相似 ≥ 0.97｜按 role | regions 隔离｜SQLite 持久化 · TTL 3600 s · LRU 256", 12, TEAL, "600"))
    # 连接箭头
    b.append(arrow(226, 340, 252, 340))
    b.append(arrow(862, 224, 886, 224))
    b.append(arrow(700, 352, 700, 388, "#94a3b8", 1.4, "4 5"))
    return svg_doc(1200, 616, "\n  ".join(b))


def _poly(points: list[tuple[float, float]], color: str = SLATE_BG, sw: float = 1.6, dash: str | None = None) -> str:
    pts = " ".join(f"{x},{y}" for x, y in points)
    extra = f' stroke-dasharray="{dash}"' if dash else ""
    return (
        f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="{sw}" '
        f'marker-end="url(#arrow)"{extra}/>'
    )


def render_workflow() -> str:
    b: list[str] = []
    b.append(text(36, 42, "LangGraph 工作流 · 14 节点 / 4 条主链路", 22, INK, "700"))
    b.append(text(36, 66, "实线 = 主流程；虚线 = 条件分支 / 并行扇出 / 修订回路；hybrid 通过 Send 并行分发，policy_sync 汇聚后 synthesize_hybrid 只执行一次", 12, MUTED))

    def node(x: float, y: float, w: float, h: float, name: str, sub: str, fill: str, stroke: str, col: str) -> None:
        b.append(rect(x, y, w, h, fill, stroke, 10, 1.4))
        b.append(text(x + w / 2, y + h / 2 - 3, name, 13, col, "700", "middle"))
        b.append(text(x + w / 2, y + h / 2 + 14, sub, 10, MUTED, "400", "middle"))

    # 第一层：入口
    node(500, 86, 170, 52, "triage", "意图路由 / 口径校验", INDIGO, INDIGO, "#ffffff")

    # 第二层：四条链路的执行节点
    node(40, 176, 150, 54, "analytics_plan", "语义解析 → build_sql", INDIGO_BG, "#818cf8", INDIGO)
    node(226, 176, 150, 54, "guard_execute", "SqlGuard RLS + DuckDB", INDIGO_BG, "#818cf8", INDIGO)
    node(412, 176, 152, 54, "summarize_sql", "结果摘要 + 可溯数值", INDIGO_BG, "#818cf8", INDIGO)
    node(626, 176, 152, 54, "retrieve_policy", "BM25 + 向量 + RRF", TEAL_BG, "#2dd4bf", TEAL)
    node(814, 176, 148, 54, "answer_policy", "引用作答 [chunk_id]", TEAL_BG, "#2dd4bf", TEAL)
    node(988, 176, 164, 54, "prepare_action", "权限 / 限额 / 幂等校验", ROSE_BG, "#fb7185", ROSE)

    # 第三层：汇聚与审批挂起
    node(676, 296, 140, 52, "policy_sync", "无副作用汇聚点", AMBER_BG, "#fbbf24", AMBER)
    node(390, 296, 196, 52, "synthesize_hybrid", "数据 + 制度 综合", AMBER, AMBER, "#ffffff")
    node(988, 296, 164, 52, "await_approval", "interrupt() 挂起", ROSE_BG, "#fb7185", ROSE)

    # 第四层：自检 / 修订 / 执行
    node(393, 400, 190, 52, "critic", "断言自检 / 修订判定", "#ffffff", INDIGO, INDIGO)
    node(700, 400, 140, 52, "revise", "≤ max_revisions", "#ffffff", INDIGO, INDIGO)
    node(988, 392, 164, 52, "execute_action", "审批通过后执行并审计", ROSE_BG, "#fb7185", ROSE)

    # 第五层：收口
    node(393, 520, 190, 52, "finalize", "汇总答案 / 用量 / 轨迹", INDIGO, INDIGO, "#ffffff")
    node(988, 520, 164, 52, "END", "返回 AskResponse", "#e2e8f0", "#94a3b8", INK)

    # triage 路由
    b.append(arrow(528, 138, 130, 176))
    b.append(text(150, 152, "analytics", 11, MUTED))
    b.append(arrow(598, 138, 690, 176))
    b.append(text(662, 152, "policy", 11, MUTED))
    b.append(arrow(664, 138, 1058, 176))
    b.append(text(928, 148, "action", 11, MUTED))
    # hybrid 并行扇出标注：triage 通过 Send 同时派发两条链路
    b.append(rect(678, 96, 320, 24, AMBER_BG, "#fbbf24", 7, 1.1))
    b.append(text(838, 112, "hybrid：Send × 2 → analytics_plan + retrieve_policy", 10, AMBER, "700", "middle"))

    # 分析链路
    b.append(arrow(190, 203, 226, 203))
    b.append(arrow(376, 203, 412, 203))
    b.append(arrow(488, 230, 488, 296))
    b.append(text(498, 268, "hybrid", 10, MUTED))
    # 仅 analytics：summarize_sql 直达 critic（跳过 synthesize_hybrid）
    b.append(_poly([(412, 220), (392, 220), (392, 436), (440, 436)], "#94a3b8", 1.4, "4 4"))

    # 制度链路
    b.append(arrow(778, 203, 814, 203))
    b.append(arrow(888, 230, 762, 296))
    b.append(text(790, 264, "hybrid", 10, MUTED))
    b.append(arrow(676, 322, 586, 322))
    b.append(arrow(488, 348, 488, 400))
    # 仅 policy：answer_policy 直达 critic（跳过 synthesize_hybrid）
    b.append(_poly([(930, 230), (945, 230), (945, 368), (620, 368), (620, 400)], "#94a3b8", 1.4, "4 4"))

    # 动作审批链路
    b.append(arrow(1070, 230, 1070, 296))
    b.append(arrow(1070, 348, 1070, 392))
    b.append(_poly([(988, 418), (960, 418), (960, 382), (576, 382), (576, 400)], "#fb7185", 1.6))
    b.append(text(982, 266, "校验失败 → finalize", 10, MUTED, anchor="end"))

    # critic / revise / finalize
    b.append(arrow(640, 426, 700, 426))
    b.append(text(646, 418, "未通过", 10, MUTED))
    b.append(_poly([(770, 452), (770, 486), (516, 486), (516, 452)], "#94a3b8", 1.4, "4 4"))
    b.append(arrow(470, 452, 470, 520))
    b.append(text(480, 506, "通过 / 达上限", 10, MUTED))
    b.append(arrow(583, 546, 988, 546))
    b.append(text(760, 538, "always", 10, MUTED))

    # 图例
    b.append(rect(36, 600, 1128, 68, "#ffffff", LINE, 10))
    b.append(text(56, 624, "14 节点：triage · analytics_plan · guard_execute · summarize_sql · retrieve_policy · answer_policy · policy_sync · synthesize_hybrid · prepare_action · await_approval · execute_action · critic · revise · finalize → END", 11, MUTED))
    b.append(text(56, 644, "虚线：analytics-only / policy-only 跳过综合直达 critic；hybrid 的 Send 并行扇出；修订回路。prepare_action 校验失败或拒答时直接 finalize（为清晰未画出）。", 11, MUTED))
    b.append(text(56, 660, "多轮上下文由 SqliteSaver 检查点 + history reducer 维护；审批恢复走 Command(resume={approved, approver, comment})，幂等键 action_id 防止重复执行。", 11, MUTED))
    return svg_doc(1200, 690, "\n  ".join(b))


def _bar(x: float, y: float, w: float, h: float, fill: str, label: str, value: str, sub: str = "", col: str = INK) -> str:
    out = [rect(x, y, w, h, fill, fill, 6)]
    out.append(text(x + w + 10, y + h / 2 + 4, value, 12, col, "700"))
    if label:
        out.append(text(x - 10, y + h / 2 + 4, label, 12, INK, "600", "end"))
    if sub:
        out.append(text(x + w + 10, y + h / 2 + 20, sub, 10, MUTED))
    return "\n".join(out)


def render_benchmark() -> str:
    bench = json.loads((REPORTS / "benchmark_large.json").read_text(encoding="utf-8"))
    lat = bench["latency_ms"]
    routes = bench["by_route_ms"]
    cache = bench["cache_probe"]
    wh = bench["warehouse"]

    b: list[str] = []
    b.append(text(36, 42, "千万级数仓基准 · 端到端延迟（ms）", 21, INK, "700"))
    b.append(
        text(
            36,
            66,
            f"{wh['rows']:,} 订单 / {wh['tickets']:,} 工单 · {wh['total_mb']} MB · 7 类问题 × {bench['rounds']} 轮 = {bench['requests']} 次请求 · 错误 {bench['errors']}",
            12,
            MUTED,
        )
    )

    # 面板 1：整体延迟分布
    b.append(rect(36, 88, 520, 250, "#ffffff", LINE, 12))
    b.append(text(56, 116, "整体延迟分位", 14, INK, "700"))
    max_v = max(lat["max"], max(routes.values())) * 1.22
    rows = [("avg 平均", lat["avg"], INDIGO), ("p50 中位", lat["p50"], "#6366f1"), ("p95 长尾", lat["p95"], AMBER), ("max 最大", lat["max"], ROSE)]
    for i, (label, val, col) in enumerate(rows):
        y = 138 + i * 46
        w = max(24.0, 330 * val / max_v)
        b.append(_bar(150, y, w, 26, col, label, f"{val:.1f} ms"))

    # 面板 2：分路由
    b.append(rect(576, 88, 560, 250, "#ffffff", LINE, 12))
    b.append(text(596, 116, "分路由平均延迟", 14, INK, "700"))
    rrows = [("analytics（SQL）", routes["analytics"], INDIGO), ("hybrid（数据+制度）", routes["hybrid"], AMBER), ("policy（制度问答）", routes["policy"], TEAL)]
    for i, (label, val, col) in enumerate(rrows):
        y = 140 + i * 54
        w = max(20.0, 300 * val / max_v)
        b.append(_bar(760, y, w, 28, col, label, f"{val:.1f} ms"))

    # 面板 3：语义缓存探针
    b.append(rect(36, 356, 1100, 120, "#ffffff", "#a7f3d0", 12))
    b.append(text(56, 384, "语义缓存探针（相同问题二次提问）", 14, TEAL, "700"))
    b.append(rect(56, 402, 250, 30, "#fda4af", "#fda4af", 6))
    b.append(text(66, 422, f"首次 MISS  {cache['first_miss_ms']:.1f} ms", 12, "#ffffff", "700"))
    b.append(rect(340, 402, 26, 30, TEAL, TEAL, 6))
    b.append(text(378, 422, f"二次 HIT  {cache['second_hit_ms']:.1f} ms（命中缓存，second_cached={str(cache['second_cached']).lower()}）", 12, TEAL, "700"))
    b.append(text(56, 458, f"提速约 {cache['speedup']:.1f}×；缓存键按 role | regions 隔离，写动作与拒答不入缓存。", 11, MUTED))

    b.append(text(36, 504, "注：延迟为离线确定性模式（无 LLM 网络调用）；真实 DeepSeek 单轮平均约 1.5 s，见评测记分卡。", 11, MUTED))
    return svg_doc(1172, 530, "\n  ".join(b))


def render_eval() -> str:
    off = json.loads((REPORTS / "eval" / "eval_report.json").read_text(encoding="utf-8"))
    ds = json.loads((REPORTS / "eval_deepseek" / "eval_report.json").read_text(encoding="utf-8"))

    b: list[str] = []
    b.append(text(36, 42, "Eval Harness 记分卡 · golden 套件（35 用例 / 37 轮）", 21, INK, "700"))
    b.append(text(36, 66, "同一套断言分别在离线确定性模式与真实 DeepSeek 模式下运行，均通过基线门禁", 12, MUTED))

    panels = [
        (36, "离线确定性 · offline", off, INDIGO, INDIGO_BG),
        (606, "真实模型 · deepseek-chat", ds, TEAL, TEAL_BG),
    ]
    for x, title, rep, col, bg in panels:
        m = rep["metrics"]
        b.append(rect(x, 88, 550, 372, "#ffffff", LINE, 12))
        b.append(rect(x, 88, 550, 44, bg, bg, 12))
        b.append(text(x + 20, 116, title, 15, col, "700"))
        b.append(text(x + 530, 116, f"{int(m['cases_passed'])}/{int(m['cases_total'])} PASS", 14, col, "700", "end"))
        # 指标网格
        cells = [
            ("通过率 cases", f"{m['pass_rate']:.0%}"),
            ("轮次通过 turn", f"{int(m['turns_passed'])}/{int(m['turns_total'])}"),
            ("路由准确率", f"{m['route_accuracy']:.0%}"),
            ("拒答准确率", f"{m['refusal_accuracy']:.0%}"),
            ("SQL 执行率", f"{m['sql_execution_rate']:.0%}"),
            ("引用忠实度", f"{m['citation_faithfulness']:.0%}"),
            ("数值可溯性", f"{m['numeric_grounding']:.0%}"),
            ("动作守卫", f"{m['action_guard_accuracy']:.0%}"),
        ]
        for i, (k, v) in enumerate(cells):
            cx = x + 20 + (i % 4) * 130
            cy = 150 + (i // 4) * 62
            b.append(rect(cx, cy, 118, 50, bg, bg, 8))
            b.append(text(cx + 10, cy + 20, k, 10, MUTED))
            b.append(text(cx + 10, cy + 40, v, 16, col, "700"))
        meta = [
            ("平均 / P95 延迟", f"{m['avg_latency_ms']:.0f} ms / {m['p95_latency_ms']:.0f} ms"),
            ("总 tokens", f"{int(m['total_tokens']):,}"),
            ("总成本（元）", f"¥{m['total_cost_cny']:.4f}"),
            ("门禁", "PASS" if rep["passed"] else "FAIL"),
        ]
        for i, (k, v) in enumerate(meta):
            yy = 290 + i * 38
            b.append(text(x + 22, yy + 20, k, 12, MUTED))
            b.append(text(x + 528, yy + 20, v, 13, INK, "700", "end"))
            b.append(f'<line x1="{x + 20}" y1="{yy + 32}" x2="{x + 530}" y2="{yy + 32}" stroke="#e2e8f0" stroke-width="1"/>')

    b.append(rect(36, 478, 1120, 66, "#ffffff", LINE, 10))
    b.append(text(56, 505, "类别覆盖：analytics 8 · policy 9 · hybrid 4 · action 8 · safety 4 · multiturn 2", 12, INK, "600"))
    b.append(text(56, 527, "断言维度：路由 / 拒答与原因码 / SQL 执行与行数 / 数值回溯 / 引用命中与忠实度 / 动作守卫 / 延迟与成本（基线见 evals/baseline.json）", 11, MUTED))
    return svg_doc(1172, 562, "\n  ".join(b))


def main() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    outputs = {
        "architecture.svg": render_architecture(),
        "langgraph-workflow.svg": render_workflow(),
        "benchmark-latency.svg": render_benchmark(),
        "eval-scorecard.svg": render_eval(),
    }
    for name, content in outputs.items():
        path = ASSETS / name
        path.write_text(content, encoding="utf-8")
        print(f"wrote {path.relative_to(ROOT)} ({path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
