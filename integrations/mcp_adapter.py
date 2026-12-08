"""MCP Streamable HTTP 工具适配器。资金写操作结果不明时只查状态，不盲目重放。"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable
from urllib.parse import urlsplit


class MCPPortError(RuntimeError):
    pass


class MCPOutcomeUnknown(MCPPortError):
    pass


class MCPToolAdapter:
    """外部服务实现文档约定的 commerce.* / policy.* / finance.* 工具即可接入。"""
    replay_missing_safe = False

    def __init__(self, url: str, *, token: str = "", caller: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None) -> None:
        parsed = urlsplit(url)
        if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")):
            raise ValueError("MCP 业务端点须使用 HTTPS；本机开发允许 HTTP")
        self.url, self.token, self._caller = url, token, caller
        self.commerce = self
        self.policy = self
        self.finance = self

    async def _remote_call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            from mcp import ClientSession
            from mcp.client.streamable_http import streamablehttp_client
        except ImportError as exc:
            raise MCPPortError("请安装项目的 mcp 可选依赖") from exc
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else None
        async with streamablehttp_client(self.url, headers=headers, timeout=20) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(name, arguments=arguments)
        if result.isError:
            raise MCPPortError(f"MCP 工具 {name} 返回错误")
        payload = result.structuredContent
        if payload is None:
            texts = [item.text for item in result.content if getattr(item, "type", "") == "text"]
            if len(texts) != 1:
                raise MCPPortError(f"MCP 工具 {name} 缺少结构化 JSON 结果")
            try:
                payload = json.loads(texts[0])
            except ValueError as exc:
                raise MCPPortError(f"MCP 工具 {name} 返回非 JSON 内容") from exc
        if not isinstance(payload, dict):
            raise MCPPortError(f"MCP 工具 {name} 结果必须是 JSON 对象")
        return payload

    def _call(self, mcp_tool: str, **arguments: Any) -> dict[str, Any]:
        if self._caller is not None:
            payload = self._caller(mcp_tool, arguments)
            if not isinstance(payload, dict):
                raise MCPPortError(f"MCP 工具 {mcp_tool} 结果必须是 JSON 对象")
            return payload
        return asyncio.run(self._remote_call(mcp_tool, arguments))

    def search_products(self, keyword: str, max_price: float | None, in_stock_only: bool) -> dict[str, Any]:
        return self._call("commerce.search_products", keyword=keyword, max_price=max_price, in_stock_only=in_stock_only)

    def search_knowledge_base(self, query: str, category: str | None, product_id: str | None, top_k: int) -> dict[str, Any]:
        return self._call("commerce.search_knowledge_base", query=query, category=category, product_id=product_id, top_k=top_k)

    def filter_products(self, max_price: float | None, in_stock_only: bool) -> list[dict[str, Any]]:
        return self._call("commerce.filter_products", max_price=max_price, in_stock_only=in_stock_only)["products"]

    def list_orders(self, user_id: str) -> list[dict[str, Any]]:
        return self._call("commerce.list_orders", user_id=user_id)["orders"]

    def get_order(self, order_id: str, user_id: str) -> dict[str, Any] | None:
        return self._call("commerce.get_order", order_id=order_id, user_id=user_id).get("order")

    def modify_address(self, order_id: str, user_id: str, new_address: str, request_key: str | None) -> dict[str, Any]:
        if not request_key:
            raise MCPPortError("外部写操作必须携带服务端持久幂等引用")
        return self._call("commerce.modify_address", order_id=order_id, user_id=user_id, new_address=new_address, request_key=request_key)

    def prepare_draft(self, product_id: str, user_id: str, quantity: int, shipping_address: str, request_key: str | None) -> dict[str, Any]:
        if not request_key:
            raise MCPPortError("外部写操作必须携带服务端持久幂等引用")
        return self._call("commerce.prepare_draft", product_id=product_id, user_id=user_id, quantity=quantity,
            shipping_address=shipping_address, request_key=request_key)

    def confirm_draft(self, draft_id: str, user_id: str, approve: bool, shipping_address: str, request_key: str | None) -> dict[str, Any]:
        if not request_key:
            raise MCPPortError("外部下单确认必须携带服务端持久幂等引用")
        try:
            return self._call("commerce.confirm_draft", draft_id=draft_id, user_id=user_id,
                approve=approve, shipping_address=shipping_address, request_key=request_key)
        except Exception as exc:
            raise MCPOutcomeUnknown("外部下单确认结果不明，请查询原草稿与订单状态") from exc

    def escalate(self, user_id: str, summary: str, order_id: str | None, suggested_plan: str, request_key: str | None) -> dict[str, Any]:
        if not request_key:
            raise MCPPortError("外部写操作必须携带服务端持久幂等引用")
        return self._call("commerce.escalate", user_id=user_id, summary=summary, order_id=order_id,
            suggested_plan=suggested_plan, request_key=request_key)

    def recover_action(self, user_id: str, request_key: str, name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        return self._call("commerce.recover_action", user_id=user_id, request_key=request_key, name=name, args=args).get("result")

    def return_eligibility(self, order_id: str, user_id: str, reason_type: str, return_quantity: int | None) -> dict[str, Any]:
        return self._call("policy.return_eligibility", order_id=order_id, user_id=user_id,
            reason_type=reason_type, return_quantity=return_quantity)

    def price_protection(self, order_id: str, user_id: str) -> dict[str, Any]:
        return self._call("policy.price_protection", order_id=order_id, user_id=user_id)

    def address_modification(self, order_id: str, user_id: str) -> dict[str, Any]:
        return self._call("policy.address_modification", order_id=order_id, user_id=user_id)

    def merchant_config(self) -> dict[str, Any]:
        return self._call("policy.merchant_config")

    def risk_profile(self, user_id: str) -> dict[str, Any]:
        return self._call("policy.risk_profile", user_id=user_id)

    def pending_approval(self, user_id: str, order_id: str, tool_name: str) -> dict[str, Any] | None:
        return self._call("policy.pending_approval", user_id=user_id, order_id=order_id, tool_name=tool_name).get("approval")

    def completed_price_protection(self, user_id: str, order_id: str) -> dict[str, Any] | None:
        return self._call("policy.completed_price_protection", user_id=user_id, order_id=order_id).get("ticket")

    def issued_coupon(self, order_id: str) -> dict[str, Any] | None:
        return self._call("policy.issued_coupon", order_id=order_id).get("coupon")

    def verified_evidence(self, evidence_id: str, user_id: str, order_id: str) -> bool:
        return self._call("policy.verified_evidence", evidence_id=evidence_id, user_id=user_id, order_id=order_id).get("verified") is True

    def recover(self, user_id: str, request_key: str, name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        try:
            return self._call("finance.recover", user_id=user_id, request_key=request_key, name=name, args=args).get("result")
        except Exception as exc:
            raise MCPOutcomeUnknown("外部资金结果尚未确认，请人工核对渠道流水") from exc

    def _financial_write(self, tool: str, user_id: str, args: dict[str, Any], request_key: str | None) -> dict[str, Any]:
        if not request_key:
            raise MCPPortError("外部资金操作必须携带服务端持久幂等引用")
        try:
            return self._call(tool, user_id=user_id, request_key=request_key, args=args)
        except Exception:
            # 超时可能发生在渠道已记账之后。只查询原申请，绝不再次提交写操作。
            try:
                status = self.request_status(user_id, request_key)
                if status.get("found") and isinstance(status.get("result"), dict) and status.get("status") in ("SUCCEEDED", "FAILED", "PENDING_APPROVAL"):
                    return status["result"]
            except Exception:
                pass
            return {"executed": False, "status": "UNKNOWN", "result_unknown": True,
                    "decision_code": "EXTERNAL_OUTCOME_UNKNOWN", "request_key": request_key,
                    "message": "渠道结果尚未确认，已停止重试并等待对账。"}

    def refund(self, user_id: str, args: dict[str, Any], request_key: str | None) -> dict[str, Any]:
        return self._financial_write("finance.refund", user_id, args, request_key)

    def coupon(self, user_id: str, args: dict[str, Any], request_key: str | None) -> dict[str, Any]:
        return self._financial_write("finance.coupon", user_id, args, request_key)

    def request_status(self, user_id: str, request_key: str) -> dict[str, Any]:
        return self._call("finance.request_status", user_id=user_id, request_key=request_key)

    def create_pending(self, **kwargs: Any) -> dict[str, Any]:
        if not kwargs.get("request_key"):
            raise MCPPortError("外部审批必须携带服务端持久幂等引用")
        try:
            return self._call("finance.create_pending", **kwargs)
        except Exception as exc:
            try:
                status = self.request_status(str(kwargs["user_id"]), str(kwargs["request_key"]))
                result = status.get("result")
                if status.get("found") and status.get("status") == "PENDING_APPROVAL" and isinstance(result, dict) and result.get("approval_id") and result.get("ticket_id"):
                    return {**result, "request_key": kwargs["request_key"]}
            except Exception:
                pass
            raise MCPOutcomeUnknown("外部审批创建结果不明，等待原申请状态核验") from exc

    def list_approvals(self) -> list[dict[str, Any]]:
        return self._call("finance.list_approvals")["approvals"]

    def resolve_approval(self, approval_id: str, approve: bool, decision_note: str, internal_note: str) -> dict[str, Any]:
        # 审批编号是远端持久引用。网络故障后由商家查询原审批状态，不重复批准。
        from agent.disclosure import public_note
        try:
            return self._call("finance.resolve_approval", approval_id=approval_id, approve=approve,
                decision_note=public_note(decision_note), internal_note=internal_note)
        except Exception as exc:
            raise MCPOutcomeUnknown("审批执行结果不明，请先核对原审批及渠道流水") from exc
