"""数仓层：合成数据生成、DuckDB 查询引擎与表结构常量。"""

from __future__ import annotations

from .engine import WarehouseEngine, ensure_warehouse
from .generator import PROFILES, generate_profile, generate_warehouse, load_manifest

__all__ = [
    "PROFILES",
    "WarehouseEngine",
    "ensure_warehouse",
    "generate_profile",
    "generate_warehouse",
    "load_manifest",
]
