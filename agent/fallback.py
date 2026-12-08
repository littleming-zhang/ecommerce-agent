"""降级所需的业务事实提取与人工跟进文案；由 loop 决定何时采用。"""

from __future__ import annotations

import re
from typing import Any

from agent.tools import ToolContext, is_write_tool
from backend import actions, db

_ORDER_ID_RE = re.compile(r"\bORD-[A-Za-z0-9]+\b", re.IGNORECASE)
_AFTERSALES_HINT_RE = re.compile(
    r"退货|退款|价保|差价|物流|破损|丢件|滞留|改地址|投诉|人工|故障|坏了|质保|维修|取消订单"
)


def collect_executed_highlight(tool_name: str, result: dict[str, Any]) -> str | None:
    """记录本轮已经真实发生副作用或生成交互卡片的结果，供后续 LLM 步骤宕机时确定性抢救。"""
    if not is_write_tool(tool_name) or not isinstance(result, dict):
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


def build_executed_facts_reply(highlights: list[str]) -> str:
    """当 Step 1 已落库/建审批/出卡片，但 Step 2 模型总结断网时，用确定性模板保住全部业务事实。"""
    lines = [
        "系统刚才遇到短暂网络波动，但以下为您办理的业务操作已真实生效，请放心核对："
    ]
    for idx, item in enumerate(highlights, start=1):
        lines.append(f"{idx}. {item}")
    lines.append("如还有其他问题，您可以随时继续发送消息咨询。")
    return "\n".join(lines)


def build_offline_fallback_reply(user_input: str, tool_ctx: ToolContext) -> tuple[str, str | None]:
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
