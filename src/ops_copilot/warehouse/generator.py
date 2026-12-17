"""确定性合成数仓生成器（DuckDB → Parquet）。

数据全部由哈希函数从行号确定性生成，不包含任何真实业务或个人信息。
默认规模：1000 万订单明细 + 50 万售后工单（约 200MB Parquet），在普通笔记本上约 10 秒完成。
"""

from __future__ import annotations

import json
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import duckdb

from ..errors import WarehouseGenerationError
from .schema import CATEGORIES, CHANNELS, ORDER_ID_BASE, PARQUET_FILES, REGIONS, TICKET_ID_BASE, TICKET_TYPES

MANIFEST_NAME = "_manifest.json"
SCHEMA_VERSION = 1
DEFAULT_START = date(2025, 7, 1)

PROFILES: dict[str, tuple[int, int]] = {
    "demo": (50_000, 2_000),
    "large": (10_000_000, 500_000),
}


def sql_list(values: tuple[str, ...]) -> str:
    return "[" + ",".join("'" + v.replace("'", "''") + "'" for v in values) + "]"


def _orders_sql(rows: int, seed: int, start: date, days: int) -> list[str]:
    region_list = sql_list(REGIONS)
    category_list = sql_list(CATEGORIES)
    channel_list = sql_list(CHANNELS)
    provinces_case = " ".join(
        f"WHEN '{region}' THEN {sql_list(provs)}" for region, provs in _provinces().items()
    )
    refund_pm_case = " ".join(
        f"WHEN '{cat}' THEN {pm}"
        for cat, pm in zip(CATEGORIES, (130, 95, 55, 32, 40, 60, 25, 45), strict=True)
    )
    return [
        f"""
        CREATE TEMP TABLE _base AS
        SELECT
          i,
          DATE '{start.isoformat()}' + (hash(i * 40503 + {seed}) % {days})::INTEGER AS order_date,
          ({region_list})[(1 + (hash(i * 15485863 + {seed}) % {len(REGIONS)}))::BIGINT] AS region,
          ({category_list})[(1 + (hash(i * 32452843 + {seed}) % {len(CATEGORIES)}))::BIGINT] AS category,
          ({channel_list})[(1 + (hash(i * 1234567 + {seed}) % {len(CHANNELS)}))::BIGINT] AS channel,
          (10000000 + (hash(i * 2654435761 + {seed}) % 3000000))::BIGINT AS user_id,
          (hash(i * 716151937 + {seed}) % 5000)::INTEGER AS sku_id,
          (hash(i * 1103515245 + {seed}) % 300)::INTEGER AS supplier_id,
          (1 + (hash(i * 999331 + {seed}) % 5))::INTEGER AS quantity,
          ROUND(19 + (hash(i * 49979687 + {seed}) % 198100) / 100.0, 2) AS gross_amount,
          (hash(i * 86028121 + {seed}) % 1000)::INTEGER AS r_refund,
          (hash(i * 999983 + {seed}) % 100)::INTEGER AS r_cancel,
          (2 + (hash(i * 1597 + {seed}) % 4))::INTEGER AS promised_days,
          (hash(i * 3571 + {seed}) % 100)::INTEGER AS r_late,
          (hash(i * 5113 + {seed}) % 100)::INTEGER AS r_extra
        FROM range(0, {rows}) t(i)
        """,
        f"""
        CREATE TEMP TABLE _enriched AS
        SELECT *,
          CASE WHEN r_cancel < 3 THEN 1 ELSE 0 END AS is_cancelled,
          CASE
            WHEN r_cancel < 3 THEN 0.0
            WHEN r_refund < (CASE category {refund_pm_case} END)
              THEN LEAST(gross_amount, ROUND(gross_amount * (0.3 + ((r_refund * 37) % 71) / 100.0), 2))
            ELSE 0.0
          END AS refund_amount,
          CASE
            WHEN r_cancel < 3 THEN 0
            WHEN r_late < 6 THEN promised_days + 1 + (r_extra % 3)
            ELSE GREATEST(1, promised_days - (r_extra % 2))
          END AS ship_days
        FROM _base
        """,
        f"""
        CREATE TEMP TABLE _orders AS
        SELECT
          ({ORDER_ID_BASE} + i)::BIGINT AS order_id,
          user_id,
          order_date,
          strftime(order_date, '%Y-%m') AS order_month,
          region,
          CASE region {provinces_case} END AS province,
          category,
          sku_id,
          supplier_id,
          channel,
          quantity,
          CASE WHEN is_cancelled = 1 THEN 0.0 ELSE gross_amount END AS paid_amount,
          CASE WHEN is_cancelled = 1 THEN 0.0 ELSE refund_amount END AS refund_amount,
          CASE
            WHEN is_cancelled = 1 THEN 'cancelled'
            WHEN refund_amount > 0 THEN 'refunded'
            ELSE 'completed'
          END AS status,
          promised_days,
          ship_days,
          (ship_days > promised_days) AS is_late
        FROM _enriched
        """,
    ]


def _provinces() -> dict[str, tuple[str, ...]]:
    from .schema import PROVINCES_BY_REGION

    return PROVINCES_BY_REGION


def _tickets_sql(tickets: int, rows: int, seed: int, start: date, days: int) -> list[str]:
    type_list = sql_list(TICKET_TYPES)
    reason_list = sql_list(("商品质量问题", "物流延迟", "与描述不符", "少件漏发", "退款未到账", "发票问题"))
    sat_list = "[5,5,5,4,4,3,2,1]"
    return [
        f"""
        CREATE TEMP TABLE _tickets AS
        SELECT
          ({TICKET_ID_BASE} + i)::BIGINT AS ticket_id,
          ({ORDER_ID_BASE} + (hash(i * 2654435761 + {seed + 17}) % {rows}))::BIGINT AS order_id,
          ({type_list})[(1 + (hash(i * 15485863 + {seed + 29}) % {len(TICKET_TYPES)}))::BIGINT] AS ticket_type,
          ({reason_list})[(1 + (hash(i * 32452843 + {seed + 41}) % 6))::BIGINT] AS reason,
          DATE '{start.isoformat()}' + (hash(i * 40503 + {seed + 53}) % {days})::INTEGER AS created_date,
          ROUND(1 + (hash(i * 86028121 + {seed + 67}) % 7000) / 100.0, 1) AS handle_hours,
          ({sat_list})[(1 + (hash(i * 49979687 + {seed + 79}) % 8))::BIGINT] AS satisfaction,
          CASE
            WHEN hash(i * 999983 + {seed + 83}) % 100 < 88 THEN 'closed'
            WHEN hash(i * 999983 + {seed + 83}) % 100 < 96 THEN 'open'
            ELSE 'escalated'
          END AS status
        FROM range(0, {tickets}) t(i)
        """,
    ]


def _dims_sql(seed: int) -> list[str]:
    region_list = sql_list(REGIONS)
    tier_list = sql_list(("A", "B", "C"))
    cat_list = sql_list(CATEGORIES)
    return [
        f"""
        CREATE TEMP TABLE _dim_sku AS
        SELECT
          i::INTEGER AS sku_id,
          'SKU-' || lpad(i::VARCHAR, 4, '0') AS sku_name,
          ({cat_list})[(1 + (hash(i * 32452843 + {seed}) % {len(CATEGORIES)}))::BIGINT] AS category,
          ROUND(5 + (hash(i * 49979687 + {seed}) % 50000) / 100.0, 2) AS unit_cost,
          (hash(i * 1103515245 + {seed}) % 300)::INTEGER AS supplier_id
        FROM range(0, 5000) t(i)
        """,
        f"""
        CREATE TEMP TABLE _dim_supplier AS
        SELECT
          i::INTEGER AS supplier_id,
          '供应商-' || lpad(i::VARCHAR, 3, '0') AS supplier_name,
          ({tier_list})[(1 + (hash(i * 15485863 + {seed}) % 3))::BIGINT] AS tier,
          ({region_list})[(1 + (hash(i * 40503 + {seed}) % {len(REGIONS)}))::BIGINT] AS base_region
        FROM range(0, 300) t(i)
        """,
    ]


def generate_warehouse(
    out_dir: Path | str,
    *,
    rows: int = PROFILES["demo"][0],
    tickets: int = PROFILES["demo"][1],
    seed: int = 42,
    start_date: date | None = None,
    end_date: date | None = None,
    force: bool = False,
    threads: int = 4,
    profile: str | None = None,
) -> dict[str, Any]:
    """生成（或复用）合成数仓，返回 manifest。

    - ``rows`` 订单行数；``tickets`` 工单行数，需满足 ``1 <= tickets <= rows``。
    - 相同 manifest（rows/tickets/seed/日期）已存在且未指定 ``force`` 时直接复用。
    """
    out = Path(out_dir)
    if rows < 10:
        raise WarehouseGenerationError("rows 至少为 10")
    if not (1 <= tickets <= rows):
        raise WarehouseGenerationError("tickets 需满足 1 <= tickets <= rows")
    out.mkdir(parents=True, exist_ok=True)
    manifest_path = out / MANIFEST_NAME
    start = start_date or DEFAULT_START
    end = end_date or date.today()
    if end < start:
        raise WarehouseGenerationError(f"end_date({end}) 不能早于 start_date({start})")
    days = (end - start).days + 1

    if manifest_path.exists() and not force:
        existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        same = (
            existing.get("rows") == rows
            and existing.get("tickets") == tickets
            and existing.get("seed") == seed
            and existing.get("start_date") == start.isoformat()
            and existing.get("end_date") == end.isoformat()
        )
        if same and all((out / PARQUET_FILES[t]).exists() for t in PARQUET_FILES):
            return existing

    started = time.perf_counter()
    con = duckdb.connect(config={"threads": threads})
    try:
        con.execute("SET preserve_insertion_order = false")
        for stmt in _orders_sql(rows, seed, start, days):
            con.execute(stmt)
        for stmt in _tickets_sql(tickets, rows, seed, start, days):
            con.execute(stmt)
        for stmt in _dims_sql(seed):
            con.execute(stmt)

        # 校验和（确定性测试 / 健康检查用）
        paid_sum, refund_sum = con.execute(
            "SELECT COALESCE(ROUND(SUM(paid_amount), 2), 0), COALESCE(ROUND(SUM(refund_amount), 2), 0) FROM _orders"
        ).fetchone() or (0.0, 0.0)
        con.execute(f"COPY _orders TO '{_copy_path(out, 'dwd_orders')}' (FORMAT PARQUET, COMPRESSION ZSTD)")
        con.execute(f"COPY _tickets TO '{_copy_path(out, 'dwd_tickets')}' (FORMAT PARQUET, COMPRESSION ZSTD)")
        con.execute(f"COPY _dim_sku TO '{_copy_path(out, 'dim_sku')}' (FORMAT PARQUET, COMPRESSION ZSTD)")
        con.execute(f"COPY _dim_supplier TO '{_copy_path(out, 'dim_supplier')}' (FORMAT PARQUET, COMPRESSION ZSTD)")
        duckdb_version = duckdb.__version__
    except Exception as exc:  # noqa: BLE001 - 统一转换为领域异常
        raise WarehouseGenerationError(f"合成数仓生成失败：{exc}") from exc
    finally:
        con.close()

    elapsed = round(time.perf_counter() - started, 3)
    files = {}
    for table, name in PARQUET_FILES.items():
        path = out / name
        row_count = rows if table == "dwd_orders" else tickets if table == "dwd_tickets" else None
        files[name] = {"bytes": path.stat().st_size, "rows": row_count}
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "profile": profile or "custom",
        "rows": rows,
        "tickets": tickets,
        "seed": seed,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "days": days,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "elapsed_seconds": elapsed,
        "paid_amount_sum": float(paid_sum),
        "refund_amount_sum": float(refund_sum),
        "duckdb_version": duckdb_version,
        "files": files,
        "total_bytes": sum(f["bytes"] for f in files.values()),
        "note": "全部为确定性合成数据（哈希生成），不含任何真实用户/订单信息；指标仅用于演示与评测。",
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def _copy_path(out: Path, table: str) -> str:
    return (out / PARQUET_FILES[table]).resolve().as_posix().replace("'", "''")


def generate_profile(out_dir: Path | str, profile: str = "demo", **kwargs: Any) -> dict[str, Any]:
    """按命名档位生成：demo=5 万订单 / large=1000 万订单。"""
    if profile not in PROFILES:
        raise WarehouseGenerationError(f"未知 profile：{profile}（可选：{', '.join(PROFILES)}）")
    rows, tickets = PROFILES[profile]
    return generate_warehouse(out_dir, rows=rows, tickets=tickets, profile=profile, **kwargs)


def load_manifest(warehouse_dir: Path | str) -> dict[str, Any]:
    path = Path(warehouse_dir) / MANIFEST_NAME
    if not path.exists():
        from ..errors import WarehouseNotReadyError

        raise WarehouseNotReadyError(
            f"数仓未初始化：{path} 不存在，请先执行 python scripts/generate_warehouse.py --profile demo"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def default_date_range(days_back: int = 535) -> tuple[date, date]:
    end = date.today()
    return end - timedelta(days=days_back - 1), end
