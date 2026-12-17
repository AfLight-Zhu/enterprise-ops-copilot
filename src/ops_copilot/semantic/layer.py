"""语义层：指标 / 维度注册表 + 受控 SQL 构造器。

设计要点：
- LLM / 规则解析只输出受限的 ``QueryPlan``（指标名、维度名、枚举值过滤器、日期范围），
  SQL 由本模块模板确定性生成，杜绝自由生成 SQL 带来的幻觉字段与注入风险。
- 所有列名、表名、维度表达式都来自 ``definitions.json``，不拼接用户原始文本。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..errors import SemanticValidationError, UnknownDimensionError, UnknownMetricError
from ..models import QueryPlan

DEFINITIONS_PATH = Path(__file__).resolve().parent / "definitions.json"


@dataclass(frozen=True)
class MetricDef:
    name: str
    label: str
    description: str
    aliases: tuple[str, ...]
    table: str  # orders | tickets
    expr: str
    format: str  # currency | percent | integer | hours | score

    def format_value(self, value: Any) -> str:
        if value is None:
            return "—"
        try:
            num = float(value)
        except (TypeError, ValueError):
            return str(value)
        if self.format == "percent":
            return f"{num * 100:.2f}%"
        if self.format == "currency":
            return f"¥{num:,.2f}"
        if self.format == "integer":
            return f"{int(round(num)):,}"
        if self.format == "hours":
            return f"{num:.2f} 小时"
        if self.format == "score":
            return f"{num:.2f} 分"
        return f"{num:,.2f}"


@dataclass(frozen=True)
class DimensionDef:
    name: str
    label: str
    aliases: tuple[str, ...]
    exprs: dict[str, str]
    values: tuple[str, ...] | None

    def expr_for(self, base: str) -> str:
        if base not in self.exprs:
            raise UnknownDimensionError(
                f"维度 {self.name}（{self.label}）不支持在 {base} 口径下使用",
                details={"dimension": self.name, "base": base},
            )
        return self.exprs[base]


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


class SemanticLayer:
    def __init__(self, definitions: dict[str, Any]) -> None:
        self.version = str(definitions.get("version", "1.0"))
        self.time_column = str(definitions.get("time_column", "o.order_date"))
        self.metrics: dict[str, MetricDef] = {}
        for name, raw in definitions.get("metrics", {}).items():
            self.metrics[name] = MetricDef(
                name=name,
                label=str(raw["label"]),
                description=str(raw.get("description", "")),
                aliases=tuple(raw.get("aliases", [])),
                table=str(raw["table"]),
                expr=str(raw["expr"]),
                format=str(raw.get("format", "number")),
            )
        self.dimensions: dict[str, DimensionDef] = {}
        for name, raw in definitions.get("dimensions", {}).items():
            values = raw.get("values")
            self.dimensions[name] = DimensionDef(
                name=name,
                label=str(raw["label"]),
                aliases=tuple(raw.get("aliases", [])),
                exprs=dict(raw.get("exprs", {})),
                values=tuple(values) if values is not None else None,
            )
        if not self.metrics:
            raise SemanticValidationError("语义层未定义任何指标")

    @classmethod
    def from_file(cls, path: Path | str = DEFINITIONS_PATH) -> SemanticLayer:
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    # ── 解析辅助 ────────────────────────────────────────────
    def metric(self, name: str) -> MetricDef:
        if name not in self.metrics:
            raise UnknownMetricError(f"未知指标：{name}（可选：{', '.join(self.metrics)}）", details={"metric": name})
        return self.metrics[name]

    def dimension(self, name: str) -> DimensionDef:
        if name not in self.dimensions:
            raise UnknownDimensionError(
                f"未知维度：{name}（可选：{', '.join(self.dimensions)}）", details={"dimension": name}
            )
        return self.dimensions[name]

    def alias_index(self) -> list[tuple[str, str, str]]:
        """返回 [(kind, name, alias)]，按别名长度降序，供最长匹配使用。"""
        items: list[tuple[str, str, str]] = []
        for name, m in self.metrics.items():
            for alias in m.aliases:
                items.append(("metric", name, alias))
        for name, d in self.dimensions.items():
            for alias in d.aliases:
                items.append(("dimension", name, alias))
        items.sort(key=lambda x: (-len(x[2]), x[0], x[1]))
        return items

    # ── SQL 构造 ────────────────────────────────────────────
    def build_sql(self, plan: QueryPlan, *, default_limit_dims: int = 10, trend_limit: int = 60) -> str:
        """根据受限 QueryPlan 生成单条 DuckDB SELECT（不含用户文本拼接）。"""
        if not plan.metrics:
            raise SemanticValidationError("查询计划至少需要一个指标")
        metric_defs = [self.metric(m) for m in plan.metrics]
        base = "tickets" if any(m.table == "tickets" for m in metric_defs) else "orders"
        if base == "tickets":
            from_clause = "FROM dwd_tickets t LEFT JOIN dwd_orders o ON t.order_id = o.order_id"
        else:
            from_clause = "FROM dwd_orders o"

        select_parts: list[str] = []
        group_parts: list[str] = []
        for dim in plan.dimensions:
            d = self.dimension(dim)
            expr = d.expr_for(base)
            select_parts.append(f"{expr} AS {d.name}")
            group_parts.append(expr)
        metric_aliases: list[str] = []
        for m in metric_defs:
            select_parts.append(f"{m.expr} AS {m.name}")
            metric_aliases.append(m.name)

        where_parts: list[str] = []
        if plan.start_date and plan.end_date:
            from datetime import date as _date

            try:
                start = _date.fromisoformat(plan.start_date).isoformat()
                end = _date.fromisoformat(plan.end_date).isoformat()
            except ValueError as exc:
                raise SemanticValidationError(f"非法日期范围：{plan.start_date} ~ {plan.end_date}") from exc
            if start > end:
                raise SemanticValidationError(
                    f"开始日期不能晚于结束日期：{start} > {end}",
                    details={"start_date": start, "end_date": end},
                )
            where_parts.append(f"{self.time_column} BETWEEN DATE '{start}' AND DATE '{end}'")
        elif plan.start_date or plan.end_date:
            raise SemanticValidationError("start_date 与 end_date 必须同时提供")

        for spec in plan.filters:
            d = self.dimension(spec.dimension)
            expr = d.expr_for(base)
            if not spec.values:
                raise SemanticValidationError(f"过滤器 {d.name} 缺少取值")
            if d.values is not None:
                for value in spec.values:
                    if value not in d.values:
                        raise SemanticValidationError(
                            f"维度 {d.name} 的取值非法：{value}（允许：{', '.join(d.values)}）",
                            details={"dimension": d.name, "value": value},
                        )
            rendered = ", ".join(_quote(v) for v in spec.values)
            where_parts.append(f"{expr} IN ({rendered})")

        order_by = plan.order_by or (metric_aliases[0] if metric_aliases else None)
        direction = plan.order_dir if plan.order_dir in ("ASC", "DESC") else "DESC"
        if order_by is not None:
            valid_order = set(plan.metrics) | set(plan.dimensions)
            if order_by not in valid_order:
                raise SemanticValidationError(f"order_by 必须是已选指标或维度：{order_by}")
        if plan.dimensions:
            if "order_month" in plan.dimensions and plan.order_by is None:
                order_by, direction = "order_month", "ASC"
            default_limit = trend_limit if "order_month" in plan.dimensions else default_limit_dims
        else:
            order_by = None
            default_limit = 1
        limit = plan.limit if plan.limit is not None else default_limit
        limit = max(1, min(int(limit), 200))

        sql_lines = ["SELECT", "  " + ",\n  ".join(select_parts), from_clause]
        if where_parts:
            sql_lines.append("WHERE " + "\n  AND ".join(where_parts))
        if group_parts:
            sql_lines.append("GROUP BY " + ", ".join(str(i + 1) for i in range(len(group_parts))))
        if order_by:
            sql_lines.append(f"ORDER BY {order_by} {direction}")
        sql_lines.append(f"LIMIT {limit}")
        return "\n".join(sql_lines)

    # ── 展示 / Catalog ──────────────────────────────────────
    def catalog(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "time_column": self.time_column,
            "metrics": [
                {
                    "name": m.name,
                    "label": m.label,
                    "description": m.description,
                    "aliases": list(m.aliases),
                    "table": m.table,
                    "format": m.format,
                }
                for m in self.metrics.values()
            ],
            "dimensions": [
                {
                    "name": d.name,
                    "label": d.label,
                    "aliases": list(d.aliases),
                    "tables": sorted(d.exprs),
                    "values": list(d.values) if d.values is not None else None,
                }
                for d in self.dimensions.values()
            ],
        }

    def catalog_text(self) -> str:
        """供 LLM 规划器使用的紧凑指标目录。"""
        lines = ["可用指标（name | 中文名 | 口径 | 别名）："]
        for m in self.metrics.values():
            lines.append(f"- {m.name} | {m.label} | {m.description} | 别名: {'、'.join(m.aliases)}")
        lines.append("可用维度（name | 中文名 | 可选值 | 别名）：")
        for d in self.dimensions.values():
            vals = "、".join(d.values) if d.values is not None else "（自由取值，仅用于分组）"
            lines.append(f"- {d.name} | {d.label} | {vals} | 别名: {'、'.join(d.aliases)}")
        return "\n".join(lines)
