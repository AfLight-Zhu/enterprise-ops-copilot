"""语义缓存：规范化精确匹配 + 实体签名一致 + 向量相似度 ≥ 阈值，按用户权限隔离。

- 只缓存只读问答（analytics / policy / hybrid），不缓存动作与拒绝；
- 实体签名（区域、品类、指标、数字等）不同一律视为不同问题，避免“华东”命中“华南”；
- 支持 SQLite 持久化、TTL 与 LRU 淘汰，注入时钟便于测试。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from ..retrieval.dense import HashEmbedder

_PUNCT_RE = re.compile(r"[\s，。？！、；：,\.?!;:\(\)（）\[\]【】\"'“”‘’]")
_DIGITS_RE = re.compile(r"\d+(?:\.\d+)?")
_PREFIXES = ("请问", "帮我", "帮忙", "麻烦", "请", "查一下", "查询一下", "看一下")
_PARTICLES = ("吗", "呢", "啊", "吧", "呢？")

SYNONYMS: dict[str, str] = {
    "商品类别": "品类",
    "商品分类": "品类",
    "类目": "品类",
    "分类": "品类",
    "大区": "区域",
    "地区": "区域",
    "片区": "区域",
    "退款比例": "退款率",
    "退款占比": "退款率",
    "实付金额": "销售额",
    "实付销售额": "销售额",
    "成交额": "销售额",
    "销售金额": "销售额",
    "gmv": "销售额",
    "营收": "销售额",
    "订单数量": "订单量",
    "订单数": "订单量",
    "工单数量": "工单量",
    "工单数": "工单量",
    "平均处理时间": "平均处理时长",
    "工单处理时长": "平均处理时长",
    "平均满意度": "满意度",
    "满意度评分": "满意度",
    "延迟发货比例": "延迟发货率",
    "迟发率": "延迟发货率",
    "延迟率": "延迟发货率",
    "笔单价": "客单价",
    "平均订单金额": "客单价",
    "多久": "几天",
}

DEFAULT_VOCABULARY: tuple[str, ...] = (
    # 区域 / 省份
    "华东", "华南", "华北", "华中", "西南", "西北",
    "上海", "江苏", "浙江", "安徽", "广东", "福建", "广西", "北京", "天津", "河北", "山东",
    "湖北", "湖南", "河南", "四川", "重庆", "云南", "陕西", "甘肃", "新疆",
    # 品类
    "生鲜", "服饰", "美妆", "数码", "家居", "食品", "母婴", "运动",
    # 渠道 / 工单类型 / 动作
    "app", "小程序", "pc", "门店", "退货", "换货", "赔付", "投诉", "物流",
    "补偿", "优惠券", "工单", "审批", "发票", "价保", "会员", "积分", "风控", "隐私", "供应商",
    # 指标 / 维度
    "销售额", "退款金额", "退款率", "订单量", "客单价", "延迟发货率", "平均处理时长", "工单量", "满意度",
    "区域", "省份", "品类", "渠道", "按月", "月份", "趋势", "供应商", "工单类型",
)


class SemanticCache:
    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        embedder: HashEmbedder | None = None,
        threshold: float = 0.97,
        ttl_seconds: int = 3600,
        max_entries: int = 256,
        vocabulary: Iterable[str] = DEFAULT_VOCABULARY,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.threshold = float(threshold)
        self.ttl_seconds = int(ttl_seconds)
        self.max_entries = int(max_entries)
        self.embedder = embedder or HashEmbedder()
        self.clock = clock
        self._vocab = sorted({str(v).lower() for v in vocabulary if str(v)}, key=len, reverse=True)
        self._lock = threading.RLock()
        self._rows: dict[tuple[str, str], dict[str, Any]] = {}
        self._db_path: Path | None = Path(db_path) if db_path else None
        self._conn: sqlite3.Connection | None = None
        self.stats: dict[str, int] = {
            "hits": 0,
            "misses": 0,
            "exact_hits": 0,
            "semantic_hits": 0,
            "stores": 0,
            "evictions": 0,
        }
        if self._db_path is not None:
            self._init_db()

    # ── 规范化与签名 ────────────────────────────────────────
    def canonicalize(self, question: str) -> str:
        text = unicodedata.normalize("NFKC", question or "").lower().strip()
        for prefix in _PREFIXES:
            if text.startswith(prefix):
                text = text[len(prefix):]
        for src, dst in sorted(SYNONYMS.items(), key=lambda kv: -len(kv[0])):
            text = text.replace(src, dst)
        text = _PUNCT_RE.sub("", text).replace(" ", "")
        # 区域说法归一：华东地区 / 华东区域 / 华东大区 / 华东区 → 华东
        for region in ("华东", "华南", "华北", "华中", "西南", "西北"):
            for suffix in ("地区", "区域", "大区", "区"):
                text = text.replace(f"{region}{suffix}", region)
        for particle in _PARTICLES:
            while text.endswith(particle):
                text = text[: -len(particle)]
        text = text.replace("吗", "").replace("呢", "").replace("的", "")
        return text

    def signature(self, question: str) -> str:
        text = unicodedata.normalize("NFKC", question or "").lower()
        hits = [v for v in self._vocab if v in text]
        nums = _DIGITS_RE.findall(text)
        raw = "|".join(sorted(set(hits)) + ["#" + n for n in sorted(set(nums))])
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    # ── SQLite 持久化 ───────────────────────────────────────
    def _init_db(self) -> None:
        assert self._db_path is not None
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS semantic_cache (
                scope TEXT NOT NULL,
                canonical TEXT NOT NULL,
                question TEXT NOT NULL,
                signature TEXT NOT NULL,
                embedding TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL,
                last_hit_at REAL NOT NULL,
                hits INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (scope, canonical)
            )
            """
        )
        self._conn.commit()
        for row in self._conn.execute(
            "SELECT scope, canonical, question, signature, embedding, payload, created_at, last_hit_at, hits "
            "FROM semantic_cache"
        ):
            scope, canonical, question, signature, embedding, payload, created_at, last_hit_at, hits = row
            self._rows[(scope, canonical)] = {
                "scope": scope,
                "canonical": canonical,
                "question": question,
                "signature": signature,
                "embedding": json.loads(embedding),
                "payload": json.loads(payload),
                "created_at": created_at,
                "last_hit_at": last_hit_at,
                "hits": hits,
            }

    def _persist(self, row: dict[str, Any]) -> None:
        if self._conn is None:
            return
        self._conn.execute(
            "INSERT OR REPLACE INTO semantic_cache "
            "(scope, canonical, question, signature, embedding, payload, created_at, last_hit_at, hits) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                row["scope"], row["canonical"], row["question"], row["signature"],
                json.dumps(row["embedding"]), json.dumps(row["payload"], ensure_ascii=False),
                row["created_at"], row["last_hit_at"], row["hits"],
            ),
        )
        self._conn.commit()

    def _delete_rows(self, keys: list[tuple[str, str]]) -> None:
        for key in keys:
            self._rows.pop(key, None)
            if self._conn is not None:
                self._conn.execute("DELETE FROM semantic_cache WHERE scope = ? AND canonical = ?", key)
        if self._conn is not None and keys:
            self._conn.commit()

    # ── 读写 ────────────────────────────────────────────────
    def _expired(self, row: dict[str, Any], now: float) -> bool:
        return self.ttl_seconds > 0 and (now - float(row["created_at"])) > self.ttl_seconds

    def get(self, question: str, scope_key: str) -> dict[str, Any] | None:
        with self._lock:
            now = self.clock()
            self._purge_expired(now)
            canonical = self.canonicalize(question)
            row = self._rows.get((scope_key, canonical))
            if row is not None:
                return self._hit(row, now, exact=True)
            sig = self.signature(question)
            qvec = self.embedder.embed(canonical)
            best: tuple[float, dict[str, Any]] | None = None
            for row in self._rows.values():
                if row["scope"] != scope_key or row["signature"] != sig:
                    continue
                if row["canonical"] == canonical:
                    continue
                sim = float(self.embedder.cosine(qvec, row["embedding"]))
                if sim >= self.threshold and (best is None or sim > best[0]):
                    best = (sim, row)
            if best is not None:
                return self._hit(best[1], now, exact=False)
            self.stats["misses"] += 1
            return None

    def _hit(self, row: dict[str, Any], now: float, *, exact: bool) -> dict[str, Any]:
        row["hits"] = int(row["hits"]) + 1
        row["last_hit_at"] = now
        self._persist(row)
        self.stats["hits"] += 1
        self.stats["exact_hits" if exact else "semantic_hits"] += 1
        payload = dict(row["payload"])
        payload["_cache"] = {"matched_question": row["question"], "hits": row["hits"], "exact": exact}
        return payload

    def set(self, question: str, scope_key: str, payload: dict[str, Any]) -> str:
        with self._lock:
            now = self.clock()
            self._purge_expired(now)
            canonical = self.canonicalize(question)
            row = {
                "scope": scope_key,
                "canonical": canonical,
                "question": question,
                "signature": self.signature(question),
                "embedding": self.embedder.embed(canonical),
                "payload": payload,
                "created_at": now,
                "last_hit_at": now,
                "hits": 0,
            }
            self._rows[(scope_key, canonical)] = row
            self._persist(row)
            self.stats["stores"] += 1
            self._evict_lru()
            return canonical

    def _purge_expired(self, now: float) -> None:
        expired = [k for k, r in self._rows.items() if self._expired(r, now)]
        if expired:
            self._delete_rows(expired)

    def _evict_lru(self) -> None:
        if len(self._rows) <= self.max_entries:
            return
        ordered = sorted(self._rows.items(), key=lambda kv: float(kv[1]["last_hit_at"]))
        remove = [k for k, _ in ordered[: len(self._rows) - self.max_entries]]
        self.stats["evictions"] += len(remove)
        self._delete_rows(remove)

    def clear(self) -> None:
        with self._lock:
            keys = list(self._rows)
            self._delete_rows(keys)

    def snapshot_stats(self) -> dict[str, Any]:
        with self._lock:
            lookups = self.stats["hits"] + self.stats["misses"]
            return {
                **self.stats,
                "entries": len(self._rows),
                "hit_rate": round(self.stats["hits"] / lookups, 4) if lookups else 0.0,
                "threshold": self.threshold,
                "ttl_seconds": self.ttl_seconds,
            }

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None
