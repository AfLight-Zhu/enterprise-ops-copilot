"""轻量 BMJ25（Okapi BM25）实现：中文按字符二元组 + 英文/数字按词切分，零外部依赖。"""

from __future__ import annotations

import math
import re
from collections import Counter

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?|[\u4e00-\u9fff]+")


def tokenize(text: str) -> list[str]:
    """中文 run 切二元组（单字保留单字），英文/数字保留完整 token 并小写。"""
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer((text or "").lower()):
        seg = match.group(0)
        if seg[0].isascii():
            tokens.append(seg)
        elif len(seg) == 1:
            tokens.append(seg)
        else:
            tokens.extend(seg[i : i + 2] for i in range(len(seg) - 1))
            tokens.extend(seg[i : i + 3] for i in range(len(seg) - 2))
    return tokens


class BM25Index:
    def __init__(self, documents: list[str], *, k1: float = 1.2, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self._doc_tokens: list[Counter[str]] = []
        self._doc_len: list[int] = []
        self._df: Counter[str] = Counter()
        for doc in documents:
            toks = tokenize(doc)
            counter = Counter(toks)
            self._doc_tokens.append(counter)
            self._doc_len.append(len(toks))
            for term in counter:
                self._df[term] += 1
        self.n_docs = len(documents)
        self.avgdl = (sum(self._doc_len) / self.n_docs) if self.n_docs else 0.0

    def _idf(self, term: str) -> float:
        df = self._df.get(term, 0)
        if df == 0:
            return 0.0
        return math.log(1 + (self.n_docs - df + 0.5) / (df + 0.5))

    def score(self, query: str) -> list[float]:
        scores = [0.0] * self.n_docs
        if not self.n_docs or self.avgdl == 0:
            return scores
        q_terms = Counter(tokenize(query))
        for term, qf in q_terms.items():
            idf = self._idf(term)
            if idf == 0.0:
                continue
            for idx, tf_map in enumerate(self._doc_tokens):
                tf = tf_map.get(term, 0)
                if tf == 0:
                    continue
                denom = tf + self.k1 * (1 - self.b + self.b * self._doc_len[idx] / self.avgdl)
                scores[idx] += idf * (tf * (self.k1 + 1)) / denom * min(qf, 3)
        return scores

    def search(self, query: str, top_k: int = 5) -> list[tuple[int, float]]:
        scores = self.score(query)
        ranked = [(idx, s) for idx, s in enumerate(scores) if s > 0]
        ranked.sort(key=lambda x: (-x[1], x[0]))
        return ranked[:top_k]
