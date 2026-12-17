"""SQL 安全守卫（基于 sqlglot AST，纵深防御）。

即使 SQL 只由语义层模板生成、不拼接用户文本，仍在执行前强制校验：
1. 仅允许单条简单 SELECT（拒绝多语句、DDL/DML、PRAGMA/ATTACH/COPY/SET/CALL、UNION、CTE、子查询）；
2. 表必须在白名单（dwd_orders / dwd_tickets / dim_sku / dim_supplier），且不能是表函数；
3. 列必须是白名单字段（或 SELECT 别名），禁止 SELECT *（COUNT(*) 除外）；
4. 禁止文件读取 / 系统信息 / 环境变量类危险函数（read_parquet、glob、getenv 等）；
5. 行级权限（RLS）：按用户可访问区域自动注入 ``alias.region IN (...)``；
6. 强制 LIMIT 上限，防止全表结果拖垮服务。
"""

from __future__ import annotations

import sqlglot
from sqlglot import exp

from ..errors import SqlGuardError
from ..warehouse.schema import ALLOWED_TABLES, REGIONS, TABLE_SCHEMAS

MAX_SQL_LENGTH = 20_000
_DANGEROUS_TYPE_PREFIXES = ("read", "duckdb_", "sqlite_", "http_", "https_", "pragma_")
_DANGEROUS_NAMES = {
    "glob",
    "generateseries",
    "range",
    "getenv",
    "system",
    "shell",
    "current_setting",
    "set_config",
    "load_extension",
    "sniff_csv",
    "parquet_metadata",
    "parquet_schema",
    "parquet_file_metadata",
    "which_secret",
    "create_secret",
}


class GuardResult:
    __slots__ = ("sql", "original_sql", "applied_rls", "applied_limit", "tables", "columns", "regions")

    def __init__(
        self,
        sql: str,
        original_sql: str,
        *,
        applied_rls: bool = False,
        applied_limit: bool = False,
        tables: list[str] | None = None,
        columns: list[str] | None = None,
        regions: tuple[str, ...] | None = None,
    ) -> None:
        self.sql = sql
        self.original_sql = original_sql
        self.applied_rls = applied_rls
        self.applied_limit = applied_limit
        self.tables = tables or []
        self.columns = columns or []
        self.regions = regions

    def to_dict(self) -> dict[str, object]:
        return {
            "sql": self.sql,
            "applied_rls": self.applied_rls,
            "applied_limit": self.applied_limit,
            "tables": self.tables,
            "columns": self.columns,
            "regions": list(self.regions) if self.regions else None,
        }


class SqlGuard:
    """对单条 SELECT 做 AST 级校验与改写（RLS / LIMIT）。"""

    def __init__(self, *, max_rows: int = 200, allowed_tables: tuple[str, ...] = ALLOWED_TABLES) -> None:
        self.max_rows = int(max_rows)
        self.allowed_tables = set(allowed_tables)

    def validate_and_rewrite(self, sql: str, *, regions: list[str] | None = None) -> GuardResult:
        """校验并在需要时改写 SQL；违规抛出 ``SqlGuardError``（带 reason 错误码）。"""
        if not isinstance(sql, str) or not sql.strip():
            raise SqlGuardError("SQL 不能为空", reason="empty_sql")
        if len(sql) > MAX_SQL_LENGTH:
            raise SqlGuardError("SQL 过长，已拒绝", reason="too_long")
        if "--" in sql or "/*" in sql or "*/" in sql:
            raise SqlGuardError("SQL 中不允许注释", reason="comment_not_allowed")
        statements = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
        if len(statements) != 1:
            raise SqlGuardError(f"只允许执行单条语句（解析到 {len(statements)} 条）", reason="multiple_statements")
        root = statements[0]
        if not isinstance(root, exp.Select):
            raise SqlGuardError(
                f"只允许 SELECT 查询，拒绝 {type(root).__name__}", reason="statement_not_allowed"
            )
        self._check_structure(root)
        self._check_functions(root)
        tables, alias_map = self._check_tables(root)
        columns = self._check_columns(root, alias_map, tables)
        regions_tuple = self._normalize_regions(regions)
        applied_rls = self._apply_rls(root, regions_tuple)
        applied_limit = self._apply_limit(root)
        rewritten = root.sql(dialect="duckdb")
        return GuardResult(
            rewritten,
            sql,
            applied_rls=applied_rls,
            applied_limit=applied_limit,
            tables=tables,
            columns=columns,
            regions=regions_tuple,
        )

    # ── 结构检查 ────────────────────────────────────────────
    def _check_structure(self, root: exp.Select) -> None:
        if root.args.get("with_"):
            raise SqlGuardError("不允许 CTE（WITH）查询", reason="cte_not_allowed")
        selects = list(root.find_all(exp.Select))
        if len(selects) != 1:
            raise SqlGuardError("不允许子查询 / 嵌套 SELECT，请使用语义层查询", reason="subquery_not_allowed")
        if (
            root.find(exp.Union) is not None
            or root.find(exp.Intersect) is not None
            or root.find(exp.Except) is not None
        ):
            raise SqlGuardError("不允许集合运算（UNION / INTERSECT / EXCEPT）", reason="set_operation_not_allowed")
        for star in root.find_all(exp.Star):
            if not isinstance(star.parent, exp.Count):
                raise SqlGuardError("不允许 SELECT *，必须显式列出字段", reason="star_not_allowed")
        count_star = any(isinstance(star.parent, exp.Count) for star in root.find_all(exp.Star))
        if root.find(exp.Column) is None and not count_star:
            raise SqlGuardError("查询必须引用至少一个字段", reason="empty_query")

    def _check_functions(self, root: exp.Select) -> None:
        for fn in root.find_all(exp.Func):
            candidates = {type(fn).__name__.lower()}
            name = getattr(fn, "name", "")
            if name:
                candidates.add(str(name).lower())
            try:
                candidates.add(str(fn.sql_name()).lower())
            except Exception:  # noqa: BLE001
                pass
            for cand in candidates:
                if not cand:
                    continue
                if cand in _DANGEROUS_NAMES or cand.startswith(_DANGEROUS_TYPE_PREFIXES):
                    raise SqlGuardError(f"检测到禁止使用的函数：{cand}", reason="forbidden_function")

    # ── 表 / 列检查 ─────────────────────────────────────────
    def _check_tables(self, root: exp.Select) -> tuple[list[str], dict[str, str]]:
        tables = [t for t in root.find_all(exp.Table)]
        if not tables:
            raise SqlGuardError("未找到数据表", reason="no_table")
        names: list[str] = []
        alias_map: dict[str, str] = {}
        for table in tables:
            if isinstance(table.this, exp.Func) or not table.name:
                raise SqlGuardError("不允许使用表函数（table function）", reason="table_function_not_allowed")
            name = table.name
            if name not in self.allowed_tables:
                raise SqlGuardError(f"不允许访问表：{name}", reason="table_not_allowed")
            alias = table.alias_or_name
            if alias in alias_map and alias_map[alias] != name:
                raise SqlGuardError(f"表别名冲突：{alias}", reason="alias_conflict")
            alias_map[alias] = name
            if name not in names:
                names.append(name)
        return names, alias_map

    def _check_columns(self, root: exp.Select, alias_map: dict[str, str], tables: list[str]) -> list[str]:
        select_aliases: set[str] = set()
        for alias_expr in root.find_all(exp.Alias):
            if alias_expr.alias:
                select_aliases.add(alias_expr.alias.lower())
        all_columns: dict[str, set[str]] = {
            t: {c.lower() for c in TABLE_SCHEMAS[t]} for t in tables
        }
        unqualified_allowed: set[str] = set(select_aliases)
        for cols in all_columns.values():
            unqualified_allowed |= cols
        used: list[str] = []
        for col in root.find_all(exp.Column):
            col_name = col.name
            if not col_name:
                continue
            key = col_name.lower()
            if col.table:
                real_table = alias_map.get(col.table)
                if real_table is None:
                    raise SqlGuardError(f"字段 {col.table}.{col_name} 引用了未知表别名", reason="unknown_alias")
                if key not in all_columns[real_table]:
                    raise SqlGuardError(
                        f"字段不在白名单：{col.table}.{col_name}（表 {real_table}）", reason="column_not_allowed"
                    )
            else:
                parent = col.parent
                # ORDER BY / GROUP BY 中引用 SELECT 别名是合法的
                if key not in unqualified_allowed:
                    raise SqlGuardError(f"字段不在白名单：{col_name}", reason="column_not_allowed")
                if isinstance(parent, exp.Order) or isinstance(parent, exp.Group):
                    continue
            if key not in used:
                used.append(key)
        return used

    # ── RLS / LIMIT 改写 ────────────────────────────────────
    def _normalize_regions(self, regions: list[str] | None) -> tuple[str, ...] | None:
        if regions is None:
            return None
        cleaned = [r for r in dict.fromkeys(regions) if r]
        for region in cleaned:
            if region not in REGIONS:
                raise SqlGuardError(f"非法区域范围：{region}", reason="invalid_region")
        if not cleaned:
            raise SqlGuardError("区域权限为空，拒绝查询", reason="empty_region_scope")
        return tuple(cleaned)

    def _apply_rls(self, root: exp.Select, regions: tuple[str, ...] | None) -> bool:
        if regions is None:
            return False
        order_alias: str | None = None
        for table in root.find_all(exp.Table):
            if table.name == "dwd_orders":
                order_alias = table.alias_or_name
                break
        if order_alias is None:
            return False
        predicate = exp.column("region", table=order_alias).isin(*[exp.Literal.string(r) for r in regions])
        existing = root.args.get("where")
        if existing is not None and isinstance(existing, exp.Where):
            root.set("where", exp.Where(this=exp.And(this=existing.this, expression=predicate)))
        else:
            root.set("where", exp.Where(this=predicate))
        return True

    def _apply_limit(self, root: exp.Select) -> bool:
        limit = root.args.get("limit")
        current: int | None = None
        if limit is not None:
            expr = limit.expression
            if not isinstance(expr, exp.Literal) or not expr.is_int:
                raise SqlGuardError("LIMIT 必须是整数字面量", reason="invalid_limit")
            current = int(expr.this)
            if current < 1:
                raise SqlGuardError("LIMIT 必须大于 0", reason="invalid_limit")
        if current is None or current > self.max_rows:
            root.set("limit", exp.Limit(expression=exp.Literal.number(self.max_rows)))
            return True
        return False
