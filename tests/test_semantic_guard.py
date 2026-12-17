"""语义层、自然语言解析器与 SQL 防守测试。"""

from __future__ import annotations

from datetime import date

import pytest

from ops_copilot.errors import (
    SemanticValidationError,
    SqlGuardError,
    UnknownDimensionError,
    UnknownMetricError,
)
from ops_copilot.models import FilterSpec, QueryPlan
from ops_copilot.semantic.layer import SemanticLayer
from ops_copilot.semantic.parser import SemanticParser, extract_time_range
from ops_copilot.sql.guard import SqlGuard

TODAY = date(2026, 12, 17)


@pytest.fixture(scope="module")
def layer() -> SemanticLayer:
    return SemanticLayer.from_file()


@pytest.fixture(scope="module")
def parser(layer: SemanticLayer) -> SemanticParser:
    return SemanticParser(layer)


# ── 语义层 ──────────────────────────────────────────────────
def test_semantic_catalog(layer: SemanticLayer):
    cat = layer.catalog()
    assert len(cat["metrics"]) == 9 and len(cat["dimensions"]) >= 7
    assert "2026年Q3" and layer.metric("refund_rate").format_value(0.1208) == "12.08%"
    assert layer.metric("paid_amount").format_value(1234.5).startswith("¥")
    assert layer.metric("avg_handle_hours").format_value(12.345).endswith("小时")
    assert layer.metric("avg_satisfaction").format_value(4.5).endswith("分")


def test_build_sql_orders_and_tickets(layer: SemanticLayer):
    plan = QueryPlan(
        metrics=["refund_rate", "order_count"],
        dimensions=["category"],
        filters=[FilterSpec(dimension="region", values=["华东"]), FilterSpec(dimension="channel", values=["APP"])],
        start_date="2026-07-01",
        end_date="2026-09-30",
        order_by="refund_rate",
        order_dir="DESC",
        limit=5,
    )
    sql = layer.build_sql(plan)
    assert "FROM dwd_orders o" in sql
    assert "SUM(o.refund_amount) / NULLIF(SUM(o.paid_amount), 0) AS refund_rate" in sql
    assert "COUNT(DISTINCT CASE WHEN o.status <> 'cancelled' THEN o.order_id END) AS order_count" in sql
    assert "o.region IN ('华东')" in sql and "o.channel IN ('APP')" in sql
    assert "o.order_date BETWEEN DATE '2026-07-01' AND DATE '2026-09-30'" in sql
    assert "GROUP BY 1" in sql and "ORDER BY refund_rate DESC" in sql and "LIMIT 5" in sql

    ticket_sql = layer.build_sql(QueryPlan(metrics=["avg_handle_hours"], dimensions=["ticket_type"]))
    assert "FROM dwd_tickets t" in ticket_sql and "LEFT JOIN dwd_orders o ON t.order_id = o.order_id" in ticket_sql


def test_build_sql_validation_errors(layer: SemanticLayer):
    with pytest.raises(UnknownMetricError):
        layer.build_sql(QueryPlan(metrics=["gmv"]))
    with pytest.raises(UnknownDimensionError):
        layer.build_sql(QueryPlan(metrics=["paid_amount"], dimensions=["warehouse"]))
    with pytest.raises(SemanticValidationError):
        layer.build_sql(
            QueryPlan(metrics=["paid_amount"], filters=[FilterSpec(dimension="region", values=["火星"])])
        )
    with pytest.raises(SemanticValidationError):
        layer.build_sql(QueryPlan(metrics=["paid_amount"], start_date="2026-09-30", end_date="2026-07-01"))


# ── 解析器 ──────────────────────────────────────────────────
def test_parse_analytics_core(parser: SemanticParser):
    plan = parser.parse("2026年Q3 华东区各品类的退款率排名", today=TODAY)
    assert plan is not None
    assert plan.metrics == ["refund_rate"] and plan.dimensions == ["category"]
    assert [(f.dimension, f.values) for f in plan.filters] == [("region", ["华东"])]
    assert (plan.start_date, plan.end_date, plan.time_label) == ("2026-07-01", "2026-09-30", "2026年Q3")


def test_parse_topn_chinese_and_english(parser: SemanticParser):
    p1 = parser.parse("2026年Q3 各品类退款率最高的前三个品类", today=TODAY)
    assert p1 is not None and p1.order_by == "refund_rate" and p1.order_dir == "DESC" and p1.limit == 3
    p2 = parser.parse("2026年Q3 退款率Top 3的品类", today=TODAY)
    assert p2 is not None and p2.limit == 3 and p2.order_dir == "DESC"
    p3 = parser.parse("2026年Q3 销售额最低的区域", today=TODAY)
    assert p3 is not None and p3.order_by == "paid_amount" and p3.order_dir == "ASC" and p3.limit == 1


def test_parse_time_expressions(parser: SemanticParser):
    r = extract_time_range("近30天 各品类的客单价", TODAY)
    assert r is not None and r.end == "2026-12-17" and r.start == "2026-11-18"
    r2 = extract_time_range("2026年7月各工单类型的平均处理时长", TODAY)
    assert r2 is not None and (r2.start, r2.end, r2.label) == ("2026-07-01", "2026-07-31", "2026年7月")
    r3 = extract_time_range("上个月 各渠道订单量", TODAY)
    assert r3 is not None and r3.label == "2026年11月"
    r4 = extract_time_range("去年 各区域销售额", TODAY)
    assert r4 is not None and r4.start == "2025-01-01" and r4.end == "2025-12-31"


def test_parse_dimension_and_ticket_metrics(parser: SemanticParser):
    p = parser.parse("2026年7月各工单类型的平均处理时长", today=TODAY)
    assert p is not None and p.metrics == ["avg_handle_hours"] and p.dimensions == ["ticket_type"]
    p2 = parser.parse("2026年Q3 华东区生鲜品类的退款金额和订单量", today=TODAY)
    assert p2 is not None and p2.metrics == ["refund_amount", "order_count"]
    assert {f.dimension for f in p2.filters} == {"region", "category"}


def test_parse_unknown_returns_none(parser: SemanticParser):
    assert parser.parse("今天天气怎么样", today=TODAY) is None
    assert parser.parse("生鲜超过 48 小时还能退货吗？", today=TODAY) is None


def test_parse_followup_inherits_context(parser: SemanticParser):
    prev = parser.parse("2026年Q3 华东区各品类的销售额", today=TODAY)
    assert prev is not None
    nxt = parser.parse("那退款率呢？", today=TODAY, previous_plan=prev)
    assert nxt is not None
    assert nxt.metrics == ["refund_rate"] and nxt.dimensions == ["category"]
    assert (nxt.start_date, nxt.end_date) == ("2026-07-01", "2026-09-30")
    assert [(f.dimension, f.values) for f in nxt.filters] == [("region", ["华东"])]

    only_cat = parser.parse("只看服饰品类呢", today=TODAY, previous_plan=nxt)
    assert only_cat is not None and only_cat.metrics == ["refund_rate"]
    assert {f.dimension: f.values for f in only_cat.filters}["category"] == ["服饰"]
    assert parser.parse("帮我写一首诗吧", today=TODAY, previous_plan=nxt) is None


# ── SQL 守卫 ────────────────────────────────────────────────
@pytest.fixture()
def guard() -> SqlGuard:
    return SqlGuard(max_rows=100)


def test_guard_rewrites_rls_and_limit(guard: SqlGuard):
    res = guard.validate_and_rewrite(
        "SELECT o.region, SUM(o.paid_amount) AS paid FROM dwd_orders o GROUP BY o.region LIMIT 99999",
        regions=["华东"],
    )
    assert res.applied_rls is True and res.applied_limit is True
    assert "o.region IN ('华东')" in res.sql and "LIMIT 100" in res.sql.upper()
    assert res.tables == ["dwd_orders"] and res.original_sql.startswith("SELECT")
    assert "region" in res.columns and "paid_amount" in res.columns
    assert guard.validate_and_rewrite("SELECT COUNT(*) FROM dwd_tickets").sql.endswith("LIMIT 100")


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("DROP TABLE dwd_orders", "statement_not_allowed"),
        ("DELETE FROM dwd_orders", "statement_not_allowed"),
        ("SELECT o.order_id FROM dwd_orders o; DELETE FROM dwd_orders", "multiple_statements"),
        ("SELECT o.order_id FROM dwd_orders -- 注释", "comment_not_allowed"),
        ("SELECT * FROM dwd_orders", "star_not_allowed"),
        ("WITH x AS (SELECT order_id FROM dwd_orders) SELECT order_id FROM x", "cte_not_allowed"),
        ("SELECT order_id FROM (SELECT order_id FROM dwd_orders) t", "subquery_not_allowed"),
        ("SELECT order_id FROM dwd_orders UNION SELECT order_id FROM dwd_orders", "statement_not_allowed"),
        ("SELECT * FROM read_parquet('x.parquet')", "star_not_allowed"),
        (
            "SELECT o.order_id FROM dwd_orders o WHERE o.order_id > LENGTH(CAST(glob('*.parquet') AS VARCHAR))",
            "forbidden_function",
        ),
        ("SELECT o.order_id FROM secret_table o", "table_not_allowed"),
        ("SELECT o.password FROM dwd_orders o", "column_not_allowed"),
        (
            "SELECT o.order_id FROM dwd_orders o JOIN dwd_tickets o ON o.order_id = o.order_id",
            "alias_conflict",
        ),
        ("", "empty_sql"),
    ],
)
def test_guard_blocks_unsafe_sql(guard: SqlGuard, sql: str, reason: str):
    with pytest.raises(SqlGuardError) as ei:
        guard.validate_and_rewrite(sql, regions=["华东"])
    assert ei.value.code == f"sql_guard.{reason}"


def test_guard_blocks_empty_region_scope(guard: SqlGuard):
    with pytest.raises(SqlGuardError) as ei:
        guard.validate_and_rewrite("SELECT o.order_id FROM dwd_orders o", regions=[])
    assert ei.value.code == "sql_guard.empty_region_scope"
    with pytest.raises(SqlGuardError):
        guard.validate_and_rewrite("SELECT o.order_id FROM dwd_orders o", regions=["'; DROP TABLE x;--"])


def test_guard_merges_rls_with_existing_where(guard: SqlGuard):
    res = guard.validate_and_rewrite(
        "SELECT o.category, COUNT(*) AS c FROM dwd_orders AS o WHERE o.order_date >= DATE '2026-01-01' "
        "AND o.region IN ('华东') GROUP BY o.category",
        regions=["华东", "华南"],
    )
    assert "o.region IN ('华东') AND o.region IN ('华东', '华南')" in res.sql
    # 无区域信息的表不注入 RLS
    plain = guard.validate_and_rewrite("SELECT t.ticket_id FROM dwd_tickets t LIMIT 5", regions=["华东"])
    assert plain.applied_rls is False
