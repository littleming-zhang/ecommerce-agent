"""agent/loop.py — 纯粹的 Agent 核心运转主流程（同步 + 原生流式双模式 + 生产容灾兜底）。

完整主干：
  0. 拉取并注入本会话尚未消费的异步审批回执 (agent.approval.consume_session_events)
  1. 触发 turn.start Hook，写入买家输入到上下文 (agent.prompts.ConversationContext)
  2. 每步调 LLM 前经 ContextManager.prepare_messages 过 3 级防爆，并支持 400 超窗应急裁切自救
  3. 有工具调用 -> 防死循环守卫 -> 经 Guardrail 链执行 -> 追踪已落库实质结果（防 Step 2 断流丢失单号/卡片）
  4. 若后续步骤断网/宕机：
     - 已有实质工具结果 -> 确定性模板抢救回复（保留真实审批单号/工单号/下单卡片），绝不凭空蒸发；
     - 尚无工具执行且开启 graceful_degradation -> L3 温和降级并自动为售后诉求建 ESC 人工跟进工单。
  5. 无工具调用 -> 触发 turn.end Hook -> 返回最终答复
"""

from __future__ import annotations

import json
import re
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable

from openai import OpenAI

from agent import approval, handoff
from agent.context import ContextManager
from agent.guardrail import GuardrailChain
from agent.hooks import HookManager
from agent.prompts import ConversationContext
from agent.resilience import is_context_length_error
from agent.telemetry import extract_llm_usage
from agent.tools import ToolContext, execute_tool, get_tools_schema
from backend import actions, db

ToolEventCallback = Callable[[int, str, str, str], None]
TextDeltaCallback = Callable[[str], None]
StatusCallback = Callable[[str], None]
CardCallback = Callable[[dict[str, Any]], None]


class TurnCancelledError(RuntimeError):
    """本轮流式生成在未执行实质写库前被买家新消息抢占合并（正常取消，非故障）。"""


def _check_cancelled(
    cancel_event: threading.Event | None,
    executed_highlights: list[str],
) -> None:
    """若收到抢占取消信号且本轮尚未产生真实写库/审批/卡片副作用，则立刻中止生成。"""
    if cancel_event is not None and cancel_event.is_set() and not executed_highlights:
        raise TurnCancelledError("本轮已被买家新消息抢占合并")

_TOOL_STATUS_LABELS: dict[str, str] = {
    "search_products": "正在检索店铺商品（Hybrid RAG）…",
    "list_my_orders": "正在查询您的历史订单…",
    "get_order_detail": "正在核实订单与实时物流…",
    "check_return_eligibility": "正在调用规则引擎核算售后资格与金额…",
    "check_price_protection": "正在核算 7 天价保差价…",
    "check_address_modifiable": "正在检查订单是否支持改址…",
    "modify_shipping_address": "正在更新订单收货地址…",
    "execute_refund": "正在通过风控安检并处理退款申请…",
    "issue_apology_coupon": "正在核验安抚券额度…",
    "prepare_order_draft": "正在校验库存并生成订单确认卡片…",
    "escalate_to_human": "正在为您建立人工专员交接工单…",
}

_ORDER_ID_RE = re.compile(r"\bORD-[A-Za-z0-9]+\b", re.IGNORECASE)
_AFTERSALES_HINT_RE = re.compile(
    r"退货|退款|价保|差价|物流|破损|丢件|滞留|改地址|投诉|人工|故障|坏了|质保|维修|取消订单"
)
_WRITE_HIGHLIGHT_TOOLS = {
    "modify_shipping_address",
    "execute_refund",
    "issue_apology_coupon",
    "prepare_order_draft",
    "escalate_to_human",
}


def _collect_executed_highlight(tool_name: str, result: dict[str, Any]) -> str | None:
    """记录本轮已经真实发生副作用或生成交互卡片的结果，供后续 LLM 步骤宕机时确定性抢救。"""
    if tool_name not in _WRITE_HIGHLIGHT_TOOLS or not isinstance(result, dict):
        return None
    data = result.get("data")
    if not isinstance(data, dict):
        return None
    msg = str(data.get("message", "")).strip()
    if not msg:
        return None
    if (
        data.get("executed") is True
        or data.get("status") in ("PENDING_APPROVAL", "PENDING_USER_CONFIRM")
        or isinstance(data.get("order_card"), dict)
    ):
        return msg
    return None


def _build_executed_facts_rescue_reply(highlights: list[str]) -> str:
    """当 Step 1 已落库/建审批/出卡片，但 Step 2 模型总结断网时，用确定性模板保住全部业务事实。"""
    lines = [
        "系统刚才遇到短暂网络波动，但以下为您办理的业务操作已真实生效，请放心核对："
    ]
    for idx, item in enumerate(highlights, start=1):
        lines.append(f"{idx}. {item}")
    lines.append("如还有其他问题，您可以随时继续发送消息咨询。")
    return "\n".join(lines)


def _build_l3_degraded_reply(user_input: str, tool_ctx: ToolContext) -> tuple[str, str | None]:
    """L3 全模型不可用兜底：为售后/订单诉求自动建立人工跟进工单，返回温和可行动话术。"""
    order_match = _ORDER_ID_RE.search(user_input)
    candidate_oid = order_match.group(0).upper() if order_match else None
    needs_ticket = bool(candidate_oid or _AFTERSALES_HINT_RE.search(user_input))

    ticket_id: str | None = None
    if needs_ticket:
        # IDOR 安全校验：只有确认属于当前买家的订单号才绑定到工单，否则 order_id=None
        verified_oid: str | None = None
        if candidate_oid:
            owned = db.get_order_detail(
                candidate_oid, user_id=tool_ctx.user_id, db_path=tool_ctx.db_path
            )
            if owned is not None:
                verified_oid = candidate_oid
        try:
            esc = actions.escalate_to_human(
                user_id=tool_ctx.user_id,
                order_id=verified_oid,
                summary=f"[系统L3自动兜底建单] 模型线路临时繁忙，买家原诉求：{user_input[:200]}",
                suggested_plan="人工专员优先回访核实并跟进处理",
                db_path=tool_ctx.db_path,
            )
            if esc.get("executed") and esc.get("ticket_id"):
                ticket_id = str(esc["ticket_id"])
        except Exception:
            ticket_id = None

    if ticket_id:
        reply = (
            "抱歉，当前智能客服线路临时繁忙，为避免耽误您处理，我已自动为您登记人工专员优先跟进。\n"
            f"1. 人工跟进工单号：{ticket_id}\n"
            "2. 已同步记录您刚才的留言内容，人工专员将尽快为您核实处理；您也可以稍后重新发送消息。"
        )
        return reply, ticket_id

    reply = (
        "抱歉，当前智能客服线路临时繁忙，暂时无法立即生成回复。\n"
        "1. 建议您等待几秒后重新发送消息。\n"
        "2. 如涉及紧急订单售后，可直接回复您的订单号（如 ORD-xxxx）及诉求，系统将自动为您登记人工优先工单。"
    )
    return reply, None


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


def run_agent_turn(
    client: OpenAI,
    model: str,
    context: ConversationContext,
    tool_ctx: ToolContext,
    user_input: str,
    max_steps: int = 6,
    on_tool_event: ToolEventCallback | None = None,
    guardrail_chain: GuardrailChain | None = None,
    hooks: HookManager | None = None,
    context_manager: ContextManager | None = None,
    graceful_degradation: bool = False,
    cancel_event: threading.Event | None = None,
) -> str:
    """执行一次完整的 Agent 同步单轮交互（CLI / Eval / 单元测试使用）。"""
    ctx_mgr = context_manager or ContextManager()

    def _emit(event_name: str, payload: dict[str, Any]) -> None:
        if hooks is not None:
            hooks.emit(
                name=event_name,
                session_id=tool_ctx.session_id,
                user_id=tool_ctx.user_id,
                payload=payload,
            )

    for evt in approval.consume_session_events(
        session_id=tool_ctx.session_id,
        user_id=tool_ctx.user_id,
        db_path=tool_ctx.db_path,
    ):
        context.add_system_event(evt["message"])

    _emit("turn.start", {"user_input": user_input})
    context.add_user_message(user_input)

    executed_highlights: list[str] = []
    tool_error_streak: dict[str, int] = {}
    step = 0

    try:
        for step in range(1, max_steps + 1):
            messages = ctx_mgr.prepare_messages(
                context=context,
                user_id=tool_ctx.user_id,
                session_id=tool_ctx.session_id,
                db_path=tool_ctx.db_path,
                client=client,
                model=model,
                hooks=hooks,
                record_lesson_hit=(step == 1),
            )
            _emit(
                "llm.before",
                {
                    "step": step,
                    "message_count": len(messages),
                    "context_stats": context.last_context_stats,
                },
            )

            t0 = time.perf_counter()
            try:
                resp: Any = client.chat.completions.create(
                    model=model,
                    messages=messages,
                    tools=get_tools_schema(),
                    tool_choice="auto",
                    temperature=0.2,
                )
            except Exception as exc:
                if is_context_length_error(exc):
                    minimal = ctx_mgr.build_emergency_minimal_messages(
                        context=context, user_id=tool_ctx.user_id, db_path=tool_ctx.db_path
                    )
                    _emit(
                        "context.overflow_recovered",
                        {"step": step, "original_messages": len(messages), "minimal_messages": len(minimal)},
                    )
                    resp = client.chat.completions.create(
                        model=model,
                        messages=minimal,
                        tools=get_tools_schema(),
                        tool_choice="auto",
                        temperature=0.2,
                    )
                else:
                    raise
            latency_ms = int((time.perf_counter() - t0) * 1000)

            msg = resp.choices[0].message
            usage = extract_llm_usage(resp, latency_ms)
            if usage.get("prompt_tokens"):
                context.last_prompt_tokens = int(usage["prompt_tokens"])
            _emit(
                "llm.after",
                {
                    "step": step,
                    "usage": usage,
                    "has_tool_calls": bool(msg.tool_calls),
                },
            )

            context.add_assistant_message(msg)

            if not msg.tool_calls:
                raw_reply = msg.content or ""
                final_reply, out_violations = handoff.sanitize_outbound_reply(raw_reply)
                if out_violations:
                    # 运行时出站护栏生效：用脱敏后的安全文本覆盖上下文记录并发出告警事件
                    if context.to_messages() and context.to_messages()[-1].get("role") == "assistant":
                        context.to_messages()[-1]["content"] = final_reply
                    _emit(
                        "guardrail.output_sanitized",
                        {"step": step, "violations": out_violations},
                    )
                _emit(
                    "turn.end",
                    {
                        "reply": final_reply,
                        "steps_used": step,
                        "exceeded_max_steps": False,
                    },
                )
                return final_reply

            for tc in msg.tool_calls:
                _check_cancelled(cancel_event, executed_highlights)
                raw_args = tc.function.arguments or "{}"
                sig = _tool_signature(tc.function.name, raw_args)
                _emit(
                    "tool.before",
                    {
                        "step": step,
                        "tool_name": tc.function.name,
                        "raw_args": raw_args,
                    },
                )

                if tool_error_streak.get(sig, 0) >= 2:
                    result = {
                        "ok": False,
                        "status": "TOOL_ERROR",
                        "retryable": False,
                        "decision_code": "TOOL_RETRY_LIMIT_REACHED",
                        "error": f"工具 {tc.function.name} 相同参数已连续报错 2 次，已熔断防止死循环。",
                        "recovery_hint": "请勿重复相同调用，直接向买家说明情况或调用 escalate_to_human 转人工处理。",
                    }
                    _emit(
                        "tool.loop_broken",
                        {"step": step, "tool_name": tc.function.name, "raw_args": raw_args},
                    )
                else:
                    result = execute_tool(
                        tc.function.name,
                        raw_args,
                        tool_ctx,
                        guardrail_chain=guardrail_chain,
                    )
                    if _is_tool_call_failed(result):
                        tool_error_streak[sig] = tool_error_streak.get(sig, 0) + 1
                    else:
                        tool_error_streak.pop(sig, None)

                result_json = context.add_tool_result(tc.id, result)
                hl = _collect_executed_highlight(tc.function.name, result)
                if hl:
                    executed_highlights.append(hl)

                _emit(
                    "tool.after",
                    {
                        "step": step,
                        "tool_name": tc.function.name,
                        "raw_args": raw_args,
                        "risk_level": result.get("risk_level"),
                        "guardrail_action": result.get("guardrail_action"),
                        "result": result,
                    },
                )
                if on_tool_event:
                    on_tool_event(step, tc.function.name, raw_args, result_json)

        fallback_reply = "抱歉，处理步骤超出上限，建议转人工客服为您跟进。"
        _emit(
            "turn.end",
            {
                "reply": fallback_reply,
                "steps_used": max_steps,
                "exceeded_max_steps": True,
            },
        )
        return fallback_reply
    except Exception as exc:
        _emit("loop.error", {"step": step, "error": str(exc)})
        # 1) 若本轮前置步骤已真实产生写操作/审批单/下单卡片 -> 绝不丢单，立即确定性模板抢救！
        if executed_highlights:
            rescue = _build_executed_facts_rescue_reply(executed_highlights)
            context.add_assistant_message(SimpleNamespace(content=rescue, tool_calls=[]))
            _emit(
                "turn.degraded",
                {
                    "mode": "executed_facts_rescue",
                    "step": step,
                    "highlights_count": len(executed_highlights),
                    "error": str(exc),
                },
            )
            _emit(
                "turn.end",
                {"reply": rescue, "steps_used": step, "exceeded_max_steps": False, "degraded": True},
            )
            return rescue
        # 2) 若开启 L3 全模型不可用降级 -> 自动留痕建人工工单并返回温和回复
        if graceful_degradation:
            degraded_reply, ticket_id = _build_l3_degraded_reply(user_input, tool_ctx)
            context.add_assistant_message(SimpleNamespace(content=degraded_reply, tool_calls=[]))
            _emit(
                "turn.degraded",
                {
                    "mode": "l3_offline_fallback",
                    "step": step,
                    "ticket_id": ticket_id,
                    "error": str(exc),
                },
            )
            _emit(
                "turn.end",
                {
                    "reply": degraded_reply,
                    "steps_used": step,
                    "exceeded_max_steps": False,
                    "degraded": True,
                },
            )
            return degraded_reply
        raise


def run_agent_turn_stream(
    client: OpenAI,
    model: str,
    context: ConversationContext,
    tool_ctx: ToolContext,
    user_input: str,
    max_steps: int = 6,
    on_text_delta: TextDeltaCallback | None = None,
    on_status: StatusCallback | None = None,
    on_card: CardCallback | None = None,
    on_tool_event: ToolEventCallback | None = None,
    guardrail_chain: GuardrailChain | None = None,
    hooks: HookManager | None = None,
    context_manager: ContextManager | None = None,
    graceful_degradation: bool = False,
    cancel_event: threading.Event | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """原生流式 Agent 单轮主流程：实时逐字推送 + 工具进度 + 下单卡片 + 断流/宕机抢救。"""
    ctx_mgr = context_manager or ContextManager()

    def _emit(event_name: str, payload: dict[str, Any]) -> None:
        if hooks is not None:
            hooks.emit(
                name=event_name,
                session_id=tool_ctx.session_id,
                user_id=tool_ctx.user_id,
                payload=payload,
            )

    for evt in approval.consume_session_events(
        session_id=tool_ctx.session_id,
        user_id=tool_ctx.user_id,
        db_path=tool_ctx.db_path,
    ):
        context.add_system_event(evt["message"])

    _emit("turn.start", {"user_input": user_input})
    context.add_user_message(user_input)

    latest_card: dict[str, Any] | None = None
    executed_highlights: list[str] = []
    tool_error_streak: dict[str, int] = {}
    emitted_any_text = False
    step = 0

    try:
        for step in range(1, max_steps + 1):
            _check_cancelled(cancel_event, executed_highlights)
            messages = ctx_mgr.prepare_messages(
                context=context,
                user_id=tool_ctx.user_id,
                session_id=tool_ctx.session_id,
                db_path=tool_ctx.db_path,
                client=client,
                model=model,
                hooks=hooks,
                on_status=on_status,
                record_lesson_hit=(step == 1),
            )
            _check_cancelled(cancel_event, executed_highlights)
            _emit(
                "llm.before",
                {
                    "step": step,
                    "message_count": len(messages),
                    "context_stats": context.last_context_stats,
                },
            )

            t0 = time.perf_counter()
            try:
                stream = client.chat.completions.create(
                    model=model,
                    messages=messages,
                    tools=get_tools_schema(),
                    tool_choice="auto",
                    temperature=0.2,
                    stream=True,
                    stream_options={"include_usage": True},
                )
            except Exception as exc:
                if is_context_length_error(exc):
                    minimal = ctx_mgr.build_emergency_minimal_messages(
                        context=context, user_id=tool_ctx.user_id, db_path=tool_ctx.db_path
                    )
                    if on_status:
                        on_status("上下文较长，正在自动精简历史重试…")
                    _emit(
                        "context.overflow_recovered",
                        {"step": step, "original_messages": len(messages), "minimal_messages": len(minimal)},
                    )
                    stream = client.chat.completions.create(
                        model=model,
                        messages=minimal,
                        tools=get_tools_schema(),
                        tool_choice="auto",
                        temperature=0.2,
                        stream=True,
                        stream_options={"include_usage": True},
                    )
                else:
                    raise

            content_parts: list[str] = []
            tool_acc: dict[int, dict[str, str]] = {}
            usage_holder: Any = None

            for chunk in stream:
                _check_cancelled(cancel_event, executed_highlights)
                if getattr(chunk, "usage", None) is not None:
                    usage_holder = chunk
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                delta = choices[0].delta

                piece = getattr(delta, "content", None)
                if piece:
                    emitted_any_text = True
                    content_parts.append(piece)
                    if on_text_delta:
                        on_text_delta(piece)

                delta_tcs = getattr(delta, "tool_calls", None) or []
                for tc in delta_tcs:
                    idx = int(getattr(tc, "index", 0) or 0)
                    slot = tool_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if getattr(tc, "id", None):
                        slot["id"] += tc.id
                    fn = getattr(tc, "function", None)
                    if fn is not None:
                        if getattr(fn, "name", None):
                            slot["name"] += fn.name
                        if getattr(fn, "arguments", None):
                            slot["arguments"] += fn.arguments

            latency_ms = int((time.perf_counter() - t0) * 1000)

            rebuilt_tool_calls = [
                SimpleNamespace(
                    id=slot["id"] or f"call_{step}_{idx}",
                    function=SimpleNamespace(name=slot["name"], arguments=slot["arguments"] or "{}"),
                )
                for idx, slot in sorted(tool_acc.items())
                if slot["name"]
            ]
            msg = SimpleNamespace(
                content="".join(content_parts),
                tool_calls=rebuilt_tool_calls,
            )

            usage = extract_llm_usage(usage_holder, latency_ms)
            if usage.get("prompt_tokens"):
                context.last_prompt_tokens = int(usage["prompt_tokens"])
            _emit(
                "llm.after",
                {
                    "step": step,
                    "usage": usage,
                    "has_tool_calls": bool(msg.tool_calls),
                },
            )

            context.add_assistant_message(msg)

            if not msg.tool_calls:
                raw_reply = msg.content or ""
                final_reply, out_violations = handoff.sanitize_outbound_reply(raw_reply)
                if out_violations:
                    # 运行时出站护栏生效：用脱敏后的安全文本覆盖上下文记录并发出告警事件
                    if context.to_messages() and context.to_messages()[-1].get("role") == "assistant":
                        context.to_messages()[-1]["content"] = final_reply
                    _emit(
                        "guardrail.output_sanitized",
                        {"step": step, "violations": out_violations},
                    )
                _emit(
                    "turn.end",
                    {
                        "reply": final_reply,
                        "steps_used": step,
                        "exceeded_max_steps": False,
                    },
                )
                return final_reply, latest_card

            for tc in msg.tool_calls:
                _check_cancelled(cancel_event, executed_highlights)
                raw_args = tc.function.arguments or "{}"
                sig = _tool_signature(tc.function.name, raw_args)
                if on_status:
                    on_status(_TOOL_STATUS_LABELS.get(tc.function.name, f"正在调用 {tc.function.name}…"))

                _emit(
                    "tool.before",
                    {
                        "step": step,
                        "tool_name": tc.function.name,
                        "raw_args": raw_args,
                    },
                )

                if tool_error_streak.get(sig, 0) >= 2:
                    result = {
                        "ok": False,
                        "status": "TOOL_ERROR",
                        "retryable": False,
                        "decision_code": "TOOL_RETRY_LIMIT_REACHED",
                        "error": f"工具 {tc.function.name} 相同参数已连续报错 2 次，已熔断防止死循环。",
                        "recovery_hint": "请勿重复相同调用，直接向买家说明情况或调用 escalate_to_human 转人工处理。",
                    }
                    _emit(
                        "tool.loop_broken",
                        {"step": step, "tool_name": tc.function.name, "raw_args": raw_args},
                    )
                else:
                    result = execute_tool(
                        tc.function.name,
                        raw_args,
                        tool_ctx,
                        guardrail_chain=guardrail_chain,
                    )
                    if _is_tool_call_failed(result):
                        tool_error_streak[sig] = tool_error_streak.get(sig, 0) + 1
                    else:
                        tool_error_streak.pop(sig, None)

                result_json = context.add_tool_result(tc.id, result)
                hl = _collect_executed_highlight(tc.function.name, result)
                if hl:
                    executed_highlights.append(hl)

                data = result.get("data") if isinstance(result, dict) else None
                if isinstance(data, dict) and isinstance(data.get("order_card"), dict):
                    latest_card = data["order_card"]
                    if on_card:
                        on_card(latest_card)

                _emit(
                    "tool.after",
                    {
                        "step": step,
                        "tool_name": tc.function.name,
                        "raw_args": raw_args,
                        "risk_level": result.get("risk_level"),
                        "guardrail_action": result.get("guardrail_action"),
                        "result": result,
                    },
                )
                if on_tool_event:
                    on_tool_event(step, tc.function.name, raw_args, result_json)

        fallback_reply = "抱歉，处理步骤超出上限，建议转人工客服为您跟进。"
        if on_text_delta:
            on_text_delta(fallback_reply)
        _emit(
            "turn.end",
            {
                "reply": fallback_reply,
                "steps_used": max_steps,
                "exceeded_max_steps": True,
            },
        )
        return fallback_reply, latest_card
    except TurnCancelledError:
        _emit("turn.cancelled", {"step": step, "emitted_any_text": emitted_any_text})
        raise
    except Exception as exc:
        _emit("loop.error", {"step": step, "error": str(exc), "emitted_any_text": emitted_any_text})
        # 1) 若前置步骤已落库写操作/审批/卡片，且尚未吐出残缺文字 -> 确定性模板抢救推送并落库！
        if executed_highlights and not emitted_any_text:
            rescue = _build_executed_facts_rescue_reply(executed_highlights)
            if on_text_delta:
                on_text_delta(rescue)
            context.add_assistant_message(SimpleNamespace(content=rescue, tool_calls=[]))
            _emit(
                "turn.degraded",
                {
                    "mode": "executed_facts_rescue",
                    "step": step,
                    "highlights_count": len(executed_highlights),
                    "error": str(exc),
                },
            )
            _emit(
                "turn.end",
                {"reply": rescue, "steps_used": step, "exceeded_max_steps": False, "degraded": True},
            )
            return rescue, latest_card
        # 2) 若开启 L3 全模型宕机降级且尚未吐字 -> 自动登记人工工单并推送温和回复
        if graceful_degradation and not emitted_any_text:
            degraded_reply, ticket_id = _build_l3_degraded_reply(user_input, tool_ctx)
            if on_text_delta:
                on_text_delta(degraded_reply)
            context.add_assistant_message(SimpleNamespace(content=degraded_reply, tool_calls=[]))
            _emit(
                "turn.degraded",
                {
                    "mode": "l3_offline_fallback",
                    "step": step,
                    "ticket_id": ticket_id,
                    "error": str(exc),
                },
            )
            _emit(
                "turn.end",
                {
                    "reply": degraded_reply,
                    "steps_used": step,
                    "exceeded_max_steps": False,
                    "degraded": True,
                },
            )
            return degraded_reply, latest_card
        raise
