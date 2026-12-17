"""Agent Harness 运行时：预算守卫、工具注册（重试 / 超时 / 熔断）、LLM 调用封装与 Trace。"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from typing import Any

from ..config import Settings
from ..errors import BudgetExceededError, CircuitOpenError, LLMError, OpsCopilotError, ToolTimeoutError
from ..llm.base import BaseLLM, ChatMessage
from .context import CompactionInfo, ContextCompactor, estimate_tokens, messages_tokens
from .trace import Tracer

USAGE_KEYS: tuple[str, ...] = ("steps", "tool_calls", "llm_calls", "prompt_tokens", "completion_tokens")
_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="ops-tool")
_RETRYABLE = (TimeoutError, ToolTimeoutError, ConnectionError, OSError)


def add_usage(left: dict[str, Any] | None, right: dict[str, Any] | None) -> dict[str, Any]:
    """LangGraph state reducer：用量字典按 key 累加（int 计数 + float 成本）。"""
    merged: dict[str, Any] = dict(left or {})
    for key, value in (right or {}).items():
        if isinstance(value, int | float) and not isinstance(value, bool):
            merged[key] = round(float(merged.get(key, 0) or 0) + float(value), 6)
        else:
            merged[key] = value
    # 计数字段保持 int（除成本）
    for key in USAGE_KEYS:
        if key in merged:
            merged[key] = int(merged[key])
    if "cost_cny" in merged:
        merged["cost_cny"] = round(float(merged["cost_cny"]), 6)
    return merged


def normalize_usage(usage: dict[str, Any] | None) -> dict[str, Any]:
    base: dict[str, Any] = {k: 0 for k in USAGE_KEYS}
    base["cost_cny"] = 0.0
    for key, value in (usage or {}).items():
        base[key] = value
    return base


# ── 预算守卫 ────────────────────────────────────────────────
def check_budget(
    state: dict[str, Any],
    settings: Settings,
    *,
    extra_steps: int = 0,
    extra_tool_calls: int = 0,
    extra_tokens: int = 0,
    extra_cost: float = 0.0,
) -> dict[str, Any]:
    """运行前检查预算：步数 / 工具调用 / token / 成本 / 墙钟超时；超限抛 BudgetExceededError。"""
    usage = normalize_usage(state.get("usage"))
    steps = int(usage["steps"]) + extra_steps
    tool_calls = int(usage["tool_calls"]) + extra_tool_calls
    tokens = int(usage["prompt_tokens"]) + int(usage["completion_tokens"]) + extra_tokens
    cost = float(usage["cost_cny"]) + extra_cost
    if extra_steps and steps > settings.max_steps:
        raise BudgetExceededError(
            f"步数预算耗尽（{steps}/{settings.max_steps}）", details={"limit": "max_steps", "value": steps}
        )
    if tool_calls > settings.max_tool_calls:
        raise BudgetExceededError(
            f"工具调用预算耗尽（{tool_calls}/{settings.max_tool_calls}）",
            details={"limit": "max_tool_calls", "value": tool_calls},
        )
    if tokens > settings.max_tokens_per_run:
        raise BudgetExceededError(
            f"Token 预算耗尽（{tokens}/{settings.max_tokens_per_run}）",
            details={"limit": "max_tokens", "value": tokens},
        )
    if cost > settings.max_cost_per_run_cny:
        raise BudgetExceededError(
            f"成本预算耗尽（¥{cost:.4f}/{settings.max_cost_per_run_cny}）",
            details={"limit": "max_cost", "value": round(cost, 6)},
        )
    started_at = state.get("started_at")
    if started_at is not None:
        elapsed = time.time() - float(started_at)
        if elapsed > settings.run_timeout_seconds:
            raise BudgetExceededError(
                f"运行超时（{elapsed:.2f}s > {settings.run_timeout_seconds}s）",
                details={"limit": "run_timeout", "value": round(elapsed, 2)},
            )
    return usage


# ── 熔断器 ──────────────────────────────────────────────────
@dataclass
class _BreakerState:
    failures: int = 0
    opened_at: float | None = None
    half_open: bool = False


class CircuitBreaker:
    """按工具名维护的熔断器：连续失败 N 次打开，冷却后半开放行一次试探。"""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.failure_threshold = int(failure_threshold)
        self.cooldown_seconds = float(cooldown_seconds)
        self.clock = clock
        self._states: dict[str, _BreakerState] = {}
        self._lock = threading.Lock()

    def before_call(self, name: str) -> None:
        with self._lock:
            st = self._states.setdefault(name, _BreakerState())
            if st.opened_at is None:
                return
            if self.clock() - st.opened_at < self.cooldown_seconds:
                remaining = self.cooldown_seconds - (self.clock() - st.opened_at)
                raise CircuitOpenError(
                    f"工具 {name} 熔断中，约 {remaining:.1f}s 后重试",
                    details={"tool": name, "retry_after_s": round(remaining, 2)},
                )
            st.half_open = True

    def record_success(self, name: str) -> None:
        with self._lock:
            self._states[name] = _BreakerState()

    def record_failure(self, name: str) -> None:
        with self._lock:
            st = self._states.setdefault(name, _BreakerState())
            if st.half_open or st.opened_at is not None:
                st.opened_at = self.clock()
                st.half_open = False
                return
            st.failures += 1
            if st.failures >= self.failure_threshold:
                st.opened_at = self.clock()

    def state_of(self, name: str) -> str:
        with self._lock:
            st = self._states.get(name)
            if st is None or st.failures == 0 and st.opened_at is None:
                return "closed"
            if st.opened_at is None:
                return "closed"
            if st.half_open:
                return "half_open"
            if self.clock() - st.opened_at >= self.cooldown_seconds:
                return "half_open"
            return "open"

    def reset(self) -> None:
        with self._lock:
            self._states.clear()


# ── 工具注册表 ──────────────────────────────────────────────
@dataclass
class ToolCallResult:
    ok: bool
    value: Any = None
    error: str | None = None
    code: str | None = None
    attempts: int = 1
    elapsed_ms: float = 0.0


@dataclass
class ToolSpec:
    name: str
    fn: Callable[..., Any]
    description: str = ""
    timeout: float | None = None
    retry_attempts: int | None = None


class ToolRegistry:
    """工具统一出口：超时（线程 Future）、指数退避重试（带抖动）、熔断、错误归一化。"""

    def __init__(
        self,
        *,
        circuit: CircuitBreaker | None = None,
        retry_attempts: int = 2,
        backoff_seconds: float = 0.05,
        default_timeout: float = 20.0,
        retryable: tuple[type[BaseException], ...] = _RETRYABLE,
        sleeper: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self.circuit = circuit or CircuitBreaker()
        self.retry_attempts = int(retry_attempts)
        self.backoff_seconds = float(backoff_seconds)
        self.default_timeout = float(default_timeout)
        self.retryable = retryable
        self.sleeper = sleeper
        self.rng = rng or random.Random(7)
        self._tools: dict[str, ToolSpec] = {}
        self._lock = threading.Lock()

    def register(
        self,
        name: str,
        fn: Callable[..., Any],
        *,
        description: str = "",
        timeout: float | None = None,
        retry_attempts: int | None = None,
    ) -> None:
        with self._lock:
            self._tools[name] = ToolSpec(name, fn, description, timeout, retry_attempts)

    def names(self) -> list[str]:
        with self._lock:
            return sorted(self._tools)

    def spec(self, name: str) -> ToolSpec:
        with self._lock:
            if name not in self._tools:
                raise KeyError(name)
            return self._tools[name]

    def call(self, name: str, /, **kwargs: Any) -> ToolCallResult:
        started = time.perf_counter()

        def fail(msg: str, code: str, attempts: int) -> ToolCallResult:
            elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
            return ToolCallResult(ok=False, error=msg, code=code, attempts=attempts, elapsed_ms=elapsed_ms)

        try:
            spec = self.spec(name)
        except KeyError:
            return fail(f"未知工具：{name}", "harness.unknown_tool", 0)

        max_attempts = 1 + (self.retry_attempts if spec.retry_attempts is None else int(spec.retry_attempts))
        timeout = self.default_timeout if spec.timeout is None else float(spec.timeout)
        attempts = 0
        last_exc: BaseException | None = None
        for attempt in range(1, max_attempts + 1):
            attempts = attempt
            try:
                self.circuit.before_call(name)
            except CircuitOpenError as exc:
                return ToolCallResult(
                    ok=False, error=exc.message, code=exc.code, attempts=attempts - 1,
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                )
            try:
                future = _EXECUTOR.submit(spec.fn, **kwargs)
                value = future.result(timeout=timeout)
            except FutureTimeout:
                last_exc = ToolTimeoutError(f"工具 {name} 执行超时（>{timeout}s）", details={"tool": name})
            except Exception as exc:  # noqa: BLE001 - 工具异常统一在这里归一化
                last_exc = exc
            else:
                self.circuit.record_success(name)
                return ToolCallResult(
                    ok=True, value=value, attempts=attempt, elapsed_ms=round((time.perf_counter() - started) * 1000, 2)
                )
            retryable = isinstance(last_exc, self.retryable)
            if not retryable or attempt >= max_attempts:
                break
            delay = self.backoff_seconds * (2 ** (attempt - 1))
            self.sleeper(delay + self.rng.uniform(0, self.backoff_seconds * 0.5))
        self.circuit.record_failure(name)
        if isinstance(last_exc, OpsCopilotError):
            return fail(last_exc.message, last_exc.code, attempts)
        return fail(f"{type(last_exc).__name__}: {str(last_exc)[:240]}", "harness.tool_failed", attempts)


# ── 运行时门面 ──────────────────────────────────────────────
@dataclass
class LLMOutcome:
    ok: bool
    text: str = ""
    error: str | None = None
    code: str | None = None
    usage: dict[str, Any] | None = None
    attempts: int = 0
    elapsed_ms: float = 0.0
    compaction: dict[str, Any] | None = None


class HarnessRuntime:
    """一次服务生命周期内共享的运行时：节点通过它调用工具与 LLM，自动做预算检查、重试、熔断与 Trace。"""

    def __init__(
        self,
        settings: Settings,
        tracer: Tracer,
        *,
        llm: BaseLLM | None = None,
        tools: ToolRegistry | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.tracer = tracer
        self.llm = llm
        self.tools = tools or ToolRegistry(
            circuit=CircuitBreaker(
                failure_threshold=settings.circuit_breaker_failures,
                cooldown_seconds=settings.circuit_breaker_cooldown_seconds,
            ),
            retry_attempts=settings.tool_retry_attempts,
            backoff_seconds=settings.tool_retry_backoff_seconds,
            default_timeout=settings.tool_timeout_seconds,
            sleeper=sleeper,
        )
        self.sleeper = sleeper

    def register_tool(self, name: str, fn: Callable[..., Any], **kwargs: Any) -> None:
        self.tools.register(name, fn, **kwargs)

    def check_budget(self, state: dict[str, Any], **extra: Any) -> dict[str, Any]:
        return check_budget(state, self.settings, **extra)

    def call_tool(self, state: dict[str, Any], name: str, /, **kwargs: Any) -> ToolCallResult:
        self.check_budget(state, extra_tool_calls=1)
        run_id = str(state.get("run_id") or "run-unknown")
        with self.tracer.span(run_id, f"tool:{name}", kind="tool", tool=name) as ctx:
            result = self.tools.call(name, **kwargs)
            ctx["attributes"].update(
                {"ok": result.ok, "attempts": result.attempts, "code": result.code, "elapsed_ms": result.elapsed_ms}
            )
        return result

    def complete(
        self,
        state: dict[str, Any],
        messages: Sequence[ChatMessage],
        *,
        json_mode: bool = False,
        max_tokens: int | None = None,
        temperature: float | None = None,
        task: str = "llm",
    ) -> LLMOutcome:
        """带预算检查、上下文压缩、重试与用量计费的模型调用；失败返回 LLMOutcome(ok=False) 不抛异常（预算超限仍抛）。"""
        run_id = str(state.get("run_id") or "run-unknown")
        if self.llm is None:
            return LLMOutcome(ok=False, error="未配置 LLM", code="llm.not_configured")
        compactor = ContextCompactor(max_tokens=max(500, self.settings.max_tokens_per_run - 1500))
        compacted, cinfo = compactor.compact(messages)
        prompt_est = messages_tokens(compacted)
        self.check_budget(state, extra_tokens=prompt_est)
        started = time.perf_counter()
        attempts = 0
        last_error: LLMError | None = None
        for attempt in range(1, self.settings.llm_max_retries + 2):
            attempts = attempt
            try:
                with self.tracer.span(
                    run_id, f"llm:{task}", kind="llm", model=self.llm.model, provider=self.llm.provider, attempt=attempt
                ) as ctx:
                    resp = self.llm.complete(
                        compacted, temperature=temperature, max_tokens=max_tokens, json_mode=json_mode
                    )
                    prompt_tokens = resp.usage.prompt_tokens or prompt_est
                    completion_tokens = resp.usage.completion_tokens or estimate_tokens(resp.text)
                    if getattr(self.llm, "provider", "") == "offline":
                        cost = 0.0  # 离线确定性 Mock 不产生真实费用
                    else:
                        cost = (
                            prompt_tokens / 1_000_000 * self.settings.price_input_per_m_cny
                            + completion_tokens / 1_000_000 * self.settings.price_output_per_m_cny
                        )
                    delta = {
                        "llm_calls": 1,
                        "prompt_tokens": int(prompt_tokens),
                        "completion_tokens": int(completion_tokens),
                        "cost_cny": round(cost, 6),
                    }
                    ctx["attributes"].update(
                        {
                            "prompt_tokens": int(prompt_tokens),
                            "completion_tokens": int(completion_tokens),
                            "cost_cny": round(cost, 6),
                            "compacted": bool(cinfo.summarized),
                        }
                    )
                # 超预算：本次调用已经发生，仍抛出预算异常终止运行
                self.check_budget(state, extra_tokens=int(prompt_tokens) + int(completion_tokens), extra_cost=cost)
                return LLMOutcome(
                    ok=True,
                    text=resp.text,
                    usage=delta,
                    attempts=attempts,
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                    compaction=cinfo.to_dict(),
                )
            except LLMError as exc:
                last_error = exc
                if attempt <= self.settings.llm_max_retries:
                    self.sleeper(self.settings.tool_retry_backoff_seconds * attempt)
                    continue
                break
        return LLMOutcome(
            ok=False,
            error=last_error.message if last_error else "模型调用失败",
            code=last_error.code if last_error else "llm.error",
            usage={"llm_calls": attempts},
            attempts=attempts,
            elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
            compaction=cinfo.to_dict(),
        )


__all__ = [
    "CircuitBreaker",
    "CompactionInfo",
    "HarnessRuntime",
    "LLMOutcome",
    "ToolCallResult",
    "ToolRegistry",
    "ToolSpec",
    "add_usage",
    "check_budget",
    "normalize_usage",
]
