"""LLM 客户端工厂：offline（确定性 Mock）/ deepseek / openai_compat（OpenAI 兼容接口）。"""

from __future__ import annotations

from ..config import Settings
from .base import BaseLLM, ChatMessage, LLMResponse, LLMUsage, parse_json_object, strip_code_fence
from .offline import OfflineLLM
from .openai_compat import OpenAICompatLLM


def build_llm(settings: Settings) -> BaseLLM:
    if settings.llm_provider == "offline":
        return OfflineLLM()
    return OpenAICompatLLM(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        model=settings.llm_model,
        timeout=settings.llm_timeout_seconds,
        temperature=settings.llm_temperature,
        provider="deepseek" if settings.llm_provider == "deepseek" else "openai_compat",
    )


__all__ = [
    "BaseLLM",
    "ChatMessage",
    "LLMResponse",
    "LLMUsage",
    "OfflineLLM",
    "OpenAICompatLLM",
    "build_llm",
    "parse_json_object",
    "strip_code_fence",
]
