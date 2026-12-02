"""agent/llm.py — 模型客户端封装（默认对接 DeepSeek / OpenAI 兼容协议 + 生产容灾热备包装）。"""

from __future__ import annotations

import os
from typing import Any

from dotenv import load_dotenv
from openai import OpenAI

from agent.resilience import ResilientLLMClient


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
