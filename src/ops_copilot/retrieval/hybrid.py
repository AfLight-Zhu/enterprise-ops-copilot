"""混合检索：BM25 + 哈希向量 → RRF 融合 → 启发式重排（数字/标题命中加权）。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..models import Citation
from .bm25 import BM25Index, tokenize
from .chunker import PolicyChunk
from .dense import Embedder, HashEmbedder

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


@dataclass
class RetrievedChunk:
    chunk: PolicyChunk
    bm25: float
    dense: float
    rrf: float
    rerank_score: float
    score: float

    @property
    def snippet(self) -> str:
        body = self.chunk.text.split("\n", 1)[1] if "\n" in self.chunk.text else self.chunk.text
        body = re.sub(r"\s+", " ", body).strip()
        return body[:110] + ("…" if len(body) > 110 else "")

    def to_citation(self) -> Citation:
        return Citation(
            doc_id=self.chunk.doc_id,
            chunk_id=self.chunk.chunk_id,
            title=self.chunk.title,
            section=self.chunk.section,
            score=round(self.score, 4),
            rerank_score=round(self.rerank_score, 4),
            snippet=self.snippet,
        )


class HybridRetriever:
    def __init__(
        self,
        chunks: list[PolicyChunk],
        *,
        embedder: Embedder | None = None,
        rrf_k: int = 60,
        rerank_weight: float = 0.45,
    ) -> None:
        if not chunks:
            raise ValueError("chunks 不能为空")
        self.chunks = list(chunks)
        self.embedder = embedder or HashEmbedder()
        self.rrf_k = rrf_k
        self.rerank_weight = rerank_weight
        self._bm25 = BM25Index([c.text for c in self.chunks])
        self._vectors: list[list[float]] = [self.embedder.embed(c.text) for c in self.chunks]
        self._token_sets: list[set[str]] = [set(tokenize(c.text)) for c in self.chunks]

    def _dense_scores(self, query: str) -> list[float]:
        if not hasattr(self.embedder, "cosine"):
            raise TypeError("embedder 需要提供 cosine(a, b) 方法")
        qvec = self.embedder.embed(query)
        cosine = self.embedder.cosine  # type: ignore[attr-defined]
        return [max(0.0, float(cosine(qvec, vec))) for vec in self._vectors]

    def _rerank(self, query: str, chunk: PolicyChunk, idx: int, rrf_norm: float) -> float:
        score = rrf_norm
        q_tokens = set(tokenize(query))
        if q_tokens:
            overlap = len(q_tokens & self._token_sets[idx])
            score += 0.26 * overlap / len(q_tokens)
            title_tokens = set(tokenize(chunk.title))
            if title_tokens:
                score += 0.16 * len(q_tokens & title_tokens) / len(q_tokens)
            section_tokens = set(tokenize(chunk.section))
            if section_tokens:
                score += 0.06 * len(q_tokens & section_tokens) / len(q_tokens)
        # 政策条款里数字（时限 / 金额阈值）是强信号：命中加权明显
        nums = set(_NUM_RE.findall(query))
        if nums:
            hit = sum(1 for n in nums if n in chunk.text)
            score += 0.10 * min(hit, 3)
        return score

    def search(self, query: str, *, top_k: int = 4) -> list[RetrievedChunk]:
        query = (query or "").strip()
        if not query:
            return []
        bm25_raw = self._bm25.score(query)
        dense_raw = self._dense_scores(query)

        bm25_ranked = sorted([(i, s) for i, s in enumerate(bm25_raw) if s > 0], key=lambda x: (-x[1], x[0]))
        dense_ranked = sorted([(i, s) for i, s in enumerate(dense_raw) if s > 0], key=lambda x: (-x[1], x[0]))
        bm_max = bm25_ranked[0][1] if bm25_ranked else 0.0
        de_max = dense_ranked[0][1] if dense_ranked else 0.0

        rrf: dict[int, float] = {}
        for rank, (i, _) in enumerate(bm25_ranked[: max(top_k * 6, 20)], start=1):
            rrf[i] = rrf.get(i, 0.0) + 1.0 / (self.rrf_k + rank)
        for rank, (i, _) in enumerate(dense_ranked[: max(top_k * 6, 20)], start=1):
            rrf[i] = rrf.get(i, 0.0) + 1.0 / (self.rrf_k + rank)
        if not rrf:
            # 极端兜底：两路都无正分时按向量相似度取前 top_k，避免空结果
            order = sorted(range(len(self.chunks)), key=lambda i: (-dense_raw[i], i))[:top_k]
            rrf = {i: 0.0001 for i in order}
        max_rrf = max(rrf.values()) or 1.0

        results: list[RetrievedChunk] = []
        for i, rrf_score in rrf.items():
            rrf_norm = rrf_score / max_rrf
            rerank = self._rerank(query, self.chunks[i], i, rrf_norm)
            final = self.rerank_weight * rrf_norm + (1 - self.rerank_weight) * min(rerank, 2.0) / 2.0
            results.append(
                RetrievedChunk(
                    chunk=self.chunks[i],
                    bm25=round(bm25_raw[i] / bm_max, 4) if bm_max else 0.0,
                    dense=round(dense_raw[i] / de_max, 4) if de_max else 0.0,
                    rrf=round(rrf_score, 5),
                    rerank_score=round(rerank, 4),
                    score=round(final, 5),
                )
            )
        results.sort(key=lambda r: (-r.score, r.chunk.index, r.chunk.doc_id))
        return results[:top_k]
