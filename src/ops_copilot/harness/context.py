"""上下文工程：token 估算与消息压缩（保留 system + 最近消息 + 早期摘要）。"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查时导入，避免 llm ↔ harness 循环导入
    from ..llm.base import ChatMessage

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_OTHER_RE = re.compile(r"[^\sA-Za-z0-9_\u4e00-\u9fff]")


def estimate_tokens(text: str) -> int:
    """保守估算 token 数：中文 ≈0.7 token/字，英文/数字词 ≈1.3 token/词，标点 ≈0.3。

    不依赖 tiktoken 词表下载，离线可用；误差约 ±20%，用于预算与压缩决策足够。
    """
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    words = len(_ASCII_WORD_RE.findall(text))
    other = len(_OTHER_RE.findall(text))
    return max(1, math.ceil(cjk * 0.7 + words * 1.3 + other * 0.3))


def messages_tokens(messages: Sequence[ChatMessage]) -> int:
    return sum(estimate_tokens(m.content) + 4 for m in messages)


@dataclass
class CompactionInfo:
    dropped: int = 0
    tokens_before: int = 0
    tokens_after: int = 0
    summarized: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "dropped": self.dropped,
            "tokens_before": self.tokens_before,
            "tokens_after": self.tokens_after,
            "summarized": self.summarized,
        }


def _summarize(messages: Sequence[ChatMessage], max_chars: int = 120) -> str:
    parts: list[str] = []
    for m in messages:
        snippet = re.sub(r"\s+", " ", m.content).strip().replace("\n", " ")
        if len(snippet) > 40:
            snippet = snippet[:40] + "…"
        parts.append(f"{m.role}:{snippet}")
    text = "；".join(parts)
    if len(text) > max_chars:
        text = text[:max_chars] + "…"
    return f"【历史消息摘要】共压缩 {len(messages)} 条较早消息：{text}"


class ContextCompactor:
    """按 token 预算压缩消息：system 全保留，最近消息优先保留，更早消息合并为一条摘要。"""

    def __init__(self, max_tokens: int = 8000, *, keep_recent: int = 6) -> None:
        self.max_tokens = int(max_tokens)
        self.keep_recent = int(keep_recent)

    def compact(self, messages: Sequence[ChatMessage]) -> tuple[list[ChatMessage], CompactionInfo]:
        from ..llm.base import ChatMessage

        msgs = list(messages)
        before = messages_tokens(msgs)
        info = CompactionInfo(tokens_before=before, tokens_after=before)
        if before <= self.max_tokens:
            return msgs, info

        system_msgs = [m for m in msgs if m.role == "system"]
        convo = [m for m in msgs if m.role != "system"]
        budget = self.max_tokens - messages_tokens(system_msgs)
        kept: list[ChatMessage] = []
        for m in reversed(convo):
            cost = estimate_tokens(m.content) + 4
            kept_tokens = sum(estimate_tokens(k.content) + 4 for k in kept)
            if len(kept) < self.keep_recent and kept_tokens + cost <= max(budget, 64):
                kept.append(m)
            else:
                break
        kept.reverse()
        dropped = convo[: len(convo) - len(kept)]
        result = list(system_msgs)
        if dropped:
            result.append(ChatMessage(role="system", content=_summarize(dropped)))
        result.extend(kept)
        info.dropped = len(dropped)
        info.summarized = bool(dropped)
        info.tokens_after = messages_tokens(result)
        return result, info
