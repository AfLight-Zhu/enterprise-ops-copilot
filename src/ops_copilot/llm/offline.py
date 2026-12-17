"""离线确定性 LLM（Mock）：不联网、可重复，用于测试与离线演示。

注意：离线模式下的业务规划 / 回答由 ``llm.tasks`` 中的确定性规则与语义层模板完成，
本类只实现统一 ``BaseLLM`` 接口，供预算、重试、上下文压缩等 Harness 逻辑测试使用，
不会伪装成真实大模型输出。
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence

from ..harness.context import estimate_tokens
from .base import BaseLLM, ChatMessage, LLMResponse, LLMUsage


class OfflineLLM(BaseLLM):
    provider = "offline"
    model = "offline-deterministic-mock"

    def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
    ) -> LLMResponse:
        last_user = next((m.content for m in reversed(messages) if m.role == "user"), "")
        summary = re.sub(r"\s+", " ", last_user).strip()[:40]
        if json_mode:
            text = json.dumps({"offline": True, "topic": summary}, ensure_ascii=False)
        else:
            text = f"【offline】已接收 {len(messages)} 条消息；最后一条用户消息主题：{summary or '（空）'}"
        if max_tokens is not None and max_tokens > 0:
            text = text[: max_tokens * 2]
        prompt_tokens = sum(estimate_tokens(m.content) + 4 for m in messages)
        completion_tokens = estimate_tokens(text)
        return LLMResponse(
            text=text,
            model=self.model,
            provider=self.provider,
            usage=LLMUsage(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, cost_cny=0.0),
        )
