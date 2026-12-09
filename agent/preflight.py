"""单轮入口检查与 L1 只读预取；不负责主循环或资金执行。"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any, Callable

from agent.prompts import ConversationContext
from agent.tools import ToolContext, execute_tool

ToolEventCallback = Callable[[int, str, str, str], None]

_ORDER_ID_RE = re.compile(r"\bORD-[A-Za-z0-9]+\b", re.IGNORECASE)
_ACCOUNT_ID_RE = re.compile(r"\bU\d{3,}\b", re.IGNORECASE)
_PRIVATE_ORDER_REQUEST_RE = re.compile(r"收货地址|详细地址|门牌|电话|手机号|银行卡|物流|运单|金额|实付|订单详情")
_STATIC_KNOWLEDGE_RE = re.compile(r"说明书|使用|排查|参数|兼容|认证|规则|政策|满减|赠品|拒收|审批|发券|安抚券|投诉|质保|保修|刻字|故障")
_OWN_ORDER_LOOKUP_RE = re.compile(r"(?:我|这笔|那笔).{0,20}(?:订单|退款单).{0,24}(?:状态|进度|查)|(?:查|看看).{0,16}(?:我的|我).{0,12}订单")


def get_privacy_refusal(user_input: str, tool_ctx: ToolContext) -> str | None:
    """Reject clearly unauthorized private-order requests before model inference.

    Buyer-provided account names never replace the server-injected identity. For
    an explicit order ID, ownership is checked by the SQL-scoped read path.
    """
    if not _PRIVATE_ORDER_REQUEST_RE.search(user_input):
        return None
    mentioned_accounts = {value.upper() for value in _ACCOUNT_ID_RE.findall(user_input)}
    if mentioned_accounts and any(value != tool_ctx.user_id.upper() for value in mentioned_accounts):
        return "当前登录账号不能代查其他账号的订单信息。请实际下单账号本人登录后查询。"
    match = _ORDER_ID_RE.search(user_input)
    if match:
        try:
            owned = tool_ctx.adapter.commerce.get_order(match.group(0), tool_ctx.user_id)
        except Exception:
            owned = None
        if owned is None:
            return "当前登录账号下无法核实这笔订单，不能提供收货信息、金额或物流详情。请实际下单账号本人登录后查询。"
    return None


def prefetch_read_context(
    user_input: str,
    context: ConversationContext,
    tool_ctx: ToolContext,
    on_tool_event: ToolEventCallback | None,
    emit: Callable[[str, dict[str, Any]], None],
    *,
    record_result: Callable[[str, str, dict[str, Any]], None] | None = None,
) -> str | None:
    """Add one safe L1 result to the tool transcript before the model answers.

    It makes source retrieval reliable for static questions and resolves an
    underspecified own-order lookup without allowing the model to supply an ID.
    The PDF is carried as a tool result, never as a trusted system instruction.
    """
    if _ORDER_ID_RE.search(user_input):
        return None  # Specific-order decisions stay with the normal business tools.
    if "客服应" not in user_input and _OWN_ORDER_LOOKUP_RE.search(user_input):
        tool_name, args = "list_my_orders", {}
    elif _STATIC_KNOWLEDGE_RE.search(user_input):
        tool_name, args = "search_knowledge_base", {"query": user_input}
    else:
        return None
    raw_args = json.dumps(args, ensure_ascii=False)
    tool_call_id = f"server_prefetch_{tool_name}_{len(context.to_messages())}"
    context.add_assistant_message(SimpleNamespace(
        content="", tool_calls=[SimpleNamespace(
            id=tool_call_id, function=SimpleNamespace(name=tool_name, arguments=raw_args)
        )],
    ))
    emit("tool.before", {"step": 0, "tool_name": tool_name, "raw_args": raw_args, "server_prefetch": True})
    try:
        result = execute_tool(tool_name, raw_args, tool_ctx)
    except Exception:
        # Prefetch is optional context. A read-side outage must not prevent the
        # normal agent loop from taking over or using its existing degradation.
        result = {"ok": False, "risk_level": "L1", "decision_code": "PREFETCH_UNAVAILABLE",
                  "error": "预取资料暂不可用，请按正常工具流程核验或转人工。"}
    if record_result is not None:
        record_result(tool_name, raw_args, result)
    result_json = context.add_tool_result(tool_call_id, result)
    emit("tool.after", {"step": 0, "tool_name": tool_name, "raw_args": raw_args,
                        "risk_level": "L1", "result": result, "server_prefetch": True})
    if on_tool_event:
        on_tool_event(0, tool_name, raw_args, result_json)
    return tool_name
