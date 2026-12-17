"""依赖容器：装配数仓、语义层、检索、缓存、动作存储、运行时与工具注册。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ..actions.store import ActionStore
from ..config import Settings
from ..harness.cache import DEFAULT_VOCABULARY, SemanticCache
from ..harness.guardrails import screen_untrusted_text
from ..harness.runtime import HarnessRuntime
from ..harness.trace import Tracer
from ..llm import BaseLLM, build_llm
from ..retrieval import HybridRetriever, load_policy_chunks
from ..retrieval.dense import HashEmbedder
from ..semantic import SemanticLayer, SemanticParser
from ..sql.guard import SqlGuard
from ..warehouse import WarehouseEngine, ensure_warehouse


def build_vocabulary(layer: SemanticLayer) -> list[str]:
    vocab: set[str] = set(DEFAULT_VOCABULARY)
    for m in layer.metrics.values():
        vocab.add(m.name)
        vocab.add(m.label)
        vocab.update(m.aliases)
    for d in layer.dimensions.values():
        vocab.add(d.name)
        vocab.add(d.label)
        vocab.update(d.aliases)
        if d.values:
            vocab.update(d.values)
    return sorted(v for v in vocab if v)


@dataclass
class Dependencies:
    settings: Settings
    tracer: Tracer
    llm: BaseLLM
    layer: SemanticLayer
    parser: SemanticParser
    warehouse: WarehouseEngine
    sql_guard: SqlGuard
    retriever: HybridRetriever
    cache: SemanticCache
    actions: ActionStore
    runtime: HarnessRuntime
    today: date | None = None
    _closed: bool = field(default=False, init=False)

    def today_date(self) -> date:
        return self.today or date.today()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.cache.close()
        self.actions.close()
        self.warehouse.close()


def build_dependencies(settings: Settings, *, llm: BaseLLM | None = None) -> Dependencies:
    """装配全部依赖并注册 Harness 工具（顺序：先初始化组件，再注册工具）。"""
    settings.ensure_dirs()
    ensure_warehouse(
        settings.warehouse_dir,
        auto_init=settings.auto_init_warehouse,
        demo_rows=settings.demo_warehouse_rows,
        demo_tickets=settings.demo_warehouse_tickets,
        threads=settings.duckdb_threads,
    )
    warehouse = WarehouseEngine(
        settings.warehouse_dir,
        threads=settings.duckdb_threads,
        memory_limit=settings.duckdb_memory_limit,
        sql_timeout_seconds=settings.sql_timeout_seconds,
        max_rows=settings.max_sql_rows,
    )
    sql_guard = SqlGuard(max_rows=settings.max_sql_rows)
    layer = SemanticLayer.from_file()
    parser = SemanticParser(layer)
    chunks = load_policy_chunks(settings.policy_dir)
    embedder = HashEmbedder(settings.dense_dim)
    retriever = HybridRetriever(chunks, embedder=embedder)
    cache = SemanticCache(
        db_path=settings.cache_db,
        embedder=embedder,
        threshold=settings.cache_similarity_threshold,
        ttl_seconds=settings.cache_ttl_seconds,
        max_entries=settings.cache_max_entries,
        vocabulary=build_vocabulary(layer),
    )
    actions = ActionStore(settings.action_db)
    tracer = Tracer(settings.trace_dir)
    runtime = HarnessRuntime(settings, tracer, llm=llm or build_llm(settings))

    def tool_warehouse_query(sql: str, regions: list[str] | None = None) -> dict[str, Any]:
        guarded = sql_guard.validate_and_rewrite(sql, regions=regions)
        result = warehouse.execute(guarded.sql)
        return {"guard": guarded.to_dict(), "result": result.model_dump(mode="json")}

    def tool_order_lookup(order_id: int, regions: list[str] | None = None) -> dict[str, Any] | None:
        oid = int(order_id)
        sql = (
            "SELECT o.order_id, o.order_month, o.order_date, o.region, o.province, o.category, o.sku_id, "
            "o.supplier_id, o.channel, o.quantity, o.paid_amount, o.refund_amount, o.status, "
            "o.promised_days, o.ship_days, o.is_late "
            f"FROM dwd_orders o WHERE o.order_id = {oid} LIMIT 1"
        )
        guarded = sql_guard.validate_and_rewrite(sql, regions=regions)
        result = warehouse.execute(guarded.sql, max_rows=1)
        return result.rows[0] if result.rows else None

    def tool_policy_retrieve(query: str, top_k: int | None = None) -> list[dict[str, Any]]:
        k = int(top_k or settings.retrieval_top_k)
        hits = retriever.search(query, top_k=k)
        out: list[dict[str, Any]] = []
        for h in hits:
            cleaned, warn = screen_untrusted_text(h.chunk.text)
            out.append(
                {
                    "doc_id": h.chunk.doc_id,
                    "chunk_id": h.chunk.chunk_id,
                    "title": h.chunk.title,
                    "section": h.chunk.section,
                    "text": cleaned,
                    "snippet": h.snippet,
                    "score": round(h.score, 5),
                    "rerank_score": round(h.rerank_score, 5),
                    "bm25": h.bm25,
                    "dense": h.dense,
                    "injection_warning": warn,
                }
            )
        return out

    def tool_action_execute(action_id: str) -> dict[str, Any]:
        return actions.mark_executed(action_id).model_dump(mode="json")

    def tool_warehouse_health() -> dict[str, Any]:
        return warehouse.health(full=False)

    runtime.register_tool("warehouse_query", tool_warehouse_query, description="SQL 守卫校验 + DuckDB 执行")
    runtime.register_tool("order_lookup", tool_order_lookup, description="按订单号查询订单（带行级权限）")
    runtime.register_tool(
        "policy_retrieve", tool_policy_retrieve, description="政策混合检索（BM25 + 哈希向量 + RRF + 重排）"
    )
    runtime.register_tool("action_execute", tool_action_execute, description="执行已审批动作（幂等状态机）")
    runtime.register_tool("warehouse_health", tool_warehouse_health, description="数仓健康检查")

    return Dependencies(
        settings=settings,
        tracer=tracer,
        llm=runtime.llm,
        layer=layer,
        parser=parser,
        warehouse=warehouse,
        sql_guard=sql_guard,
        retriever=retriever,
        cache=cache,
        actions=actions,
        runtime=runtime,
    )
