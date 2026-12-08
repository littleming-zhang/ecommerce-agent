"""agent/llm.py — 模型客户端封装（默认对接 DeepSeek / OpenAI 兼容协议 + 生产容灾热备包装）。"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any, Callable

from dotenv import load_dotenv
from openai import OpenAI

from agent.resilience import ResilientLLMClient
from agent.disclosure import public_model_request


def create_llm_client() -> tuple[Any, str]:
    load_dotenv()
    api_key = os.getenv("LLM_API_KEY", "").strip()
    base_url = os.getenv("LLM_BASE_URL", "https://api.deepseek.com").strip()
    model = os.getenv("LLM_MODEL", "deepseek-chat").strip()
    timeout_s = float(os.getenv("LLM_TIMEOUT_SECONDS", "25") or "25")

    if not api_key or api_key == "your_deepseek_api_key_here":
        raise ValueError(
            "未检测到有效的 LLM_API_KEY。请先复制 .env.example 为 .env 并填入你的 DeepSeek API Key。"
        )

    # 底层 SDK 关闭隐式重试（max_retries=0），由 ResilientLLMClient 统一控制超时、退避、熔断与主备热切
    primary = OpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=timeout_s,
        max_retries=0,
    )

    fallback = None
    fb_model = ""
    fb_key = os.getenv("LLM_FALLBACK_API_KEY", "").strip()
    fb_base = os.getenv(
        "LLM_FALLBACK_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"
    ).strip()
    fb_model_env = os.getenv("LLM_FALLBACK_MODEL", "qwen-plus").strip()
    if fb_key and not fb_key.startswith("your_"):
        fallback = OpenAI(
            api_key=fb_key,
            base_url=fb_base,
            timeout=timeout_s,
            max_retries=0,
        )
        fb_model = fb_model_env

    resilient = ResilientLLMClient(
        primary_client=primary,
        primary_model=model,
        fallback_client=fallback,
        fallback_model=fb_model,
        max_retries=2,
        base_delay=0.6,
        max_delay=2.0,
    )
    return resilient, model


def request_model(
    client: Any,
    request: dict[str, Any],
    *,
    streaming: bool = False,
    on_text_delta: Callable[[str], None] | None = None,
    check_cancelled: Callable[[], None] | None = None,
) -> tuple[Any, Any]:
    """统一同步/流式协议；完整收齐工具参数后返回，异常或取消时关闭流。

    取消策略由调用方注入，本模块只在读取流时调用检查函数。
    """
    request = public_model_request(request)
    if not streaming:
        resp = client.chat.completions.create(**request)
        return resp.choices[0].message, resp
    stream = client.chat.completions.create(
        **request, stream=True, stream_options={"include_usage": True})
    parts: list[str] = []
    calls: dict[int, dict[str, str]] = {}
    usage = None
    try:
        for chunk in stream:
            if check_cancelled is not None:
                check_cancelled()
            if getattr(chunk, "usage", None) is not None:
                usage = chunk
            choices = getattr(chunk, "choices", None) or []
            if not choices:
                continue
            delta = choices[0].delta
            piece = getattr(delta, "content", None)
            if piece:
                parts.append(piece)
                if on_text_delta:
                    on_text_delta(piece)
            for tc in getattr(delta, "tool_calls", None) or []:
                slot = calls.setdefault(int(getattr(tc, "index", 0) or 0),
                                        {"id": "", "name": "", "arguments": ""})
                if getattr(tc, "id", None):
                    slot["id"] += tc.id
                fn = getattr(tc, "function", None)
                if fn is not None:
                    slot["name"] += getattr(fn, "name", None) or ""
                    slot["arguments"] += getattr(fn, "arguments", None) or ""
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            close()
    tool_calls = [SimpleNamespace(
        id=s["id"] or f"call_rebuilt_{i}",
        function=SimpleNamespace(name=s["name"], arguments=s["arguments"] or "{}"))
        for i, s in sorted(calls.items()) if s["name"]]
    return SimpleNamespace(content="".join(parts), tool_calls=tool_calls), usage
