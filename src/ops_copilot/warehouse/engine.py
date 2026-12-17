"""DuckDB 查询引擎：Parquet 视图、超时中断、结果 JSON 化、健康检查。"""

from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from ..errors import QueryExecutionError, QueryTimeoutError, WarehouseError, WarehouseNotReadyError
from ..models import SqlResult
from .generator import MANIFEST_NAME, load_manifest
from .schema import ALLOWED_TABLES, PARQUET_FILES, TABLE_SCHEMAS


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, date | datetime | dt_time):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, bytes | bytearray | memoryview):
        return bytes(value).hex()
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):  # NaN / inf
        return None
    return value


class WarehouseEngine:
    """只读查询引擎：把逻辑表注册为 Parquet 视图，串行执行 SQL 并支持超时中断。"""

    def __init__(
        self,
        warehouse_dir: Path | str,
        *,
        threads: int = 4,
        memory_limit: str = "2GB",
        sql_timeout_seconds: float = 15.0,
        max_rows: int = 200,
    ) -> None:
        self.warehouse_dir = Path(warehouse_dir)
        self.sql_timeout_seconds = sql_timeout_seconds
        self.max_rows = max_rows
        manifest_path = self.warehouse_dir / MANIFEST_NAME
        if not manifest_path.exists():
            raise WarehouseNotReadyError(f"数仓未初始化：{manifest_path} 不存在")
        for filename in PARQUET_FILES.values():
            if not (self.warehouse_dir / filename).exists():
                raise WarehouseNotReadyError(f"数仓文件缺失：{filename}")
        self.manifest: dict[str, Any] = load_manifest(self.warehouse_dir)
        self._lock = threading.RLock()
        self._closed = False
        try:
            self._conn = duckdb.connect(config={"threads": threads, "memory_limit": memory_limit})
            for table, filename in PARQUET_FILES.items():
                path = (self.warehouse_dir / filename).resolve().as_posix().replace("'", "''")
                self._conn.execute(f"CREATE OR REPLACE VIEW {table} AS SELECT * FROM read_parquet('{path}')")
        except Exception as exc:  # noqa: BLE001
            raise WarehouseError(f"数仓连接初始化失败：{exc}") from exc

    # ── 元信息 ──────────────────────────────────────────────
    @property
    def rows_total(self) -> int:
        return int(self.manifest.get("rows", 0))

    @property
    def tickets_total(self) -> int:
        return int(self.manifest.get("tickets", 0))

    @property
    def date_range(self) -> tuple[str, str]:
        return str(self.manifest.get("start_date")), str(self.manifest.get("end_date"))

    def table_columns(self, table: str) -> dict[str, str]:
        if table not in TABLE_SCHEMAS:
            raise WarehouseError(f"未知数据表：{table}（允许：{', '.join(ALLOWED_TABLES)}）")
        return TABLE_SCHEMAS[table]

    # ── 查询 ────────────────────────────────────────────────
    def execute(self, sql: str, *, timeout: float | None = None, max_rows: int | None = None) -> SqlResult:
        """执行只读 SELECT，返回 JSON 友好的 SqlResult；超时通过 DuckDB interrupt 中断。"""
        if self._closed:
            raise WarehouseError("数仓连接已关闭")
        effective_timeout = float(timeout if timeout is not None else self.sql_timeout_seconds)
        effective_max = int(max_rows if max_rows is not None else self.max_rows)
        started = time.perf_counter()
        timer = threading.Timer(effective_timeout, self._safe_interrupt)
        timer.daemon = True
        timed_out = threading.Event()

        def _interrupt() -> None:
            timed_out.set()
            self._safe_interrupt()

        timer.function = _interrupt
        with self._lock:
            timer.start()
            try:
                relation = self._conn.execute(sql)
                columns = [desc[0] for desc in relation.description] if relation.description else []
                raw_rows = relation.fetchmany(effective_max + 1)
            except duckdb.InterruptException as exc:
                raise QueryTimeoutError(
                    f"查询超时（>{effective_timeout}s），已中断", details={"sql": sql[:500]}
                ) from exc
            except duckdb.Error as exc:
                if timed_out.is_set():
                    raise QueryTimeoutError(f"查询超时（>{effective_timeout}s），已中断") from exc
                raise QueryExecutionError(f"SQL 执行失败：{exc}", details={"sql": sql[:500]}) from exc
            finally:
                timer.cancel()
        truncated = len(raw_rows) > effective_max
        raw_rows = raw_rows[:effective_max]
        rows = [{col: _jsonable(val) for col, val in zip(columns, row, strict=False)} for row in raw_rows]
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        return SqlResult(
            sql=sql,
            columns=columns,
            rows=rows,
            row_count=len(rows),
            truncated=truncated,
            elapsed_ms=elapsed_ms,
        )

    def preview(self, table: str, limit: int = 5) -> list[dict[str, Any]]:
        if table not in ALLOWED_TABLES:
            raise WarehouseError(f"未知数据表：{table}")
        limit = max(1, min(int(limit), 50))
        return self.execute(f"SELECT * FROM {table} LIMIT {limit}", max_rows=limit).rows

    def _safe_interrupt(self) -> None:
        try:
            self._conn.interrupt()
        except Exception:  # noqa: BLE001 - 连接已关闭时忽略
            pass

    # ── 健康检查 ────────────────────────────────────────────
    def health(self, *, full: bool = True) -> dict[str, Any]:
        """数据质量与一致性检查：行数、校验和、日期范围、空值率、文件大小。"""
        checks: list[dict[str, Any]] = []
        started = time.perf_counter()

        def check(name: str, ok: bool, detail: str) -> None:
            checks.append({"name": name, "ok": bool(ok), "detail": detail})

        if full:
            orders_rows = int(self.execute("SELECT COUNT(*) AS c FROM dwd_orders", max_rows=1).rows[0]["c"])
            tickets_rows = int(self.execute("SELECT COUNT(*) AS c FROM dwd_tickets", max_rows=1).rows[0]["c"])
            sums = self.execute(
                "SELECT ROUND(SUM(paid_amount), 2) AS paid, ROUND(SUM(refund_amount), 2) AS refund FROM dwd_orders",
                max_rows=1,
            ).rows[0]
            date_row = self.execute(
                "SELECT MIN(order_date) AS mn, MAX(order_date) AS mx FROM dwd_orders", max_rows=1
            ).rows[0]
            nulls = self.execute(
                """
                SELECT
                  COUNT(*) FILTER (WHERE region IS NULL OR category IS NULL OR order_date IS NULL) AS key_nulls,
                  COUNT(*) FILTER (WHERE paid_amount < 0 OR refund_amount < 0) AS negative_amounts,
                  COUNT(*) FILTER (WHERE refund_amount > paid_amount + 0.001) AS refund_over_paid
                FROM dwd_orders
                """,
                max_rows=1,
            ).rows[0]
            check(
                "orders_row_count",
                orders_rows == self.rows_total,
                f"实际 {orders_rows:,} 行 / manifest {self.rows_total:,} 行",
            )
            check(
                "tickets_row_count",
                tickets_rows == self.tickets_total,
                f"实际 {tickets_rows:,} 行 / manifest {self.tickets_total:,} 行",
            )
            check(
                "paid_amount_checksum",
                abs(float(sums["paid"]) - float(self.manifest.get("paid_amount_sum", 0))) < 0.01,
                f"SUM(paid_amount)={sums['paid']} / manifest={self.manifest.get('paid_amount_sum')}",
            )
            start_manifest = str(self.manifest.get("start_date"))
            end_manifest = str(self.manifest.get("end_date"))
            date_ok = str(date_row["mn"]) >= start_manifest and str(date_row["mx"]) <= end_manifest
            check(
                "date_range",
                date_ok,
                f"{date_row['mn']} ~ {date_row['mx']} / manifest {start_manifest} ~ {end_manifest}",
            )
            nulls_ok = (
                int(nulls["key_nulls"]) == 0
                and int(nulls["negative_amounts"]) == 0
                and int(nulls["refund_over_paid"]) == 0
            )
            check(
                "data_quality_nulls",
                nulls_ok,
                f"key_nulls={nulls['key_nulls']}, negative_amounts={nulls['negative_amounts']}, "
                f"refund_over_paid={nulls['refund_over_paid']}",
            )
        total_bytes = int(self.manifest.get("total_bytes", 0))
        files_present = all((self.warehouse_dir / f).exists() for f in PARQUET_FILES.values())
        check("files_present", files_present, f"{len(PARQUET_FILES)} 个 Parquet 文件")
        return {
            "ok": all(c["ok"] for c in checks),
            "rows": self.rows_total,
            "tickets": self.tickets_total,
            "date_range": self.date_range,
            "files": len(PARQUET_FILES),
            "total_bytes": total_bytes,
            "total_mb": round(total_bytes / 1024 / 1024, 2),
            "profile": self.manifest.get("profile"),
            "checks": checks,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass


def ensure_warehouse(
    warehouse_dir: Path | str,
    *,
    auto_init: bool = True,
    demo_rows: int = 50_000,
    demo_tickets: int = 2_000,
    threads: int = 4,
) -> dict[str, Any]:
    """确保数仓可用：未初始化且允许自动初始化时生成 demo 档（5 万订单，约 0.3 秒）。"""
    out = Path(warehouse_dir)
    manifest_path = out / MANIFEST_NAME
    if manifest_path.exists() and all((out / f).exists() for f in PARQUET_FILES.values()):
        return load_manifest(out)
    if not auto_init:
        raise WarehouseNotReadyError(
            f"数仓未初始化：{manifest_path}；请先运行 python scripts/generate_warehouse.py --profile demo"
        )
    from .generator import generate_warehouse

    return generate_warehouse(
        out,
        rows=demo_rows,
        tickets=min(demo_tickets, demo_rows),
        profile="demo",
        threads=threads,
    )
