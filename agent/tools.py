"""agent/tools.py — 工具定义、风险分级（L1/L2/L3）、Schema 注册与统一执行入口。

安全隔离设计：
- 当前买家身份由服务端通过 ToolContext(user_id=...) 强制注入，绝不暴露给 LLM 填写；
- L1 工具只读查询/规则核验；L2/L3 工具执行写操作，金额由 backend.policy 确定性现算，
  且默认 Fail-Closed（受 MerchantPolicyConfig 动态额度管控）。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal

from agent import memory
from agent.disclosure import public_tool_result
from agent.guardrail import GuardrailChain, build_default_guardrail_chain
from integrations.ports import CommerceAdapter, DEFAULT_DB_PATH, get_adapter
from integrations.mcp_adapter import MCPOutcomeUnknown

FINANCIAL_TOOLS = {"execute_refund", "issue_apology_coupon"}
IDEMPOTENT_TOOLS = {"modify_shipping_address", "prepare_order_draft", "escalate_to_human"}

RiskLevel = Literal["L1", "L2", "L3"]
DEFAULT_ORDERS_LIMIT = 10
MAX_TOOL_OUTPUT_CHARS = 4000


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


def get_tool_status_label(name: str) -> str:
    """表现层进度文案与工具定义放在一起，loop 只负责通知时机。"""
    return _TOOL_STATUS_LABELS.get(name, f"正在调用 {name}…")


@dataclass(frozen=True)
class ToolContext:
    user_id: str
    session_id: str = "default"
    db_path: Path = DEFAULT_DB_PATH
    request_key: str | None = None  # 服务端持久化步骤引用，不进入模型工具参数。
    ports: CommerceAdapter | None = None

    @property
    def adapter(self) -> CommerceAdapter:
        return self.ports or get_adapter(self.db_path)


# ---------- 1. L1 只读查询工具 ----------

def _search_products(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    res = ctx.adapter.commerce.search_products(
        keyword=str(args.get("keyword", "")),
        max_price=args.get("max_price"),
        in_stock_only=bool(args.get("in_stock_only", False)),
    )
    result = {
        "retrieval_mode": res["mode"],
        "products": res["products"],
    }
    # 推荐可过滤缺货，但“查某商品库存”不能把缺货误答成店铺没有这款商品。
    keyword = str(args.get("keyword", "")).strip().lower()
    if keyword and args.get("in_stock_only"):
        all_products = ctx.adapter.commerce.filter_products(max_price=args.get("max_price"), in_stock_only=False)
        result["out_of_stock_exact_matches"] = [
            p for p in all_products
            if p["stock"] <= 0 and keyword in (p["name"] + " " + p["specs"]).lower()
        ][:5]
    return result


def _search_knowledge_base(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    # 当前店铺的商家公开资料按业务库隔离，买家不能选择内部受众。
    return ctx.adapter.commerce.search_knowledge_base(
        query=str(args.get("query", "")),
        category=str(args["category"]) if args.get("category") else None,
        product_id=str(args["product_id"]).upper() if args.get("product_id") else None,
        top_k=args.get("top_k", 4),
    )


def _list_my_orders(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    raw_limit = args.get("limit", DEFAULT_ORDERS_LIMIT)
    try:
        limit = max(1, min(int(raw_limit), 50))
    except (TypeError, ValueError):
        limit = DEFAULT_ORDERS_LIMIT
    all_orders = ctx.adapter.commerce.list_orders(ctx.user_id)
    sliced = all_orders[:limit]
    return {
        "orders": sliced,
        "total_count": len(all_orders),
        "returned_count": len(sliced),
        "truncated": len(all_orders) > limit,
    }


def _get_order_detail(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    order_id = str(args.get("order_id", "")).strip()
    order = ctx.adapter.commerce.get_order(order_id, ctx.user_id)
    if not order:
        return {
            "found": False,
            "message": f"未在当前登录账号下找到订单 {order_id}，请核对订单号。",
        }
    return {"found": True, "order": order}


# ---------- 2. L1 确定性规则与金额核验工具 ----------

def _check_return_eligibility(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    raw_qty = args.get("return_quantity")
    return_qty = int(raw_qty) if raw_qty is not None else None
    return ctx.adapter.policy.return_eligibility(
        order_id=str(args.get("order_id", "")).strip(),
        user_id=ctx.user_id,
        reason_type=str(args.get("reason_type", "no_reason")),
        return_quantity=return_qty,
    )


def _check_price_protection(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return ctx.adapter.policy.price_protection(
        order_id=str(args.get("order_id", "")).strip(),
        user_id=ctx.user_id,
    )


def _check_address_modifiable(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return ctx.adapter.policy.address_modification(
        order_id=str(args.get("order_id", "")).strip(),
        user_id=ctx.user_id,
    )


# ---------- 3. L2 / L3 受控写操作工具（F-004） ----------

def _modify_shipping_address(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    res = ctx.adapter.commerce.modify_address(
        order_id=str(args.get("order_id", "")).strip(),
        user_id=ctx.user_id,
        new_address=str(args.get("new_address", "")),
        request_key=ctx.request_key,
    )
    if res.get("executed"):
        # 硬事实同步更新用户默认收货地址（0 LLM）
        try:
            memory.sync_user_hard_facts(ctx.user_id, db_path=ctx.db_path)
        except Exception:
            logging.exception("地址已更新，衍生用户画像稍后重新同步")
    return res


def _execute_refund(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    raw_qty = args.get("return_quantity")
    return_qty = int(raw_qty) if raw_qty is not None else None
    return ctx.adapter.finance.refund(ctx.user_id, {
        "order_id": str(args.get("order_id", "")).strip(),
        "refund_type": str(args.get("refund_type", "")).strip(),
        "return_quantity": return_qty,
        "reason_type": str(args.get("reason_type") or "no_reason"),
        "evidence_id": str(args.get("evidence_id") or ""),
    }, ctx.request_key)


def _issue_apology_coupon(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return ctx.adapter.finance.coupon(ctx.user_id, {
        "order_id": str(args.get("order_id", "")).strip(),
        "amount": float(args.get("amount", 0)), "reason": str(args.get("reason", "")),
    }, ctx.request_key)


def _get_financial_request_status(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return ctx.adapter.finance.request_status(ctx.user_id, str(args.get("request_key", "")))


def _escalate_to_human(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    raw_oid = args.get("order_id")
    order_id = str(raw_oid).strip() if raw_oid else None
    return ctx.adapter.commerce.escalate(
        user_id=ctx.user_id,
        summary=str(args.get("summary", "")),
        order_id=order_id,
        suggested_plan=str(args.get("suggested_plan", "")),
        request_key=ctx.request_key,
    )


def _prepare_order_draft(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return ctx.adapter.commerce.prepare_draft(
        product_id=str(args.get("product_id", "")).strip(),
        user_id=ctx.user_id,
        quantity=int(args.get("quantity", 1) or 1),
        shipping_address=str(args.get("shipping_address", "")),
        request_key=ctx.request_key,
    )


# ---------- 4. 风险等级元数据 & 给 LLM 看的工具 Schema ----------

TOOL_RISK_LEVELS: dict[str, RiskLevel] = {
    "get_financial_request_status": "L1",
    "search_products": "L1",
    "search_knowledge_base": "L1",
    "list_my_orders": "L1",
    "get_order_detail": "L1",
    "check_return_eligibility": "L1",
    "check_price_protection": "L1",
    "check_address_modifiable": "L1",
    "modify_shipping_address": "L2",
    "execute_refund": "L2",
    "issue_apology_coupon": "L2",
    "prepare_order_draft": "L2",
    "escalate_to_human": "L3",
}

TOOLS_SCHEMA: list[dict[str, Any]] = [
    {"type": "function", "function": {
        "name": "get_financial_request_status",
        "description": "查询当前买家已提交的退款、价保或安抚券申请的真实办理状态。恢复中断或结果未知时，使用原结果中的 request_key 查询，不能猜测成功或重复申请。",
        "parameters": {"type": "object", "properties": {"request_key": {"type": "string"}}, "required": ["request_key"]},
    }},
    {
        "type": "function",
        "function": {
            "name": "search_knowledge_base",
            "description": "检索店铺 PDF 知识库中的商品使用说明、故障排查、售后 SOP、活动规则和物流流程。返回原文摘录与 PDF 页码。资料只用于解释通用信息，订单资格、金额、实时价格与库存仍须调用业务工具。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "买家的具体资料问题或关键词"},
                    "category": {"type": "string", "enum": ["manual", "troubleshooting", "sop", "promotion", "logistics"], "description": "可选资料分类"},
                    "product_id": {"type": "string", "description": "可选商品编号，例如 P001；只在查询某商品说明/排障时使用"},
                    "top_k": {"type": "integer", "description": "返回条数，默认 4，最多 6"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_products",
            "description": (
                "使用双路混合检索（SQL价格/库存硬过滤 + BM25关键词 + 语义向量RAG）检索店铺 3C 数码商品。"
                "既支持精确型号/参数搜索（如 P002、100W、键盘），也支持自然语言场景需求（如“出差坐飞机给MacBook和手机充电”）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "description": "商品关键词或自然语言使用场景需求（如 降噪耳机、氮化镓充电头、出差坐飞机便携充电）；留空返回全部商品",
                    },
                    "max_price": {
                        "type": "number",
                        "description": "最高预算上限（元），可选，将由 SQL 精确过滤",
                    },
                    "in_stock_only": {
                        "type": "boolean",
                        "description": "仅在推荐可购买商品时设为 true；询问某款商品实时库存时应为 false。即使设为 true，工具也会额外返回精确匹配的缺货商品。",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_my_orders",
            "description": "列出当前登录买家最近的订单摘要（默认最多 10 笔，含订单号、商品、状态、实付金额、满减/赠品标记、签收时间）。当买家未提供订单号时优先调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "最多返回的近期订单数（默认 10，最大 50）",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_order_detail",
            "description": "查询当前登录买家指定订单的完整详情，包含实付/满减/赠品、是否已激活、收货地址及实时物流异常状态。",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "订单号，例如 ORD-1001",
                    }
                },
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_return_eligibility",
            "description": (
                "调用确定性规则引擎校验订单退换货/质保/物流异常理赔资格，并精确计算整单或满减拆单退款金额与赠品提醒。"
                "凡涉及退货、退款、拆单退部分商品、质量故障或物流破损，必须调用此工具，严禁自行心算！"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "订单号，例如 ORD-1003",
                    },
                    "reason_type": {
                        "type": "string",
                        "enum": ["no_reason", "quality_issue", "damaged_in_transit"],
                        "description": "售后原因：no_reason(7天无理由/发货前取消) / quality_issue(质量或功能故障) / damaged_in_transit(物流破损或丢件)",
                    },
                    "return_quantity": {
                        "type": "integer",
                        "description": "申请退货件数（可选，不传则默认整单全退；买多件只退部分时必须传具体件数）",
                    },
                },
                "required": ["order_id", "reason_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_price_protection",
            "description": "调用确定性规则引擎校验订单是否符合 7 天价保并精确计算可退差价。严禁自行相减估算！",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "订单号，例如 ORD-1002",
                    }
                },
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_address_modifiable",
            "description": "校验订单当前状态是否支持直接修改收货地址（仅待发货订单允许）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "订单号，例如 ORD-1001",
                    }
                },
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "modify_shipping_address",
            "description": "实际修改待发货订单的收货地址。仅当买家明确提供完整新地址并确认修改时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "待发货订单号，例如 ORD-1001",
                    },
                    "new_address": {
                        "type": "string",
                        "description": "包含省市区与详细门牌号的完整新收货地址",
                    },
                },
                "required": ["order_id", "new_address"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_refund",
            "description": (
                "办理标准退货退款（return_refund）或 7 天价保退差价（price_protection）。"
                "注意：不接受自定义退款金额，金额由系统规则引擎自动核算；若超过店铺自动放行额度，系统会拦截并提示需人工审核。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "订单号，例如 ORD-1006 或 ORD-1002",
                    },
                    "refund_type": {
                        "type": "string",
                        "enum": ["return_refund", "price_protection"],
                        "description": "退款类型：return_refund(无理由退货或发货前取消) / price_protection(7天价保退差价)",
                    },
                    "return_quantity": {
                        "type": "integer",
                        "description": "仅 return_refund 时可选：拆单部分退货件数，不传则整单全退",
                    },
                    "reason_type": {
                        "type": "string",
                        "enum": ["no_reason", "quality_issue", "damaged_in_transit"],
                        "description": "退货原因；质量或破损必须关联已验证归属的图片凭证并由人工审批",
                    },
                    "evidence_id": {
                        "type": "string",
                        "description": "质量或破损申请必填：当前订单上传的图片凭证编号",
                    },
                },
                "required": ["order_id", "refund_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "issue_apology_coupon",
            "description": "为物流异常或体验受损的订单发放小额安抚优惠券（同一订单限领 1 张，受店铺自动发放额度限制）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "关联订单号，例如 ORD-1005",
                    },
                    "amount": {
                        "type": "number",
                        "description": "安抚券面额（元，1~100，常规建议 10 或 20）",
                    },
                    "reason": {
                        "type": "string",
                        "description": "发放原因，例如 京东物流滞留异常安抚",
                    },
                },
                "required": ["order_id", "amount", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "escalate_to_human",
            "description": (
                "创建结构化人工升级工单，将买家诉求、已核查订单事实与建议方案移交人工专员。"
                "适用场景：买家明确要求转人工、物流丢件/破损、质量故障需核验凭证、极端投诉或需人工审批的大额售后。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "关联订单号（如有），例如 ORD-1005",
                    },
                    "summary": {
                        "type": "string",
                        "description": "【问题】一句话说清商品型号和核心故障/状况（严格 ≤35 字，如：客户购买的 AirSound Pro 3 耳机无声音）",
                    },
                    "suggested_plan": {
                        "type": "string",
                        "description": "【转人工原因】一句话说清为何需要人工介入（严格 ≤35 字，如：客户不满足只退货，要求额外补偿，需人工沟通）",
                    },
                },
                "required": ["summary"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_order_draft",
            "description": (
                "为买家生成待确认的模拟下单卡片（校验实时库存、自动计算满500减100优惠与实付金额）。"
                "当买家明确表示想购买/下单某款商品时调用，绝不直接替买家扣款，由买家点击前端卡片【确认下单】后才正式建单。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "product_id": {
                        "type": "string",
                        "description": "商品编号，例如 P002、P003（若不确定请先调 search_products 核实）",
                    },
                    "quantity": {
                        "type": "integer",
                        "description": "购买件数，默认 1（范围 1~20）",
                    },
                    "shipping_address": {
                        "type": "string",
                        "description": "收货地址（可选，不传则自动沿用买家默认收货地址）",
                    },
                },
                "required": ["product_id"],
            },
        },
    },
]

_HANDLERS: dict[str, Callable[[ToolContext, dict[str, Any]], dict[str, Any]]] = {
    "get_financial_request_status": _get_financial_request_status,
    "search_products": _search_products,
    "search_knowledge_base": _search_knowledge_base,
    "list_my_orders": _list_my_orders,
    "get_order_detail": _get_order_detail,
    "check_return_eligibility": _check_return_eligibility,
    "check_price_protection": _check_price_protection,
    "check_address_modifiable": _check_address_modifiable,
    "modify_shipping_address": _modify_shipping_address,
    "execute_refund": _execute_refund,
    "issue_apology_coupon": _issue_apology_coupon,
    "prepare_order_draft": _prepare_order_draft,
    "escalate_to_human": _escalate_to_human,
}


# ---------- 5. 对外暴露的统一接口（供 agent/loop.py 调用） ----------

def get_tools_schema() -> list[dict[str, Any]]:
    return TOOLS_SCHEMA


def get_tool_risk_level(name: str) -> RiskLevel | None:
    return TOOL_RISK_LEVELS.get(name)


def is_write_tool(name: str) -> bool:
    """循环保护和降级事实提取共用风险元数据，避免各自维护工具名单。"""
    return get_tool_risk_level(name) in ("L2", "L3")


def truncate_tool_result(
    result: dict[str, Any],
    max_chars: int = MAX_TOOL_OUTPUT_CHARS,
) -> dict[str, Any]:
    """第 2 层兜底截断：防止任何超大工具返回撑爆上下文窗口。

    若序列化长度未超 max_chars 则原样返回；若超出则保留外层状态字段（ok/risk_level/guardrail_action），
    并对 data 内容保留头尾关键片段 + 显式截断元信息，保证结果依然是合法 JSON。
    """
    serialized = json.dumps(result, ensure_ascii=False)
    if len(serialized) <= max_chars:
        return result

    raw_data = json.dumps(result.get("data", ""), ensure_ascii=False)
    # 留出外层元信息空间，头尾保留比例 7:3，既保留开头列表也保留尾部汇总字段
    budget = max(200, max_chars - 320)
    head_len = int(budget * 0.7)
    tail_len = max(60, budget - head_len)
    omitted = max(0, len(raw_data) - head_len - tail_len)
    preview = (
        f"{raw_data[:head_len]}\n"
        f"... [已截断 {omitted} 字符，原始共 {len(raw_data)} 字符；如需详情请按具体订单号或商品编号精确查询] ...\n"
        f"{raw_data[-tail_len:]}"
    )
    truncated_result: dict[str, Any] = {
        "ok": result.get("ok", True),
        "risk_level": result.get("risk_level"),
        "guardrail_action": result.get("guardrail_action"),
        "truncated": True,
        "original_chars": len(serialized),
        "data_preview": preview,
    }
    return truncated_result


def _build_tool_error(
    error: str,
    *,
    tool_name: str = "",
    retryable: bool = False,
    decision_code: str = "TOOL_ERROR",
    recovery_hint: str = "",
) -> dict[str, Any]:
    """统一构造带可操作恢复引导的坏工具/失败结果，严禁把无内容的空结果直接喂给模型。"""
    default_hint = (
        "工具未返回有效业务数据，严禁凭空编造结论；可核对参数后重试一次，若仍失败请向买家说明并引导转人工。"
        if retryable
        else "当前工具调用无法继续重试，严禁编造结论，请向买家说明情况或调用 escalate_to_human 转人工处理。"
    )
    return {
        "ok": False,
        "status": "TOOL_ERROR",
        "decision_code": decision_code,
        "tool_name": tool_name,
        "retryable": retryable,
        "error": error,
        "recovery_hint": recovery_hint or default_hint,
    }


def normalize_tool_result(
    tool_name: str,
    raw_data: Any,
    risk_level: RiskLevel,
    max_output_chars: int = MAX_TOOL_OUTPUT_CHARS,
) -> dict[str, Any] | None:
    """校验工具处理器输出完整性；若为空/None/非 dict 返回 None，交由调用方触发补救或补充说明。"""
    if not isinstance(raw_data, dict) or len(raw_data) == 0:
        return None
    wrapped = {
        "ok": True,
        "risk_level": risk_level,
        "guardrail_action": "ALLOW",
        "data": raw_data,
    }
    return truncate_tool_result(public_tool_result(tool_name, wrapped), max_chars=max_output_chars)


def _recover_tool_internal(name: str, arguments_raw: str, ctx: ToolContext,
                 guardrail_chain: GuardrailChain | None = None, query_only: bool = False) -> dict[str, Any]:
    """恢复未拿到结果的工具；只读可重查，写操作须由后端核验后才允许重放。"""
    if get_tool_risk_level(name) == "L1":
        return execute_tool(name, arguments_raw, ctx, guardrail_chain=guardrail_chain)
    if name in (FINANCIAL_TOOLS | IDEMPOTENT_TOOLS) and ctx.request_key:
        # 只有本地原子事务可把“无原结果”解释为未执行；外部渠道只查状态。
        if not query_only and ctx.adapter.replay_missing_safe:
            return execute_tool(name, arguments_raw, ctx, guardrail_chain=guardrail_chain)
        args = json.loads(arguments_raw)
        try:
            previous = (ctx.adapter.finance.recover(ctx.user_id, ctx.request_key, name, args)
                        if name in FINANCIAL_TOOLS else ctx.adapter.commerce.recover_action(ctx.user_id, ctx.request_key, name, args))
        except Exception:
            previous = None
        if previous is not None:
            return normalize_tool_result(name, previous, risk_level=TOOL_RISK_LEVELS[name]) or _build_tool_error("原结果无效", tool_name=name)
    return {
        "ok": False, "risk_level": get_tool_risk_level(name), "status": "UNKNOWN",
        "decision_code": "TOOL_RESULT_UNKNOWN", "retryable": False,
        "recovery_hint": "本次写操作的结果尚未确认，请先查询对应业务状态，必要时转人工核验。",
        "data": {"executed": False, "result_unknown": True,
                 "message": "系统恢复了中断任务，该操作结果正在核验，请勿重复办理。"},
    }


def _execute_tool_internal(
    name: str,
    arguments_raw: str,
    ctx: ToolContext,
    guardrail_chain: GuardrailChain | None = None,
    max_output_chars: int = MAX_TOOL_OUTPUT_CHARS,
) -> dict[str, Any]:
    """统一执行工具：解析参数 -> Guardrail 链式风控裁决 -> L1就地重试/完整性校验 -> 硬截断保护。"""
    handler = _HANDLERS.get(name)
    if not handler:
        return _build_tool_error(
            f"未知工具：{name}",
            tool_name=name,
            retryable=False,
            decision_code="UNKNOWN_TOOL",
            recovery_hint="该工具不存在，请从系统提供的合法工具列表中重新选择，严禁猜测工具名。",
        )

    try:
        args = json.loads(arguments_raw) if arguments_raw.strip() else {}
        if not isinstance(args, dict):
            raise ValueError("参数必须是 JSON 对象")
    except Exception as exc:
        return _build_tool_error(
            f"参数 JSON 解析失败：{exc}",
            tool_name=name,
            retryable=True,
            decision_code="INVALID_TOOL_ARGS",
            recovery_hint="请输出严格合法的 JSON 对象参数（核对引号与必填字段）后再重试一次。",
        )

    if name in FINANCIAL_TOOLS and ctx.request_key:
        try:
            previous = ctx.adapter.finance.recover(ctx.user_id, ctx.request_key, name, args)
        except (ValueError, TypeError, ArithmeticError) as exc:
            return _build_tool_error(str(exc), tool_name=name, decision_code="INVALID_TOOL_ARGS")
        except Exception:
            logging.exception("资金原结果核验失败: %s", name)
            return {"ok": False, "risk_level": TOOL_RISK_LEVELS[name], "status": "UNKNOWN",
                    "decision_code": "TOOL_RESULT_UNKNOWN", "retryable": False,
                    "data": {"executed": False, "result_unknown": True,
                             "message": "渠道结果尚未确认，请勿重复提交。"}}
        if previous is not None:
            result = normalize_tool_result(name, previous, risk_level=TOOL_RISK_LEVELS[name], max_output_chars=max_output_chars)
            if previous.get("status") == "PENDING_APPROVAL" and result is not None:
                result["guardrail_action"] = "REQUIRE_APPROVAL"
            return result or _build_tool_error("无法读取原操作结果", tool_name=name)

    if name in IDEMPOTENT_TOOLS and ctx.request_key:
        previous = ctx.adapter.commerce.recover_action(ctx.user_id, ctx.request_key, name, args)
        if previous is not None:
            return normalize_tool_result(name, previous, risk_level=TOOL_RISK_LEVELS[name], max_output_chars=max_output_chars) or _build_tool_error("无法读取原操作结果", tool_name=name)

    chain = guardrail_chain or build_default_guardrail_chain()
    try:
        decision = chain.evaluate(
            tool_name=name,
            args=args,
            user_id=ctx.user_id,
            session_id=ctx.session_id,
            db_path=ctx.db_path,
            adapter=ctx.adapter,
        )
    except Exception:
        # Fail-Closed：风控规则链自身发生任何意外异常时，一律阻断执行，且原始异常仅写私有日志不外泄
        logging.exception("风控规则核验异常: %s", name)
        return _build_tool_error(
            "风控规则核验异常，已拒绝执行该操作。",
            tool_name=name,
            retryable=False,
            decision_code="GUARDRAIL_EVALUATION_ERROR",
            recovery_hint="风控安全核验出现异常，已拒绝执行该操作；请核对参数或调用 escalate_to_human 转人工处理。",
        )

    if decision.action == "DENY":
        return {
            "ok": True,
            "risk_level": TOOL_RISK_LEVELS[name],
            "guardrail_action": "DENY",
            "data": {
                "executed": False,
                "decision_code": decision.rule_code,
                "computed_amount": decision.computed_amount,
                "message": decision.user_safe_message,
            },
        }

    if decision.action == "REQUIRE_APPROVAL":
        try:
            pending = ctx.adapter.finance.create_pending(
                session_id=ctx.session_id,
                user_id=ctx.user_id,
                order_id=decision.order_id,
                tool_name=name,
                tool_args=args,
                computed_amount=decision.computed_amount,
                audit_reason=decision.audit_reason,
                rule_code=decision.rule_code,
                request_key=ctx.request_key,
            )
        except MCPOutcomeUnknown:
            return {
                "ok": False, "risk_level": TOOL_RISK_LEVELS[name], "status": "UNKNOWN",
                "decision_code": "APPROVAL_OUTCOME_UNKNOWN", "retryable": False,
                "data": {"executed": False, "result_unknown": True,
                         "message": "审批申请状态尚未确认，请勿重复提交，需核对原申请。"},
            }
        return {
            "ok": True,
            "risk_level": TOOL_RISK_LEVELS[name],
            "guardrail_action": "REQUIRE_APPROVAL",
            "data": {
                "executed": False,
                "status": "PENDING_APPROVAL",
                "decision_code": "REQUIRES_HUMAN_APPROVAL",
                "rule_code": decision.rule_code,
                "approval_id": pending["approval_id"],
                "ticket_id": pending["ticket_id"],
                "request_key": pending["request_key"],
                "order_id": pending["order_id"],
                "computed_amount": pending["computed_amount"],
                "message": (
                    f"{decision.user_safe_message}"
                    f"（审批单号：{pending['approval_id']}，工单号：{pending['ticket_id']}）"
                ),
            },
        }

    # L1 只读查询工具遇到瞬时异常或空返回时，就地自动重试 1 次（L2/L3 写操作绝不盲目重放）
    risk_level = TOOL_RISK_LEVELS[name]
    is_l1 = risk_level == "L1"
    max_attempts = 2 if is_l1 else 1
    last_error = ""

    for attempt in range(max_attempts):
        try:
            raw_data = handler(ctx, args)
            normalized = normalize_tool_result(
                name, raw_data, risk_level=risk_level, max_output_chars=max_output_chars
            )
            if normalized is not None:
                return normalized
            last_error = f"工具 {name} 返回了空结果或非法结构"
        except Exception as exc:
            logging.exception("工具 %s 执行异常", name)
            last_error = "工具暂时不可用，请稍后重试或转人工核验。"

        if attempt + 1 < max_attempts:
            continue

    return _build_tool_error(
        last_error or f"工具 {name} 未返回有效结果",
        tool_name=name,
        retryable=is_l1,
        decision_code="EMPTY_OR_FAILED_TOOL_OUTPUT",
    )


def execute_tool(name: str, arguments_raw: str, ctx: ToolContext,
                 guardrail_chain: GuardrailChain | None = None,
                 max_output_chars: int = MAX_TOOL_OUTPUT_CHARS) -> dict[str, Any]:
    """执行结果先经过公开投影，再交给模型与界面。"""
    result = _execute_tool_internal(name, arguments_raw, ctx, guardrail_chain, max_output_chars)
    return truncate_tool_result(public_tool_result(name, result), max_chars=max_output_chars)


def recover_tool(name: str, arguments_raw: str, ctx: ToolContext,
                 guardrail_chain: GuardrailChain | None = None, query_only: bool = False) -> dict[str, Any]:
    """旧后端回执重放也必须重新应用当前公开策略。"""
    return public_tool_result(name, _recover_tool_internal(name, arguments_raw, ctx, guardrail_chain, query_only))
