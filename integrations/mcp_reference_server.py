"""本机 MCP 业务契约参考服务；生产服务必须独立鉴权并核对 user_id。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from integrations.sqlite_adapter import SQLiteSandboxAdapter


def create_server(db_path: Path):
    from mcp.server.fastmcp import FastMCP

    port = int(os.getenv("COMMERCE_MCP_PORT", "8765"))
    server = FastMCP("ecommerce-commerce-reference", host="127.0.0.1", port=port,
                     stateless_http=True, json_response=True)
    adapter = SQLiteSandboxAdapter(db_path)

    @server.tool(name="commerce.search_products")
    def search_products(keyword: str, max_price: float | None = None, in_stock_only: bool = False) -> dict[str, Any]:
        return adapter.search_products(keyword, max_price, in_stock_only)

    @server.tool(name="commerce.search_knowledge_base")
    def search_knowledge_base(query: str, category: str | None = None, product_id: str | None = None,
                              top_k: int = 4) -> dict[str, Any]:
        return adapter.search_knowledge_base(query, category, product_id, top_k)

    @server.tool(name="commerce.filter_products")
    def filter_products(max_price: float | None = None, in_stock_only: bool = False) -> dict[str, Any]:
        return {"products": adapter.filter_products(max_price, in_stock_only)}

    @server.tool(name="commerce.list_orders")
    def list_orders(user_id: str) -> dict[str, Any]:
        return {"orders": adapter.list_orders(user_id)}

    @server.tool(name="commerce.get_order")
    def get_order(order_id: str, user_id: str) -> dict[str, Any]:
        return {"order": adapter.get_order(order_id, user_id)}

    @server.tool(name="commerce.modify_address")
    def modify_address(order_id: str, user_id: str, new_address: str, request_key: str) -> dict[str, Any]:
        return adapter.modify_address(order_id, user_id, new_address, request_key)

    @server.tool(name="commerce.prepare_draft")
    def prepare_draft(product_id: str, user_id: str, quantity: int, shipping_address: str,
                      request_key: str) -> dict[str, Any]:
        return adapter.prepare_draft(product_id, user_id, quantity, shipping_address, request_key)

    @server.tool(name="commerce.escalate")
    def escalate(user_id: str, summary: str, order_id: str | None, suggested_plan: str,
                 request_key: str) -> dict[str, Any]:
        return adapter.escalate(user_id, summary, order_id, suggested_plan, request_key)

    @server.tool(name="commerce.confirm_draft")
    def confirm_draft(draft_id: str, user_id: str, approve: bool, shipping_address: str,
                      request_key: str) -> dict[str, Any]:
        return adapter.confirm_draft(draft_id, user_id, approve, shipping_address, request_key)

    @server.tool(name="commerce.recover_action")
    def recover_action(user_id: str, request_key: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"result": adapter.recover_action(user_id, request_key, name, args)}

    @server.tool(name="policy.return_eligibility")
    def return_eligibility(order_id: str, user_id: str, reason_type: str = "no_reason",
                           return_quantity: int | None = None) -> dict[str, Any]:
        return adapter.return_eligibility(order_id, user_id, reason_type, return_quantity)

    @server.tool(name="policy.price_protection")
    def price_protection(order_id: str, user_id: str) -> dict[str, Any]:
        return adapter.price_protection(order_id, user_id)

    @server.tool(name="policy.address_modification")
    def address_modification(order_id: str, user_id: str) -> dict[str, Any]:
        return adapter.address_modification(order_id, user_id)

    @server.tool(name="policy.merchant_config")
    def merchant_config() -> dict[str, Any]:
        return adapter.merchant_config()

    @server.tool(name="policy.risk_profile")
    def risk_profile(user_id: str) -> dict[str, Any]:
        return adapter.risk_profile(user_id)

    @server.tool(name="policy.pending_approval")
    def pending_approval(user_id: str, order_id: str, tool_name: str) -> dict[str, Any]:
        return {"approval": adapter.pending_approval(user_id, order_id, tool_name)}

    @server.tool(name="policy.completed_price_protection")
    def completed_price_protection(user_id: str, order_id: str) -> dict[str, Any]:
        return {"ticket": adapter.completed_price_protection(user_id, order_id)}

    @server.tool(name="policy.issued_coupon")
    def issued_coupon(order_id: str) -> dict[str, Any]:
        return {"coupon": adapter.issued_coupon(order_id)}

    @server.tool(name="policy.verified_evidence")
    def verified_evidence(evidence_id: str, user_id: str, order_id: str) -> dict[str, Any]:
        return {"verified": adapter.verified_evidence(evidence_id, user_id, order_id)}

    @server.tool(name="finance.recover")
    def recover(user_id: str, request_key: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"result": adapter.recover(user_id, request_key, name, args)}

    @server.tool(name="finance.refund")
    def refund(user_id: str, args: dict[str, Any], request_key: str) -> dict[str, Any]:
        return adapter.refund(user_id, args, request_key)

    @server.tool(name="finance.coupon")
    def coupon(user_id: str, args: dict[str, Any], request_key: str) -> dict[str, Any]:
        return adapter.coupon(user_id, args, request_key)

    @server.tool(name="finance.request_status")
    def request_status(user_id: str, request_key: str) -> dict[str, Any]:
        return adapter.request_status(user_id, request_key)

    @server.tool(name="finance.create_pending")
    def create_pending(session_id: str, user_id: str, order_id: str | None, tool_name: str,
                       tool_args: dict[str, Any], computed_amount: float, audit_reason: str,
                       rule_code: str, request_key: str) -> dict[str, Any]:
        return adapter.create_pending(session_id=session_id, user_id=user_id, order_id=order_id,
            tool_name=tool_name, tool_args=tool_args, computed_amount=computed_amount,
            audit_reason=audit_reason, rule_code=rule_code, request_key=request_key)

    @server.tool(name="finance.list_approvals")
    def list_approvals() -> dict[str, Any]:
        return {"approvals": adapter.list_approvals()}

    @server.tool(name="finance.resolve_approval")
    def resolve_approval(approval_id: str, approve: bool, decision_note: str = "",
                         internal_note: str = "") -> dict[str, Any]:
        return adapter.resolve_approval(approval_id, approve, decision_note, internal_note)

    return server


if __name__ == "__main__":
    from backend import db

    target = Path(os.getenv("COMMERCE_MCP_DB_PATH", str(db.DEFAULT_DB_PATH)))
    db.init_db(target)
    create_server(target).run("streamable-http")
