"""数仓生成、引擎与数据质量测试。"""

from __future__ import annotations

from datetime import date

import pytest

from ops_copilot.errors import (
    WarehouseGenerationError,
    WarehouseNotReadyError,
)
from ops_copilot.warehouse.engine import WarehouseEngine, ensure_warehouse
from ops_copilot.warehouse.generator import (
    generate_profile,
    generate_warehouse,
    load_manifest,
)
from ops_copilot.warehouse.schema import PARQUET_FILES


def test_generate_warehouse_deterministic_and_manifest(tmp_path):
    out1 = tmp_path / "w1"
    m1 = generate_warehouse(
        out1, rows=400, tickets=40, seed=7, start_date=date(2026, 1, 1), end_date=date(2026, 6, 30), force=True
    )
    assert m1["rows"] == 400 and m1["tickets"] == 40
    assert m1["start_date"] == "2026-01-01" and m1["end_date"] == "2026-06-30"
    for fname in PARQUET_FILES.values():
        assert (out1 / fname).exists()
    assert m1["total_bytes"] > 0

    out2 = tmp_path / "w2"
    m2 = generate_warehouse(
        out2, rows=400, tickets=40, seed=7, start_date=date(2026, 1, 1), end_date=date(2026, 6, 30), force=True
    )
    assert m1["paid_amount_sum"] == m2["paid_amount_sum"]
    assert m1["refund_amount_sum"] == m2["refund_amount_sum"]

    # 相同 manifest 直接复用（不指定 force）
    manifest_file = out1 / "_manifest.json"
    before = manifest_file.read_text(encoding="utf-8")
    m3 = generate_warehouse(out1, rows=400, tickets=40, seed=7, start_date=date(2026, 1, 1), end_date=date(2026, 6, 30))
    assert m3["paid_amount_sum"] == m1["paid_amount_sum"]
    assert manifest_file.read_text(encoding="utf-8") == before


def test_generate_warehouse_rejects_bad_params(tmp_path):
    with pytest.raises(WarehouseGenerationError):
        generate_warehouse(tmp_path / "bad1", rows=100, tickets=200, force=True)
    with pytest.raises(WarehouseGenerationError):
        generate_profile(tmp_path / "bad2", "unknown-profile")


def test_engine_execute_truncation_types_and_health(warehouse_dir):
    engine = WarehouseEngine(warehouse_dir, max_rows=50)
    try:
        res = engine.execute("SELECT order_id, paid_amount, order_date FROM dwd_orders ORDER BY order_id LIMIT 5")
        assert res.row_count == 5 and res.truncated is False
        assert set(res.rows[0]) == {"order_id", "paid_amount", "order_date"}
        assert isinstance(res.rows[0]["order_date"], str)
        assert res.columns == ["order_id", "paid_amount", "order_date"]

        cut = engine.execute("SELECT order_id, paid_amount FROM dwd_orders", max_rows=2)
        assert cut.truncated is True and len(cut.rows) == 2

        typed = engine.execute(
            "SELECT DATE '2026-01-02' AS d, CAST(1.5 AS DECIMAL(6,2)) AS x, NULL AS n, "
            "TIMESTAMP '2026-01-02 03:04:05' AS ts, CAST(7 AS BIGINT) AS big"
        )
        row = typed.rows[0]
        assert row["d"] == "2026-01-02" and isinstance(row["ts"], str)
        assert row["x"] == 1.5 and row["n"] is None and row["big"] == 7

        health = engine.health(full=True)
        assert health["ok"] is True
        assert health["rows"] == 5000 and health["tickets"] == 300
        assert health["files"] == len(PARQUET_FILES)
        assert all(c["ok"] for c in health["checks"])
        assert engine.rows_total == 5000 and engine.tickets_total == 300
        preview_rows = engine.preview("dwd_orders", limit=2)
        assert isinstance(preview_rows, list) and len(preview_rows) == 2
        assert set(engine.table_columns("dwd_orders")) >= {"order_id", "region", "refund_amount"}
    finally:
        engine.close()


def test_engine_requires_ready_warehouse(tmp_path):
    with pytest.raises(WarehouseNotReadyError):
        WarehouseEngine(tmp_path / "missing")
    with pytest.raises(WarehouseNotReadyError):
        ensure_warehouse(tmp_path / "missing2", auto_init=False)
    manifest = ensure_warehouse(tmp_path / "auto", auto_init=True, demo_rows=200, demo_tickets=20)
    assert manifest["rows"] == 200 and manifest["tickets"] == 20
    assert load_manifest(tmp_path / "auto")["rows"] == 200


def test_engine_query_error_is_wrapped(warehouse_dir):
    from ops_copilot.errors import QueryExecutionError

    engine = WarehouseEngine(warehouse_dir)
    try:
        with pytest.raises(QueryExecutionError) as ei:
            engine.execute("SELECT no_such_column FROM dwd_orders")
        assert ei.value.code == "warehouse.query_failed"
    finally:
        engine.close()
