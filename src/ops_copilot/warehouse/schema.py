"""数仓业务域常量与表结构元数据（合成数据与 SQL 守卫共用）。"""

from __future__ import annotations

REGIONS: tuple[str, ...] = ("华东", "华南", "华北", "华中", "西南", "西北")
PROVINCES_BY_REGION: dict[str, tuple[str, ...]] = {
    "华东": ("上海", "江苏", "浙江", "安徽"),
    "华南": ("广东", "福建", "广西"),
    "华北": ("北京", "天津", "河北", "山东"),
    "华中": ("湖北", "湖南", "河南"),
    "西南": ("四川", "重庆", "云南"),
    "西北": ("陕西", "甘肃", "新疆"),
}
ALL_PROVINCES: tuple[str, ...] = tuple(p for ps in PROVINCES_BY_REGION.values() for p in ps)
CATEGORIES: tuple[str, ...] = ("生鲜", "服饰", "美妆", "数码", "家居", "食品", "母婴", "运动")
CHANNELS: tuple[str, ...] = ("APP", "小程序", "PC", "门店")
TICKET_TYPES: tuple[str, ...] = ("退货", "换货", "赔付", "投诉", "物流")
ORDER_STATUSES: tuple[str, ...] = ("completed", "refunded", "cancelled")

# 表名 → (列名 → 逻辑类型)
ORDERS_COLUMNS: dict[str, str] = {
    "order_id": "BIGINT",
    "user_id": "BIGINT",
    "order_date": "DATE",
    "order_month": "VARCHAR",
    "region": "VARCHAR",
    "province": "VARCHAR",
    "category": "VARCHAR",
    "sku_id": "INTEGER",
    "supplier_id": "INTEGER",
    "channel": "VARCHAR",
    "quantity": "INTEGER",
    "paid_amount": "DOUBLE",
    "refund_amount": "DOUBLE",
    "status": "VARCHAR",
    "promised_days": "INTEGER",
    "ship_days": "INTEGER",
    "is_late": "BOOLEAN",
}
TICKETS_COLUMNS: dict[str, str] = {
    "ticket_id": "BIGINT",
    "order_id": "BIGINT",
    "ticket_type": "VARCHAR",
    "reason": "VARCHAR",
    "created_date": "DATE",
    "handle_hours": "DOUBLE",
    "satisfaction": "INTEGER",
    "status": "VARCHAR",
}
DIM_SKU_COLUMNS: dict[str, str] = {
    "sku_id": "INTEGER",
    "sku_name": "VARCHAR",
    "category": "VARCHAR",
    "unit_cost": "DOUBLE",
    "supplier_id": "INTEGER",
}
DIM_SUPPLIER_COLUMNS: dict[str, str] = {
    "supplier_id": "INTEGER",
    "supplier_name": "VARCHAR",
    "tier": "VARCHAR",
    "base_region": "VARCHAR",
}

TABLE_SCHEMAS: dict[str, dict[str, str]] = {
    "dwd_orders": ORDERS_COLUMNS,
    "dwd_tickets": TICKETS_COLUMNS,
    "dim_sku": DIM_SKU_COLUMNS,
    "dim_supplier": DIM_SUPPLIER_COLUMNS,
}
ALLOWED_TABLES: tuple[str, ...] = tuple(TABLE_SCHEMAS)

# 逻辑表 → parquet 文件名
PARQUET_FILES: dict[str, str] = {
    "dwd_orders": "orders.parquet",
    "dwd_tickets": "tickets.parquet",
    "dim_sku": "dim_sku.parquet",
    "dim_supplier": "dim_supplier.parquet",
}

ORDER_ID_BASE = 100_000_000
TICKET_ID_BASE = 500_000_000
