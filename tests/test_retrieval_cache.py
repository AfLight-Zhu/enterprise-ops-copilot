"""混合检索（切分 / BM25 / HashEmbedder / RRF + 重排）与语义缓存测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from ops_copilot.errors import CorpusNotFoundError
from ops_copilot.harness.cache import SemanticCache
from ops_copilot.retrieval.bm25 import BM25Index, tokenize
from ops_copilot.retrieval.chunker import chunk_markdown, load_policy_chunks
from ops_copilot.retrieval.dense import HashEmbedder
from ops_copilot.retrieval.hybrid import HybridRetriever

POLICY_DIR = Path(__file__).resolve().parents[1] / "data" / "policy"


@pytest.fixture(scope="module")
def chunks():
    return load_policy_chunks(POLICY_DIR)


@pytest.fixture(scope="module")
def retriever(chunks) -> HybridRetriever:
    return HybridRetriever(chunks, embedder=HashEmbedder(512))


# ── 切分 ────────────────────────────────────────────────────
def test_chunker_splits_policy_documents(chunks):
    assert len(chunks) >= 16
    ids = [c.chunk_id for c in chunks]
    assert len(ids) == len(set(ids))
    assert all(c.chunk_id.startswith(c.doc_id + "#") for c in chunks)
    assert all(c.text.strip() and c.title for c in chunks)
    assert {c.doc_id for c in chunks} >= {"POL-REFUND-001", "POL-FRESH-002", "POL-COUPON-004", "POL-PRIVACY-012"}


def test_chunk_markdown_handles_long_sections():
    text = "# 测试政策\n\n## 第一节\n" + "这是第一段内容。" * 30 + "\n\n## 第二节\n短内容。"
    chunks = chunk_markdown("POL-TEST-999", text, max_chars=120)
    assert len(chunks) >= 2
    assert all(len(c.text) <= 400 for c in chunks)
    assert chunks[0].doc_id == "POL-TEST-999" and chunks[0].title == "测试政策"


def test_load_policy_chunks_empty_dir_raises(tmp_path):
    with pytest.raises(CorpusNotFoundError):
        load_policy_chunks(tmp_path)


# ── BM25 与向量 ─────────────────────────────────────────────
def test_tokenize_and_bm25_ranking():
    toks = tokenize("生鲜签收后 48 小时退货 APP 订单")
    assert "生鲜" in toks and "48" in toks and "app" in toks
    idx = BM25Index(["生鲜订单 48 小时内可申请退货", "优惠券补偿需要经理审批", "发票开具与换开规则"])
    scores = idx.score("生鲜 48 小时退货")
    assert scores[0] > scores[1] and scores[0] > scores[2]
    top = idx.search("优惠券补偿审批", top_k=1)
    assert top and top[0][0] == 1


def test_hash_embedder_properties():
    emb = HashEmbedder(128)
    v1 = emb.embed("生鲜 48 小时无理由退货")
    v2 = emb.embed("生鲜 48 小时无理由退货")
    v3 = emb.embed("优惠券补偿审批权限")
    assert len(v1) == 128 and v1 == v2
    assert abs(sum(x * x for x in v1) - 1.0) < 1e-6
    assert emb.cosine(v1, v2) == pytest.approx(1.0, abs=1e-6)
    assert emb.cosine(v1, v3) < 0.9


# ── 混合检索 ────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("query", "gold_docs"),
    [
        ("生鲜类商品签收后 48 小时还能无理由退货吗？", {"POL-FRESH-002", "POL-REFUND-001"}),
        ("优惠券补偿金额超过多少需要更高级别审批？", {"POL-COUPON-004"}),
        ("延迟发货平台如何赔付？", {"POL-COMP-003"}),
        ("客户发票开错了怎么办？", {"POL-INVOICE-007"}),
        ("工单分级响应时间是多少？", {"POL-TICKET-011"}),
        ("价格保护申请需要满足什么条件？", {"POL-PRICE-006"}),
        ("供应商考核指标不达标会怎样？", {"POL-SUPPLIER-005"}),
        ("会员积分怎么抵扣和清零？", {"POL-MEMBER-008"}),
        ("客户个人信息在日志中应如何脱敏展示？", {"POL-PRIVACY-012"}),
    ],
)
def test_hybrid_search_hits_gold_document(retriever: HybridRetriever, query: str, gold_docs: set[str]):
    hits = retriever.search(query, top_k=3)
    assert hits and hits[0].chunk.doc_id in gold_docs
    scores = [h.score for h in hits]
    assert scores == sorted(scores, reverse=True)
    top = hits[0]
    assert top.rrf > 0 and top.bm25 >= 0 and top.dense >= 0 and top.rerank_score >= 0
    assert top.snippet and top.to_citation().chunk_id == top.chunk.chunk_id


def test_hybrid_search_limits_and_empty(retriever: HybridRetriever):
    assert retriever.search("   ") == []
    assert len(retriever.search("生鲜 48 小时退货", top_k=2)) <= 2
    hits = retriever.search("48 小时", top_k=4)
    assert any("48" in h.chunk.text for h in hits)


# ── 语义缓存 ────────────────────────────────────────────────
class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_cache(tmp_path: Path | None = None, **kwargs) -> SemanticCache:
    return SemanticCache(
        db_path=tmp_path / "cache.sqlite" if tmp_path else None,
        embedder=HashEmbedder(512),
        threshold=kwargs.pop("threshold", 0.97),
        ttl_seconds=kwargs.pop("ttl_seconds", 3600),
        max_entries=kwargs.pop("max_entries", 32),
        clock=kwargs.pop("clock", FakeClock()),
        **kwargs,
    )


def test_cache_canonicalize_and_signature():
    cache = make_cache()
    assert cache.canonicalize("请问 2026年Q3 华东地区各品类的退款比例排名？") == cache.canonicalize(
        "2026年Q3 华东区各品类退款率排名"
    )
    assert cache.signature("2026年Q3 华东区退款率") != cache.signature("2026年Q4 华东区退款率")
    assert cache.signature("华东区退款率") != cache.signature("华南区退款率")
    cache.close()


def test_cache_exact_and_semantic_hit_with_scope_isolation():
    q = "2026年Q3 华东区各品类的退款率排名"
    # 默认阈值 0.97 下，离线哈希向量对一字改写的相似度不足，不会误命中
    strict = make_cache()
    strict.set(q, "analyst|华东", {"answer": "strict"})
    assert strict.get("2026年Q3 华东区各品类退款率排行", "analyst|华东") is None
    strict.close()

    # 调低阈值以离线哈希向量演练语义命中路径（生产换 bge-m3 后保持 0.97）
    cache = make_cache(threshold=0.93)
    payload = {"answer": "ok", "route": "analytics"}
    cache.set(q, "analyst|华东", payload)
    hit = cache.get("请问2026年Q3 华东地区各品类退款比例排名？", "analyst|华东")
    assert hit is not None and hit["answer"] == "ok"
    assert hit["_cache"]["exact"] is True

    para = cache.get("2026年Q3 华东区各品类退款率排行", "analyst|华东")
    assert para is not None and para["_cache"]["exact"] is False
    assert para["_cache"]["matched_question"] == q
    assert cache.get(q, "manager|ALL") is None
    assert cache.get(q, "analyst|华南") is None
    # 实体不同（数值不同）不允许语义命中
    assert cache.get("2026年Q4 华东区各品类的退款率排名", "analyst|华东") is None
    stats = cache.snapshot_stats()
    assert stats["hits"] >= 1 and stats["semantic_hits"] >= 1 and stats["entries"] == 1
    cache.close()


def test_cache_ttl_expiry_and_lru_eviction(tmp_path):
    clock = FakeClock()
    cache = make_cache(tmp_path, ttl_seconds=100, max_entries=2, clock=clock)
    cache.set("2026年Q3 华东区退款率", "analyst|华东", {"answer": "1"})
    clock.advance(50)
    cache.set("2026年Q3 华东区销售额", "analyst|华东", {"answer": "2"})
    clock.advance(51)  # 第一条已过期（101s），第二条仍在（51s）
    assert cache.get("2026年Q3 华东区退款率", "analyst|华东") is None
    assert cache.get("2026年Q3 华东区销售额", "analyst|华东") is not None
    # LRU：加入第 3 条触发淘汰最久未使用的
    clock.advance(10)
    cache.set("2026年Q3 华东区订单量", "analyst|华东", {"answer": "3"})
    cache.set("2026年Q3 华东区客单价", "analyst|华东", {"answer": "4"})
    stats = cache.snapshot_stats()
    assert stats["entries"] <= 2 and stats["evictions"] >= 1
    cache.close()


def test_cache_persistence_reload(tmp_path):
    db = tmp_path / "persist.sqlite"
    c1 = SemanticCache(db_path=db, embedder=HashEmbedder(512))
    c1.set("2026年Q3 华东区各品类的退款率排名", "analyst|华东", {"answer": "persisted"})
    c1.close()
    c2 = SemanticCache(db_path=db, embedder=HashEmbedder(512))
    try:
        hit = c2.get("2026年Q3 华东区各品类的退款率排名", "analyst|华东")
        assert hit is not None and hit["answer"] == "persisted"
        c2.clear()
        assert c2.get("2026年Q3 华东区各品类的退款率排名", "analyst|华东") is None
    finally:
        c2.close()
