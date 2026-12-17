"""轻量离线向量：字符 n-gram 哈希 + 符号随机投影 + L2 归一化。

不依赖任何 embedding 服务或模型文件，可离线、确定性复现；生产环境可替换为 bge-m3 等
向量模型（实现相同的 ``embed`` 接口即可）。用 blake2b 而非 Python ``hash()``，
保证跨进程、跨机器结果一致。
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

_CLEAN_RE = re.compile(r"[^\w\u4e00-\u9fff]+")


class Embedder(Protocol):
    dim: int

    def embed(self, text: str) -> list[float]: ...


def _ngrams(text: str, n: int) -> list[str]:
    if len(text) < n:
        return [text] if text else []
    return [text[i : i + n] for i in range(len(text) - n + 1)]


class HashEmbedder:
    """字符 2-gram（权重 1.0）+ 3-gram（权重 0.6）+ 英文/数字词（权重 1.2）哈希到 dim 维。"""

    def __init__(self, dim: int = 512) -> None:
        self.dim = int(dim)

    def _bucket(self, token: str) -> tuple[int, float]:
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        value = int.from_bytes(digest, "little")
        idx = value % self.dim
        sign = 1.0 if (value >> 63) & 1 else -1.0
        return idx, sign

    def embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        cleaned = _CLEAN_RE.sub(" ", (text or "").lower())
        compact = cleaned.replace(" ", "")
        features: list[tuple[str, float]] = []
        for tok in cleaned.split():
            if tok.isascii():
                features.append((f"w:{tok}", 1.2))
            else:
                features.extend((f"c2:{g}", 1.0) for g in _ngrams(tok, 2))
        if compact:
            features.extend((f"c3:{g}", 0.6) for g in _ngrams(compact, 3))
        for token, weight in features:
            idx, sign = self._bucket(token)
            vec[idx] += sign * weight
        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0:
            return vec
        return [v / norm for v in vec]

    def cosine(self, a: list[float], b: list[float]) -> float:
        return sum(x * y for x, y in zip(a, b, strict=False))
