"""工具调用的重复、连续错误和路径震荡规则；状态可由运行检查点保存。"""

from __future__ import annotations

import copy
import json
from typing import Any

from agent.tools import is_write_tool

_SEARCH_SPIN_TOOLS = {"search_products", "search_knowledge_base"}
_MAX_SEARCH_CALLS_PER_TOOL = 2
_MAX_CONSECUTIVE_TOOL_ERRORS = 2


def _parse_args_dict(raw_args: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_args) if raw_args.strip() else {}
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _tool_signature(tool_name: str, raw_args: str) -> str:
    try:
        parsed = json.loads(raw_args) if raw_args.strip() else {}
        norm = json.dumps(parsed, ensure_ascii=False, sort_keys=True)
    except Exception:
        norm = raw_args.strip()
    return f"{tool_name}:{norm}"


def _is_tool_call_failed(result: dict[str, Any]) -> bool:
    if not isinstance(result, dict):
        return True
    return result.get("ok") is False


class LoopGuard:
    """单轮 ReAct 控制面防重复与防震荡守卫（零 LLM 开销，同步与流式共用）。

    覆盖 4 类典型 Agent 失控场景：
    1. 同参连续报错 >=2 次 -> TOOL_RETRY_LIMIT_REACHED 熔断；
    2. 本轮已被 Guardrail DENY / REQUIRE_APPROVAL 的写工具 -> 按 (tool, order_id) 锁死防反复撞墙；
    3. 本轮已成功执行过的同参工具 -> 0ms 去重拦截（DUPLICATE_TOOL_CALL），不重复查库/RAG；
    4. A->B->A->B 路径震荡或同检索工具换词空转超限 -> 立即截停并触发下一步 tool_choice='none' 强制收敛。
    """

    def __init__(self) -> None:
        self.error_streak: dict[str, int] = {}
        self.succeeded_sigs: set[str] = set()
        self.blocked_write_keys: dict[tuple[str, str], str] = {}
        self.call_history: list[str] = []
        self.search_counts: dict[str, int] = {}
        self.duplicate_hits: int = 0
        self.force_converge_reason: str | None = None

    def to_state(self) -> dict[str, Any]:
        return {**self.__dict__, "succeeded_sigs": sorted(self.succeeded_sigs),
                "blocked_write_keys": [[*key, value] for key, value in self.blocked_write_keys.items()]}

    @classmethod
    def from_state(cls, saved: dict[str, Any]) -> LoopGuard:
        guard = cls()
        if saved:
            guard.__dict__.update(copy.deepcopy(saved))
            guard.succeeded_sigs = set(saved.get("succeeded_sigs", []))
            guard.blocked_write_keys = {(a, b): v for a, b, v in saved.get("blocked_write_keys", [])}
        return guard

    def before_call(
        self, tool_name: str, raw_args: str, step: int
    ) -> tuple[dict[str, Any] | None, str | None, dict[str, Any] | None]:
        sig = _tool_signature(tool_name, raw_args)
        args_dict = _parse_args_dict(raw_args)
        order_id = str(args_dict.get("order_id", "")).strip().upper()

        # 1) 同参数连续报错 >=2 次熔断（保留既有契约）
        if self.error_streak.get(sig, 0) >= _MAX_CONSECUTIVE_TOOL_ERRORS:
            return (
                {
                    "ok": False,
                    "status": "TOOL_ERROR",
                    "retryable": False,
                    "decision_code": "TOOL_RETRY_LIMIT_REACHED",
                    "error": f"工具 {tool_name} 相同参数已连续报错 {_MAX_CONSECUTIVE_TOOL_ERRORS} 次，已熔断防止死循环。",
                    "recovery_hint": "请勿重复相同调用，直接向买家说明情况或调用 escalate_to_human 转人工处理。",
                },
                "tool.loop_broken",
                {"step": step, "tool_name": tool_name, "raw_args": raw_args},
            )

        # 2) 本轮已被风控拦截或挂起审批的写工具：同单严禁微调参数反复撞墙
        if is_write_tool(tool_name) and order_id:
            prev_action = self.blocked_write_keys.get((tool_name, order_id))
            if prev_action is not None:
                self.force_converge_reason = f"guardrail_locked:{tool_name}:{order_id}"
                return (
                    {
                        "ok": False,
                        "status": "TOOL_ERROR",
                        "retryable": False,
                        "decision_code": "GUARDRAIL_LOCKED_IN_TURN",
                        "error": f"订单 {order_id} 本轮调用 {tool_name} 已被风控裁决为 {prev_action}，禁止同轮重复尝试。",
                        "recovery_hint": "请停止重试该写操作，直接基于刚才的裁决结果向买家清晰说明原因或后续人工进度。",
                    },
                    "tool.duplicate_blocked",
                    {
                        "step": step,
                        "tool_name": tool_name,
                        "order_id": order_id,
                        "reason": "guardrail_locked",
                        "prev_action": prev_action,
                    },
                )

        # 3) 本轮已成功执行过的完全相同参数调用：0ms 去重拦截，不再浪费 DB / RAG
        if sig in self.succeeded_sigs:
            self.duplicate_hits += 1
            if self.duplicate_hits >= 2:
                self.force_converge_reason = f"repeated_duplicate:{tool_name}"
            return (
                {
                    "ok": True,
                    "status": "DUPLICATE_BLOCKED",
                    "decision_code": "DUPLICATE_TOOL_CALL",
                    "data": {
                        "deduplicated": True,
                        "message": f"本轮已使用相同参数成功调用过 {tool_name}，请勿重复调用，直接基于上文已返回的数据向买家作答。",
                    },
                },
                "tool.duplicate_blocked",
                {
                    "step": step,
                    "tool_name": tool_name,
                    "raw_args": raw_args,
                    "reason": "duplicate_success_call",
                    "duplicate_hits": self.duplicate_hits,
                },
            )

        # 4) 检索工具换词空转检测（单轮同检索工具已执行 >=2 次，第 3 次直接截停收敛）
        if tool_name in _SEARCH_SPIN_TOOLS and self.search_counts.get(tool_name, 0) >= _MAX_SEARCH_CALLS_PER_TOOL:
            self.force_converge_reason = f"search_spin:{tool_name}"
            return (
                {
                    "ok": True,
                    "status": "LOOP_GUARD_CONVERGE",
                    "decision_code": "SEARCH_SPIN_DETECTED",
                    "data": {
                        "stopped": True,
                        "message": f"本轮已调用 {tool_name} 达 {_MAX_SEARCH_CALLS_PER_TOOL} 次，继续换词检索信息增益已趋近于 0。请立即停止检索，基于当前已有资料作答或如实告知暂未查到。",
                    },
                },
                "loop.oscillation_detected",
                {
                    "step": step,
                    "pattern": "search_spin",
                    "tool_name": tool_name,
                    "count": self.search_counts.get(tool_name, 0),
                },
            )

        # 5) A -> B -> A -> B 路径震荡检测（Ping-Pong）
        seq = self.call_history + [tool_name]
        if len(seq) >= 4 and seq[-4] == seq[-2] and seq[-3] == seq[-1] and seq[-4] != seq[-3]:
            self.force_converge_reason = f"ping_pong:{seq[-4]}<->{seq[-3]}"
            return (
                {
                    "ok": True,
                    "status": "LOOP_GUARD_CONVERGE",
                    "decision_code": "PATH_OSCILLATION_DETECTED",
                    "data": {
                        "stopped": True,
                        "message": f"检测到工具路径震荡（{seq[-4]} ↔ {seq[-3]}），请立即停止继续调用工具，基于目前已查到的全部事实直接向买家给出最终结论。",
                    },
                },
                "loop.oscillation_detected",
                {
                    "step": step,
                    "pattern": "ping_pong",
                    "sequence": seq[-4:],
                },
            )

        return None, None, None

    def record_after_call(self, tool_name: str, raw_args: str, result: dict[str, Any]) -> None:
        sig = _tool_signature(tool_name, raw_args)
        self.call_history.append(tool_name)
        if tool_name in _SEARCH_SPIN_TOOLS:
            self.search_counts[tool_name] = self.search_counts.get(tool_name, 0) + 1

        if _is_tool_call_failed(result):
            self.error_streak[sig] = self.error_streak.get(sig, 0) + 1
            return

        self.error_streak.pop(sig, None)
        self.succeeded_sigs.add(sig)

        if is_write_tool(tool_name):
            g_action = str(result.get("guardrail_action", ""))
            if g_action in ("DENY", "REQUIRE_APPROVAL"):
                args_dict = _parse_args_dict(raw_args)
                data = result.get("data") if isinstance(result.get("data"), dict) else {}
                order_id = str(args_dict.get("order_id") or data.get("order_id") or "").strip().upper()
                if order_id:
                    self.blocked_write_keys[(tool_name, order_id)] = g_action
