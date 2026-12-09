"""Agent 主流程：准备上下文、请求模型、执行工具、回填结果和完成轮次。

入口检查、循环保护规则、模型协议解析和输出过滤由各自模块实现。
检查点边界、取消时机与异常降级分支保留在这里，便于阅读完整流转。
"""

from __future__ import annotations

import copy
import threading
import time
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from typing import Any, Callable

from openai import OpenAI

from agent import memory
from agent.disclosure import POLICY_VERSION, public_card, public_model_request
from agent.checkpoint import CheckpointError, CheckpointStore
from agent.context import ContextManager
from agent.fallback import (
    build_executed_facts_reply,
    build_offline_fallback_reply,
    collect_executed_highlight,
)
from agent.guardrail import GuardrailChain
from agent.hooks import HookManager
from agent.llm import request_model
from agent.loop_guard import LoopGuard
from agent.output_guard import CheckedTextStream, sanitize_outbound_reply
from agent.preflight import get_privacy_refusal, prefetch_read_context
from agent.prompts import ConversationContext
from agent.resilience import is_context_length_error
from agent.runtime import RunRuntime, TurnCancelledError, check_cancelled
from agent.telemetry import extract_llm_usage
from agent.tools import (
    ToolContext, execute_tool, get_tool_status_label, get_tools_schema, recover_tool,
)

ToolEventCallback = Callable[[int, str, str, str], None]
TextDeltaCallback = Callable[[str], None]
StatusCallback = Callable[[str], None]
CardCallback = Callable[[dict[str, Any]], None]


def run_agent_turn(
    client: OpenAI, model: str, context: ConversationContext, tool_ctx: ToolContext,
    user_input: str, max_steps: int = 6, on_tool_event: ToolEventCallback | None = None,
    guardrail_chain: GuardrailChain | None = None, hooks: HookManager | None = None,
    context_manager: ContextManager | None = None, graceful_degradation: bool = False,
    cancel_event: threading.Event | None = None, run_id: str | None = None,
    resume: bool = False, checkpoint_store: CheckpointStore | None = None,
    turn_timeout_seconds: float | None = 45.0,
) -> str:
    """同步入口；与流式入口共用检查点、工具执行和恢复流程。"""
    return _run_turn(**locals(), streaming=False)[0]


def run_agent_turn_stream(
    client: OpenAI, model: str, context: ConversationContext, tool_ctx: ToolContext,
    user_input: str, max_steps: int = 6, on_text_delta: TextDeltaCallback | None = None,
    on_status: StatusCallback | None = None, on_card: CardCallback | None = None,
    on_tool_event: ToolEventCallback | None = None,
    guardrail_chain: GuardrailChain | None = None, hooks: HookManager | None = None,
    context_manager: ContextManager | None = None, graceful_degradation: bool = False,
    cancel_event: threading.Event | None = None, run_id: str | None = None,
    resume: bool = False, checkpoint_store: CheckpointStore | None = None,
    turn_timeout_seconds: float | None = 45.0,
) -> tuple[str, dict[str, Any] | None]:
    """流式入口；未完成的流式文本是临时展示，完成结果先持久化再发 done。"""
    return _run_turn(**locals(), streaming=True)


def _run_turn(
    client: Any, model: str, context: ConversationContext, tool_ctx: ToolContext,
    user_input: str, max_steps: int, on_tool_event: Any, guardrail_chain: Any,
    hooks: Any, context_manager: Any, graceful_degradation: bool, cancel_event: Any,
    run_id: str | None, resume: bool, checkpoint_store: Any, streaming: bool,
    on_text_delta: Any = None, on_status: Any = None, on_card: Any = None,
    turn_timeout_seconds: float | None = 45.0,
) -> tuple[str, dict[str, Any] | None]:
    with RunRuntime(context, tool_ctx, model, user_input, max_steps, run_id,
                    resume, checkpoint_store) as runtime:
        return _run_loop(runtime, client, context, tool_ctx, on_tool_event,
                         guardrail_chain, hooks, context_manager, graceful_degradation,
                         cancel_event, streaming, on_text_delta, on_status, on_card,
                         turn_timeout_seconds)


def _run_loop(runtime: RunRuntime, client: Any, context: ConversationContext,
              tool_ctx: ToolContext, on_tool_event: Any, guardrail_chain: Any,
              hooks: Any, context_manager: Any, graceful_degradation: bool,
              cancel_event: Any, streaming: bool, on_text_delta: Any,
              on_status: Any, on_card: Any,
              turn_timeout_seconds: float | None = 45.0) -> tuple[str, dict[str, Any] | None]:
    """读取恢复位置后，显式编排模型、工具和异常处理，不实现具体业务规则。"""
    ctx_mgr = context_manager or ContextManager()
    saved = runtime.initial
    payload = saved["payload"]
    model, user_input, max_steps = saved["model"], saved["user_input"], saved["max_steps"]
    loop_guard = LoopGuard.from_state(payload.get("guard", {}))
    highlights = list(payload.get("highlights", []))
    ensure_active = partial(check_cancelled, cancel_event, highlights)
    latest_card = payload.get("card")
    step = runtime.start_step
    emitted_any_text = False
    empty_reply_retries = 0
    turn_started = time.monotonic()
    checked_stream = CheckedTextStream(on_text_delta)

    def _deadline_exceeded() -> bool:
        return (
            turn_timeout_seconds is not None
            and (time.monotonic() - turn_started) >= float(turn_timeout_seconds)
        )

    def emit(name: str, data: dict[str, Any]) -> None:
        if hooks is not None:
            hooks.emit(name=name, session_id=tool_ctx.session_id, user_id=tool_ctx.user_id,
                       payload={"run_id": saved["run_id"], **data})

    def save(stage: str, **extra: Any) -> None:
        runtime.save(stage, step, guard=loop_guard.to_state(), highlights=highlights,
                     card=latest_card, **extra)

    def text_delta(text: str) -> None:
        checked_stream.feed(text)

    def finish(reply: str, **extra: Any) -> tuple[str, dict[str, Any] | None]:
        reply, _ = sanitize_outbound_reply(reply)
        # 确定性兜底也必须进入会话和最终快照，便于补发。
        messages = context.to_messages()
        if not messages or messages[-1].get("role") != "assistant" or messages[-1].get("tool_calls"):
            context.add_assistant_message(SimpleNamespace(content=reply, tool_calls=[]))
        save("COMPLETED", final_reply=reply)
        emit("turn.end", {"reply": reply, "steps_used": step, "exceeded_max_steps": False, **extra})
        if streaming:
            checked_stream.finish(reply)
        return reply, latest_card

    # 1. 回放已完成轮次，或为新轮次同步事件、做入口检查。
    if saved["stage"] == "COMPLETED":
        runtime.merge_live_messages()
        reply, _ = sanitize_outbound_reply(payload["final_reply"])
        latest_card = public_card(latest_card)
        if on_text_delta:
            on_text_delta(reply)
        return reply, latest_card
    if saved["stage"] == "CANCELLED":
        raise TurnCancelledError("本轮已被取消")

    if runtime.is_new:
        memory.sync_session_events(tool_ctx.session_id, tool_ctx.user_id, context, tool_ctx.db_path)
        emit("turn.start", {"user_input": user_input})
        context.add_user_message(user_input)
        save("BEFORE_MODEL")
        privacy_reply = get_privacy_refusal(user_input, tool_ctx)
        if privacy_reply:
            context.add_assistant_message(SimpleNamespace(content=privacy_reply, tool_calls=[]))
            result = finish(privacy_reply, privacy_preflight=True)
            return result
        prefetch_read_context(user_input, context, tool_ctx, on_tool_event, emit,
                              record_result=loop_guard.record_after_call)
    else:
        emit("turn.start", {"user_input": user_input, "resumed": True})

    try:
        for step in range(runtime.start_step, max_steps + 1):
            check_cancelled(cancel_event, highlights)
            # 2. 恢复工具游标；否则准备上下文并请求模型。
            resumed_tools = step == saved["step"] and bool(runtime.pending_calls)
            if resumed_tools:
                calls = payload["calls"]
                start_index = payload["next_call_index"]
            else:
                runtime.merge_live_messages()
                request = None
                if (
                    step == saved["step"] and saved["stage"] == "BEFORE_MODEL"
                    and not runtime.input_advanced
                ):
                    request = payload.get("model_request")
                if request is None:
                    messages = ctx_mgr.prepare_messages(
                        context=context, user_id=tool_ctx.user_id, session_id=tool_ctx.session_id,
                        db_path=tool_ctx.db_path, client=client, model=model, hooks=hooks,
                        record_lesson_hit=(step == 1), **({"on_status": on_status} if streaming else {}))
                    deadline_hit = step > runtime.start_step and _deadline_exceeded()
                    force = bool(
                        loop_guard.force_converge_reason
                        or deadline_hit
                        or (max_steps > 1 and step == max_steps)
                    )
                    request = dict(model=model, messages=messages, tools=get_tools_schema(),
                                   tool_choice="none" if force else "auto", temperature=0.2)
                    if deadline_hit:
                        emit("loop.deadline_convergence", {
                            "step": step,
                            "elapsed_ms": int((time.monotonic() - turn_started) * 1000),
                            "budget_seconds": turn_timeout_seconds,
                        })
                    if force:
                        emit("loop.forced_convergence", {
                            "step": step,
                            "reason": (
                                "turn_deadline_exceeded"
                                if deadline_hit
                                else (loop_guard.force_converge_reason or "max_steps_reached")
                            ),
                        })
                check_cancelled(cancel_event, highlights)
                request = public_model_request(request, legacy=payload.get("disclosure_version", 0) < POLICY_VERSION)
                save("BEFORE_MODEL", model_request=copy.deepcopy(request))
                emit("llm.before", {"step": step, "message_count": len(request["messages"]),
                                   "context_stats": context.last_context_stats,
                                   "tool_choice": request["tool_choice"]})
                t0 = time.perf_counter()
                try:
                    msg, resp = request_model(
                        client, request, streaming=streaming,
                        on_text_delta=text_delta, check_cancelled=ensure_active)
                except Exception as exc:
                    if not is_context_length_error(exc):
                        raise
                    minimal = ctx_mgr.build_emergency_minimal_messages(
                        context=context, user_id=tool_ctx.user_id, db_path=tool_ctx.db_path)
                    emit("context.overflow_recovered", {
                        "step": step, "original_messages": len(request["messages"]),
                        "minimal_messages": len(minimal),
                    })
                    request = public_model_request({**request, "messages": minimal})
                    save("BEFORE_MODEL", model_request=copy.deepcopy(request))
                    msg, resp = request_model(
                        client, request, streaming=streaming,
                        on_text_delta=text_delta, check_cancelled=ensure_active)
                usage = extract_llm_usage(resp, int((time.perf_counter() - t0) * 1000))
                if usage.get("prompt_tokens"):
                    context.last_prompt_tokens = int(usage["prompt_tokens"])
                emit("llm.after", {"step": step, "usage": usage, "has_tool_calls": bool(msg.tool_calls)})
                context.add_assistant_message(msg)
                if not msg.tool_calls:
                    reply, violations = sanitize_outbound_reply(msg.content or "")
                    if not reply.strip():
                        if highlights:
                            reply = build_executed_facts_reply(highlights)
                            context.to_messages()[-1]["content"] = reply
                            emit("llm.empty_reply_fallback", {"step": step, "mode": "executed_facts"})
                            return finish(reply, empty_reply_recovered=True)
                        if step < max_steps and empty_reply_retries < 1:
                            empty_reply_retries += 1
                            context.to_messages().pop()
                            emit("llm.empty_reply_retry", {"step": step, "attempt": empty_reply_retries})
                            continue
                        reply = "抱歉，刚才系统回复出现短暂空白，方便您再说一下您的需求吗？如需紧急售后也可以直接发订单号给我。"
                        emit("llm.empty_reply_fallback", {"step": step, "mode": "default_message"})
                    context.to_messages()[-1]["content"] = reply
                    if violations:
                        emit("guardrail.output_sanitized", {"step": step, "violations": violations})
                    return finish(reply)
                calls = copy.deepcopy(context.to_messages()[-1]["tool_calls"])
                start_index = 0

            # 3. 逐个执行或恢复工具，每个结果回填后提交检查点。
            for index in range(start_index, len(calls)):
                check_cancelled(cancel_event, highlights)
                tc = calls[index]
                name, raw_args = tc["function"]["name"], tc["function"]["arguments"]
                # 保存全部调用计划与游标。恢复时无需让模型重新规划。
                save("BEFORE_TOOL", calls=calls, next_call_index=index)
                emit("tool.before", {"step": step, "tool_name": name, "raw_args": raw_args})
                interrupted = resumed_tools and (
                    (saved["stage"] == "BEFORE_TOOL" and index == start_index)
                    or runtime.dialogue_advanced
                )
                if interrupted:
                    if on_status:
                        on_status(get_tool_status_label(name))
                    result = recover_tool(name, raw_args, runtime.tool_context(step, index),
                                          guardrail_chain=guardrail_chain, query_only=runtime.dialogue_advanced)
                    loop_guard.record_after_call(name, raw_args, result)
                elif _deadline_exceeded():
                    result = {
                        "ok": True,
                        "status": "LOOP_GUARD_CONVERGE",
                        "decision_code": "TURN_DEADLINE_EXCEEDED",
                        "data": {
                            "stopped": True,
                            "message": "本轮耗时已接近上限，请停止继续调用工具，直接基于已获取的事实向买家给出简洁回复。",
                        },
                    }
                    emit("loop.deadline_convergence", {
                        "step": step,
                        "tool_name": name,
                        "elapsed_ms": int((time.monotonic() - turn_started) * 1000),
                    })
                else:
                    blocked, event, event_data = loop_guard.before_call(name, raw_args, step)
                    if blocked is not None:
                        result = blocked
                        if event:
                            emit(event, event_data or {})
                    else:
                        if on_status:
                            on_status(get_tool_status_label(name))
                        result = execute_tool(name, raw_args, runtime.tool_context(step, index),
                                              guardrail_chain=guardrail_chain)
                        loop_guard.record_after_call(name, raw_args, result)
                result_json = context.add_tool_result(tc["id"], result)
                hl = collect_executed_highlight(name, result)
                if hl:
                    highlights.append(hl)
                data = result.get("data")
                if isinstance(data, dict) and isinstance(data.get("order_card"), dict):
                    latest_card = public_card(data["order_card"])
                save("AFTER_TOOL", calls=calls, next_call_index=index + 1)
                if latest_card and isinstance(data, dict) and data.get("order_card") and on_card:
                    on_card(latest_card)
                emit("tool.after", {"step": step, "tool_name": name, "raw_args": raw_args,
                                    "risk_level": result.get("risk_level"),
                                    "guardrail_action": result.get("guardrail_action"), "result": result})
                if on_tool_event:
                    on_tool_event(step, name, raw_args, result_json)
        reply = "抱歉，处理步骤超出上限，建议转人工客服为您跟进。"
        result = finish(reply, exceeded_max_steps=True)
        return result
    # 4. 持久化故障必须暂停；取消和业务降级在主流程显式处理。
    except CheckpointError:
        raise
    except TurnCancelledError:
        save("CANCELLED")
        emit("turn.cancelled", {"step": step, "emitted_any_text": emitted_any_text})
        raise
    except Exception as exc:
        if runtime.run["stage"] == "COMPLETED":
            raise  # 完成已提交，发送失败由发布/重放处理，不重新生成降级结论。
        emit("loop.error", {"step": step, "error": str(exc), "emitted_any_text": emitted_any_text})
        if highlights:
            reply = build_executed_facts_reply(highlights)
            context.add_assistant_message(SimpleNamespace(content=reply, tool_calls=[]))
            result = finish(reply, degraded=True)
            emit("turn.degraded", {"mode": "executed_facts_rescue", "step": step,
                                   "highlights_count": len(highlights), "error": str(exc)})
            return result
        if graceful_degradation and (not streaming or not emitted_any_text):
            reply, ticket_id = build_offline_fallback_reply(
                user_input, replace(tool_ctx, request_key=f"{runtime.run['run_id']}:fallback"))
            context.add_assistant_message(SimpleNamespace(content=reply, tool_calls=[]))
            result = finish(reply, degraded=True)
            emit("turn.degraded", {"mode": "l3_offline_fallback", "step": step,
                                   "ticket_id": ticket_id, "error": str(exc)})
            return result
        raise
