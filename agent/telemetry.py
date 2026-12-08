"""agent/telemetry.py — Token/Cache/成本计量与 Trajectory JSONL 轨迹落盘插件（F-006）。

以纯 Hook 插件形式挂载到 HookManager，对 agent/loop.py 零侵入：
- 自动计量每次 LLM 调用的 prompt_tokens、completion_tokens、cache_hit_tokens、latency_ms 与人民币费用；
- 每轮对话结束时（turn.end），向 JSONL 文件追加一条完整的结构化 TrajectoryRecord，
  供 F-007 自动化 Eval 归因与 F-008 商家后台成本看板直接消费。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from agent.hooks import HookEvent, HookManager

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TRAJECTORY_PATH = PROJECT_ROOT / "data" / "trajectories.jsonl"

# DeepSeek-V3/Chat 参考定价（人民币 / 百万 Token）
PRICE_CACHE_HIT_PER_1M = 0.5
PRICE_CACHE_MISS_PER_1M = 2.0
PRICE_OUTPUT_PER_1M = 8.0


def extract_llm_usage(resp: Any, latency_ms: int) -> dict[str, Any]:
    """从 OpenAI / DeepSeek 响应对象提取 Token、KV Cache 命中与预估人民币费用。"""
    raw_usage = getattr(resp, "usage", None)
    if not raw_usage:
        return {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cache_hit_tokens": 0,
            "latency_ms": latency_ms,
            "cost_cny": 0.0,
        }

    prompt_tokens = int(getattr(raw_usage, "prompt_tokens", 0) or 0)
    completion_tokens = int(getattr(raw_usage, "completion_tokens", 0) or 0)

    # DeepSeek 字段：prompt_cache_hit_tokens；OpenAI 字段：prompt_tokens_details.cached_tokens
    cache_hit = int(getattr(raw_usage, "prompt_cache_hit_tokens", 0) or 0)
    if cache_hit == 0:
        details = getattr(raw_usage, "prompt_tokens_details", None)
        if details is not None:
            cache_hit = int(getattr(details, "cached_tokens", 0) or 0)

    cache_miss = max(0, prompt_tokens - cache_hit)
    cost_cny = (
        (cache_hit / 1_000_000) * PRICE_CACHE_HIT_PER_1M
        + (cache_miss / 1_000_000) * PRICE_CACHE_MISS_PER_1M
        + (completion_tokens / 1_000_000) * PRICE_OUTPUT_PER_1M
    )

    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cache_hit_tokens": cache_hit,
        "latency_ms": latency_ms,
        "cost_cny": round(cost_cny, 6),
    }


class TrajectoryRecorder:
    """订阅生命周期事件的轨迹与成本记录插件（线程安全，按 session_id+user_id 缓冲单轮状态）。"""

    def __init__(self, trajectory_path: Path = DEFAULT_TRAJECTORY_PATH, write_lock=None) -> None:
        self.trajectory_path = trajectory_path
        self._lock = threading.Lock()
        self._write_lock = write_lock or threading.Lock()
        self._active_turns: dict[tuple[str, str], dict[str, Any]] = {}
        self._turn_counters: dict[tuple[str, str], int] = {}
        self.last_record: dict[str, Any] | None = None

    def attach(self, hooks: HookManager) -> "TrajectoryRecorder":
        hooks.on("turn.start", self._on_turn_start)
        hooks.on("llm.after", self._on_llm_after)
        hooks.on("tool.after", self._on_tool_after)
        hooks.on("loop.error", self._on_loop_error)
        hooks.on("turn.end", self._on_turn_end)
        return self

    def _key(self, event: HookEvent) -> tuple[str, str]:
        return (event.session_id, event.user_id)

    def _on_turn_start(self, event: HookEvent) -> None:
        key = self._key(event)
        with self._lock:
            turn_idx = self._turn_counters.get(key, 0) + 1
            self._turn_counters[key] = turn_idx
            self._active_turns[key] = {
                "timestamp": event.timestamp,
                "session_id": event.session_id,
                "user_id": event.user_id,
                "turn_index": turn_idx,
                "user_input": event.payload.get("user_input", ""),
                "steps": [],
                "guardrail_events": [],
                "errors": [],
                "final_reply": "",
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cache_hit_tokens": 0,
                "latency_ms": 0,
                "cost_cny": 0.0,
            }

    def _on_llm_after(self, event: HookEvent) -> None:
        key = self._key(event)
        usage = event.payload.get("usage") or {}
        with self._lock:
            buf = self._active_turns.get(key)
            if not buf:
                return
            buf["prompt_tokens"] += int(usage.get("prompt_tokens", 0))
            buf["completion_tokens"] += int(usage.get("completion_tokens", 0))
            buf["cache_hit_tokens"] += int(usage.get("cache_hit_tokens", 0))
            buf["latency_ms"] += int(usage.get("latency_ms", 0))
            buf["cost_cny"] = round(buf["cost_cny"] + float(usage.get("cost_cny", 0.0)), 6)
            buf["steps"].append(
                {
                    "type": "llm",
                    "step": event.payload.get("step"),
                    "has_tool_calls": bool(event.payload.get("has_tool_calls")),
                    "usage": usage,
                }
            )

    def _on_tool_after(self, event: HookEvent) -> None:
        key = self._key(event)
        with self._lock:
            buf = self._active_turns.get(key)
            if not buf:
                return
            tool_name = event.payload.get("tool_name")
            guardrail_action = event.payload.get("guardrail_action")
            result = event.payload.get("result") or {}
            buf["steps"].append(
                {
                    "type": "tool",
                    "step": event.payload.get("step"),
                    "tool_name": tool_name,
                    "raw_args": event.payload.get("raw_args", "{}"),
                    "risk_level": event.payload.get("risk_level"),
                    "guardrail_action": guardrail_action,
                    "ok": bool(result.get("ok")),
                    "data": result.get("data"),
                }
            )
            if guardrail_action in ("DENY", "REQUIRE_APPROVAL"):
                data = result.get("data") or {}
                buf["guardrail_events"].append(
                    {
                        "step": event.payload.get("step"),
                        "tool_name": tool_name,
                        "action": guardrail_action,
                        "decision_code": data.get("decision_code"),
                        "rule_code": data.get("rule_code"),
                        "approval_id": data.get("approval_id"),
                        "computed_amount": data.get("computed_amount", 0.0),
                    }
                )

    def _on_loop_error(self, event: HookEvent) -> None:
        key = self._key(event)
        with self._lock:
            buf = self._active_turns.get(key)
            if not buf:
                return
            buf["errors"].append(
                {
                    "step": event.payload.get("step"),
                    "error": event.payload.get("error", ""),
                }
            )

    def _on_turn_end(self, event: HookEvent) -> None:
        key = self._key(event)
        with self._lock:
            buf = self._active_turns.pop(key, None)
            if not buf:
                return
            buf["final_reply"] = event.payload.get("reply", "")
            buf["exceeded_max_steps"] = bool(event.payload.get("exceeded_max_steps", False))
            prompt_t = buf["prompt_tokens"]
            buf["cache_hit_rate"] = (
                round(buf["cache_hit_tokens"] / prompt_t, 4) if prompt_t > 0 else 0.0
            )

            self.trajectory_path.parent.mkdir(parents=True, exist_ok=True)
            with self._write_lock:
                with self.trajectory_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(buf, ensure_ascii=False) + "\n")
            self.last_record = buf


def read_trajectories(
    trajectory_path: Path = DEFAULT_TRAJECTORY_PATH,
    user_id: str | None = None,
    session_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """读取已落盘的 Trajectory JSONL 记录（供评测归因或后台面板查看）。"""
    if not trajectory_path.exists():
        return []
    records: list[dict[str, Any]] = []
    with trajectory_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            text = line.strip()
            if not text:
                continue
            item = json.loads(text)
            if user_id and item.get("user_id") != user_id:
                continue
            if session_id and item.get("session_id") != session_id:
                continue
            records.append(item)
    return records[-limit:] if limit > 0 else records
