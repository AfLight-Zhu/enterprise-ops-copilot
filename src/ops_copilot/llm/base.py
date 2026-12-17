"""LLM 客户端抽象：消息、用量、响应与 JSON 解析辅助。"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ChatMessage:
    role: str  # system | user | assistant
    content: str


@dataclass
class LLMUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_cny: float = 0.0


@dataclass
class LLMResponse:
    text: str
    model: str = ""
    provider: str = ""
    usage: LLMUsage = field(default_factory=LLMUsage)


class BaseLLM(ABC):
    provider: str = "base"
    model: str = "base"

    @abstractmethod
    def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
    ) -> LLMResponse:
        """调用模型并返回文本与用量；失败抛出 LLMError。"""


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


def strip_code_fence(text: str) -> str:
    """去掉 ```json ... ``` 代码块包裹。"""
    if not text:
        return ""
    m = _FENCE_RE.search(text)
    return m.group(1).strip() if m else text.strip()


def parse_json_object(text: str) -> dict | None:
    """尽力从模型输出中解析一个 JSON 对象；失败返回 None（不抛异常）。"""
    cleaned = strip_code_fence(text)
    if not cleaned:
        return None
    for candidate in (cleaned,):
        try:
            obj = json.loads(candidate)
            return obj if isinstance(obj, dict) else None
        except (json.JSONDecodeError, TypeError):
            pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(cleaned[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except (json.JSONDecodeError, TypeError):
            return None
    return None
