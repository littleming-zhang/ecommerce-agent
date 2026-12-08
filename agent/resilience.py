"""agent/resilience.py — 生产级 LLM 容灾封装：超时重试 + 指数退避 + 主备切换 + 熔断器。

设计目标：
1. L1 显式超时与智能重试：仅对瞬时网络/超时/429/5xx 执行指数退避重试（含抖动），对 400/401/403/404 快速失败；
2. L2 主备热切与轻量熔断器（CircuitBreaker）：主模型连续失败达到阈值（默认 3 次）后熔断 60 秒，
   期间直切备选模型（如通义 DashScope qwen-plus），60 秒后半开探测恢复；
3. 与 OpenAI SDK 完全兼容的 .chat.completions.create() 外观，零侵入接入主循环、摘要压缩与画像 Cron；
4. 所有重试、熔断、切换事件旁路发往 HookManager，绝不阻塞主业务链路。
"""

from __future__ import annotations

import logging
import random
import threading
import time
from typing import Any, Callable

from agent.hooks import HookManager

_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
_NON_RETRYABLE_STATUS_CODES = {400, 401, 403, 404, 422}
_RETRYABLE_CLASS_NAMES = {
    "APITimeoutError",
    "APIConnectionError",
    "RateLimitError",
    "InternalServerError",
    "TimeoutException",
    "ConnectTimeout",
    "ReadTimeout",
    "ConnectError",
}
_RETRYABLE_KEYWORDS = (
    "timeout",
    "timed out",
    "connection reset",
    "connection refused",
    "connection aborted",
    "temporarily unavailable",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "rate limit",
    "too many requests",
    "server error",
    "overloaded",
    "502",
    "503",
    "504",
    "429",
)
_CONTEXT_OVERFLOW_KEYWORDS = (
    "context_length_exceeded",
    "maximum context length",
    "context window",
    "too many tokens",
    "prompt is too long",
    "input length",
    "exceeds the maximum",
)


def is_context_length_error(exc: Exception) -> bool:
    """识别模型接口返回的上下文超窗硬错误（需触发紧急硬裁切，而非傻重试）。"""
    text = f"{type(exc).__name__} {exc}".lower()
    return any(k in text for k in _CONTEXT_OVERFLOW_KEYWORDS)


def is_retryable_error(exc: Exception) -> bool:
    """严格区分瞬时可重试故障（超时/断网/429/5xx）与不可重试错误（400/401/超窗）。"""
    if is_context_length_error(exc):
        return False

    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        if status in _RETRYABLE_STATUS_CODES:
            return True
        if status in _NON_RETRYABLE_STATUS_CODES:
            return False

    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True

    cls_name = type(exc).__name__
    if cls_name in _RETRYABLE_CLASS_NAMES:
        return True

    msg = str(exc).lower()
    if any(k in msg for k in ("invalid api key", "unauthorized", "authentication", "401")):
        return False
    return any(k in msg for k in _RETRYABLE_KEYWORDS)


class CircuitBreaker:
    """线程安全的轻量三态熔断器（CLOSED -> OPEN -> HALF_OPEN -> CLOSED）。"""

    def __init__(
        self,
        failure_threshold: int = 3,
        recovery_timeout_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.recovery_timeout_seconds = max(0.1, float(recovery_timeout_seconds))
        self._clock = clock
        self._lock = threading.Lock()
        self._state: str = "CLOSED"
        self._consecutive_failures: int = 0
        self._opened_at: float = 0.0
        self.total_opens: int = 0

    def allow_primary(self) -> bool:
        with self._lock:
            if self._state == "CLOSED":
                return True
            if self._state == "OPEN":
                elapsed = self._clock() - self._opened_at
                if elapsed >= self.recovery_timeout_seconds:
                    self._state = "HALF_OPEN"
                    return True
                return False
            # HALF_OPEN 允许放行探测
            return True

    def record_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._state = "CLOSED"

    def record_failure(self) -> bool:
        """记录一次主线路失败；若本次触发状态跃迁至 OPEN 返回 True。"""
        with self._lock:
            self._consecutive_failures += 1
            if self._state == "HALF_OPEN" or self._consecutive_failures >= self.failure_threshold:
                just_opened = self._state != "OPEN"
                self._state = "OPEN"
                self._opened_at = self._clock()
                if just_opened:
                    self.total_opens += 1
                return just_opened
            return False

    def status(self) -> dict[str, Any]:
        with self._lock:
            retry_after = 0.0
            state = self._state
            if state == "OPEN":
                rem = self.recovery_timeout_seconds - (self._clock() - self._opened_at)
                if rem <= 0:
                    state = "HALF_OPEN"
                    retry_after = 0.0
                else:
                    retry_after = round(rem, 1)
            return {
                "state": state,
                "consecutive_failures": self._consecutive_failures,
                "failure_threshold": self.failure_threshold,
                "recovery_timeout_seconds": self.recovery_timeout_seconds,
                "retry_after_seconds": retry_after,
                "total_opens": self.total_opens,
            }


class _ResilientCompletions:
    def __init__(self, parent: "ResilientLLMClient") -> None:
        self._parent = parent

    def create(self, **kwargs: Any) -> Any:
        return self._parent._create_completion(**kwargs)


class _ResilientChat:
    def __init__(self, parent: "ResilientLLMClient") -> None:
        self.completions = _ResilientCompletions(parent)


class _TrackedStream:
    """流式响应代理：只有读出首个有效 chunk 才计入熔断恢复；首字前断流自动重试/切热备，半路断流正确计入熔断失败。"""

    def __init__(
        self,
        parent: "ResilientLLMClient",
        kwargs: dict[str, Any],
        initial_stream: Any,
        from_fallback: bool,
        remaining_primary_retries: int,
    ) -> None:
        self._parent = parent
        self._kwargs = dict(kwargs)
        self._stream = initial_stream
        self._from_fallback = from_fallback
        self._remaining_retries = max(0, int(remaining_primary_retries))
        self._yielded_any = False
        self._success_recorded = False

    def __iter__(self) -> "_TrackedStream":
        return self

    def close(self) -> None:
        close_fn = getattr(self._stream, "close", None)
        if callable(close_fn):
            close_fn()

    def __next__(self) -> Any:
        while True:
            try:
                chunk = next(self._stream)
                if not self._yielded_any:
                    self._yielded_any = True
                return chunk
            except StopIteration:
                # 只有整条流完整无错结束才记主线路健康恢复，防止“吐1字就断流”永远重置失败计数导致熔断失效
                if not self._from_fallback and not self._success_recorded:
                    self._parent.circuit_breaker.record_success()
                    self._success_recorded = True
                raise
            except Exception as exc:
                if is_context_length_error(exc):
                    raise

                retryable = is_retryable_error(exc)
                if self._from_fallback:
                    raise

                # 半路已吐字后断流：不能盲目重放，但必须记入熔断器失败以保护后续请求
                if self._yielded_any:
                    if retryable:
                        self._parent._record_primary_failure(exc)
                    raise

                # 尚未吐出任何 chunk（0 chunk 首字前断流）：可无感重试主线路或直接切热备！
                if retryable and self._remaining_retries > 0:
                    attempt_idx = self._parent.max_retries - self._remaining_retries
                    self._remaining_retries -= 1
                    delay = self._parent._backoff(attempt_idx)
                    with self._parent._stats_lock:
                        self._parent.total_retries += 1
                    self._parent._emit(
                        "llm.retry",
                        {
                            "attempt": attempt_idx + 1,
                            "max_retries": self._parent.max_retries,
                            "delay_seconds": delay,
                            "error": f"stream_init_failed: {exc}",
                        },
                    )
                    if delay > 0:
                        self._parent._sleep(delay)
                    try:
                        self._stream = iter(self._parent.primary_client.chat.completions.create(**self._kwargs))
                        continue
                    except Exception as reopen_exc:
                        exc = reopen_exc
                        retryable = is_retryable_error(exc)

                if retryable or getattr(exc, "status_code", None) in (401, 403):
                    self._parent._record_primary_failure(exc)

                status = getattr(exc, "status_code", None)
                if self._parent.fallback_client is not None and status not in (400, 422):
                    fb_stream = self._parent._call_fallback(
                        self._kwargs, reason=f"stream_primary_failed:{type(exc).__name__}"
                    )
                    self._stream = iter(fb_stream)
                    self._from_fallback = True
                    continue

                raise


class ResilientLLMClient:
    """OpenAI 兼容协议容灾客户端：L1 指数退避重试 + L2 主备模型自动热切与熔断。"""

    def __init__(
        self,
        primary_client: Any,
        primary_model: str,
        fallback_client: Any | None = None,
        fallback_model: str = "",
        max_retries: int = 2,
        base_delay: float = 0.6,
        max_delay: float = 2.0,
        jitter: bool = True,
        circuit_breaker: CircuitBreaker | None = None,
        hooks: HookManager | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.primary_client = primary_client
        self.primary_model = primary_model
        self.fallback_client = fallback_client
        self.fallback_model = fallback_model or primary_model
        self.max_retries = max(0, int(max_retries))
        self.base_delay = max(0.0, float(base_delay))
        self.max_delay = max(self.base_delay, float(max_delay))
        self.jitter = jitter
        self.circuit_breaker = circuit_breaker or CircuitBreaker()
        self._hooks = hooks
        self._sleep = sleep_fn
        self._stats_lock = threading.Lock()
        self.total_retries: int = 0
        self.total_fallbacks: int = 0
        self.chat = _ResilientChat(self)

    def attach_hooks(self, hooks: HookManager | None) -> "ResilientLLMClient":
        self._hooks = hooks
        return self

    def close(self) -> None:
        """独立 Worker 每个任务结束后释放主备 HTTP 客户端。"""
        for client in (self.primary_client, self.fallback_client):
            if client is not None and hasattr(client, 'close'):
                client.close()

    def _emit(self, name: str, payload: dict[str, Any]) -> None:
        if self._hooks is not None:
            self._hooks.emit(
                name=name,
                session_id="llm-resilience",
                user_id="SYSTEM",
                payload=payload,
            )

    def _backoff(self, attempt: int) -> float:
        if self.base_delay <= 0:
            return 0.0
        delay = min(self.max_delay, self.base_delay * (2**attempt))
        if self.jitter:
            delay += random.uniform(0.0, min(0.25, delay * 0.25))
        return round(delay, 3)

    def _call_fallback(self, kwargs: dict[str, Any], reason: str) -> Any:
        assert self.fallback_client is not None
        fb_kwargs = dict(kwargs)
        fb_kwargs["model"] = self.fallback_model
        with self._stats_lock:
            self.total_fallbacks += 1
        self._emit(
            "llm.fallback",
            {
                "reason": reason,
                "primary_model": self.primary_model,
                "fallback_model": self.fallback_model,
            },
        )
        logging.warning(
            "主模型 %s 异常（%s），自动热切至备选模型 %s",
            self.primary_model,
            reason,
            self.fallback_model,
        )
        # 备选线路也支持 1 次瞬时重试
        try:
            return self.fallback_client.chat.completions.create(**fb_kwargs)
        except Exception as exc:
            if is_retryable_error(exc):
                delay = self._backoff(0)
                if delay > 0:
                    self._sleep(delay)
                return self.fallback_client.chat.completions.create(**fb_kwargs)
            raise

    def _record_primary_failure(self, exc: Exception) -> None:
        just_opened = self.circuit_breaker.record_failure()
        if just_opened:
            self._emit(
                "llm.circuit_open",
                {
                    "model": self.primary_model,
                    "error": str(exc),
                    "recovery_timeout_seconds": self.circuit_breaker.recovery_timeout_seconds,
                },
            )

    def _create_completion(self, **kwargs: Any) -> Any:
        is_stream = bool(kwargs.get("stream"))
        # 1. 若主线路处于熔断开启态且配有热备模型，直接切备路（零等待超时！）
        if not self.circuit_breaker.allow_primary():
            if self.fallback_client is not None:
                fb_resp = self._call_fallback(kwargs, reason="circuit_open")
                if is_stream:
                    return _TrackedStream(
                        self, kwargs, iter(fb_resp), from_fallback=True, remaining_primary_retries=0
                    )
                return fb_resp

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = self.primary_client.chat.completions.create(**kwargs)
                if is_stream:
                    return _TrackedStream(
                        self,
                        kwargs,
                        iter(resp),
                        from_fallback=False,
                        remaining_primary_retries=self.max_retries - attempt,
                    )
                self.circuit_breaker.record_success()
                return resp
            except Exception as exc:
                last_exc = exc
                # 上下文超长 400 交由外层 loop 执行紧急硬裁切，不计入主线路熔断也不走盲重试
                if is_context_length_error(exc):
                    raise

                retryable = is_retryable_error(exc)
                if retryable and attempt < self.max_retries:
                    delay = self._backoff(attempt)
                    with self._stats_lock:
                        self.total_retries += 1
                    self._emit(
                        "llm.retry",
                        {
                            "attempt": attempt + 1,
                            "max_retries": self.max_retries,
                            "delay_seconds": delay,
                            "error": str(exc),
                        },
                    )
                    if delay > 0:
                        self._sleep(delay)
                    continue

                # 瞬时错误耗尽重试或遇到鉴权/服务端故障 -> 记入熔断
                if retryable or getattr(exc, "status_code", None) in (401, 403):
                    self._record_primary_failure(exc)
                break

        # 2. 主线路失败后，如有热备模型则无缝切换（非 400 参数错误时）
        assert last_exc is not None
        status = getattr(last_exc, "status_code", None)
        if self.fallback_client is not None and status not in (400, 422):
            fb_resp = self._call_fallback(kwargs, reason=f"primary_failed:{type(last_exc).__name__}")
            if is_stream:
                return _TrackedStream(
                    self, kwargs, iter(fb_resp), from_fallback=True, remaining_primary_retries=0
                )
            return fb_resp

        raise last_exc

    def status(self) -> dict[str, Any]:
        with self._stats_lock:
            retries = self.total_retries
            fallbacks = self.total_fallbacks
        return {
            "primary_model": self.primary_model,
            "fallback_configured": self.fallback_client is not None,
            "fallback_model": self.fallback_model if self.fallback_client is not None else "",
            "total_retries": retries,
            "total_fallbacks": fallbacks,
            "circuit": self.circuit_breaker.status(),
        }
