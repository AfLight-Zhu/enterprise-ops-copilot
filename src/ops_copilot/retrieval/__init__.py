"""混合检索层：政策文档切分、BM25、哈希向量、RRF 融合与启发式重排。"""

from __future__ import annotations

from .bm25 import BM25Index, tokenize
from .chunker import PolicyChunk, chunk_markdown, load_policy_chunks
from .dense import Embedder, HashEmbedder
from .hybrid import HybridRetriever, RetrievedChunk

__all__ = [
    "BM25Index",
    "Embedder",
    "HashEmbedder",
    "HybridRetriever",
    "PolicyChunk",
    "RetrievedChunk",
    "chunk_markdown",
    "load_policy_chunks",
    "tokenize",
]
