"""OpenAI 兼容接口客户端（默认接 DeepSeek：base_url=https://api.deepseek.com）。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..errors import LLMError, LLMResponseError
from ..harness.context import estimate_tokens
from .base import BaseLLM, ChatMessage, LLMResponse, LLMUsage


class OpenAICompatLLM(BaseLLM):
    provider = "openai_compat"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.deepseek.com",
        model: str = "deepseek-chat",
        timeout: float = 45.0,
        temperature: float = 0.0,
        client: Any | None = None,
        provider: str | None = None,
    ) -> None:
        if not api_key:
            raise LLMError("缺少 API Key", code="llm.not_configured")
        self.model = model
        self.temperature = float(temperature)
        self.timeout = float(timeout)
        if provider:
            self.provider = provider
        if client is not None:
            self._client = client
        else:
            try:
                from openai import OpenAI
            except ImportError as exc:  # pragma: no cover
                raise LLMError("未安装 openai SDK：pip install openai") from exc
            self._client = OpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0)

    def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
    ) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": self.temperature if temperature is None else float(temperature),
        }
        if max_tokens is not None:
            payload["max_tokens"] = int(max_tokens)
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        try:
            resp = self._client.chat.completions.create(**payload)
        except Exception as exc:  # noqa: BLE001 - SDK 异常体系统一转为领域异常
            raise LLMError(
                f"模型调用失败：{type(exc).__name__}: {str(exc)[:200]}", details={"model": self.model}
            ) from exc
        choices = getattr(resp, "choices", None) or []
        if not choices:
            raise LLMResponseError("模型返回为空（无 choices）")
        message = getattr(choices[0], "message", None)
        text = getattr(message, "content", None)
        if not isinstance(text, str) or not text.strip():
            raise LLMResponseError("模型返回内容为空")
        usage_obj = getattr(resp, "usage", None)
        prompt_tokens = int(getattr(usage_obj, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(usage_obj, "completion_tokens", 0) or 0)
        if prompt_tokens == 0:
            prompt_tokens = sum(estimate_tokens(m.content) + 4 for m in messages)
        if completion_tokens == 0:
            completion_tokens = estimate_tokens(text)
        return LLMResponse(
            text=text.strip(),
            model=getattr(resp, "model", self.model) or self.model,
            provider=self.provider,
            usage=LLMUsage(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, cost_cny=0.0),
        )
