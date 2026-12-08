"""默认 SQLite 沙盒实现：把现有后端封装为可替换业务端口。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from backend import actions, config, db, finance, policy, retriever


class SQLiteSandboxAdapter:
    replay_missing_safe = True
    def __init__(self, db_path: Path = db.DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        self.commerce = self
        self.policy = self
        self.finance = self

    def search_products(self, keyword: str, max_price: float | None, in_stock_only: bool) -> dict[str, Any]:
        return retriever.retrieve_products_hybrid(keyword=keyword, max_price=max_price,
            in_stock_only=in_stock_only, db_path=self.db_path)

    def search_knowledge_base(self, query: str, category: str | None, product_id: str | None, top_k: int) -> dict[str, Any]:
        from backend.kb_retriever import search_knowledge_base
        return search_knowledge_base(query, category=category, product_id=product_id, top_k=top_k,
                                     use_dense=True, db_path=self.db_path)

    def filter_products(self, max_price: float | None, in_stock_only: bool) -> list[dict[str, Any]]:
        return db.filter_products_sql(max_price=max_price, in_stock_only=in_stock_only, db_path=self.db_path)

    def list_orders(self, user_id: str) -> list[dict[str, Any]]:
        return db.list_user_orders(user_id, self.db_path)

    def get_order(self, order_id: str, user_id: str) -> dict[str, Any] | None:
        return db.get_order_detail(order_id, user_id, self.db_path)

    def modify_address(self, order_id: str, user_id: str, new_address: str, request_key: str | None) -> dict[str, Any]:
        return actions.modify_shipping_address(order_id, user_id, new_address, self.db_path, request_key)

    def prepare_draft(self, product_id: str, user_id: str, quantity: int, shipping_address: str, request_key: str | None) -> dict[str, Any]:
        return actions.prepare_order_draft(product_id, user_id, quantity, shipping_address, self.db_path, request_key)

    def confirm_draft(self, draft_id: str, user_id: str, approve: bool, shipping_address: str, request_key: str | None) -> dict[str, Any]:
        return actions.confirm_order_draft(draft_id, user_id, approve, shipping_address, self.db_path, request_key)

    def escalate(self, user_id: str, summary: str, order_id: str | None, suggested_plan: str, request_key: str | None) -> dict[str, Any]:
        return actions.escalate_to_human(user_id, summary, order_id, suggested_plan, self.db_path, request_key)

    def recover_action(self, user_id: str, request_key: str, name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        return actions.get_write_result(user_id, request_key, name, args, self.db_path)

    def return_eligibility(self, order_id: str, user_id: str, reason_type: str, return_quantity: int | None) -> dict[str, Any]:
        return policy.evaluate_return_eligibility(order_id, user_id, reason_type, return_quantity, self.db_path)

    def price_protection(self, order_id: str, user_id: str) -> dict[str, Any]:
        return policy.evaluate_price_protection(order_id, user_id, self.db_path)

    def address_modification(self, order_id: str, user_id: str) -> dict[str, Any]:
        return policy.evaluate_address_modification(order_id, user_id, self.db_path)

    def merchant_config(self) -> dict[str, Any]:
        return config.get_policy_config(self.db_path).to_dict()

    def risk_profile(self, user_id: str) -> dict[str, Any]:
        return db.get_user_risk_profile(user_id, self.db_path)

    def pending_approval(self, user_id: str, order_id: str, tool_name: str) -> dict[str, Any] | None:
        finance.ensure_schema(self.db_path)
        with db.get_connection(self.db_path) as conn:
            row = conn.execute("""SELECT * FROM approvals WHERE user_id=? AND order_id=?
                AND tool_name=? AND status='PENDING' ORDER BY created_at DESC LIMIT 1""",
                (user_id, order_id.strip().upper(), tool_name)).fetchone()
            return dict(row) if row else None

    def completed_price_protection(self, user_id: str, order_id: str) -> dict[str, Any] | None:
        with db.get_connection(self.db_path) as conn:
            row = conn.execute("SELECT ticket_id,amount FROM tickets WHERE user_id=? AND order_id=? AND ticket_type='价保退款' AND status='已完结'", (user_id, order_id)).fetchone()
            return dict(row) if row else None

    def issued_coupon(self, order_id: str) -> dict[str, Any] | None:
        with db.get_connection(self.db_path) as conn:
            row = conn.execute("SELECT coupon_id,amount FROM coupons WHERE order_id=? AND coupon_type='安抚券'", (order_id,)).fetchone()
            return dict(row) if row else None

    def verified_evidence(self, evidence_id: str, user_id: str, order_id: str) -> bool:
        with db.get_connection(self.db_path) as conn:
            exists = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='evidence_uploads'").fetchone()
            if not exists:
                return False
            db.ensure_columns(conn, "evidence_uploads", {"order_verified": "INTEGER NOT NULL DEFAULT 0"})
            return conn.execute("SELECT 1 FROM evidence_uploads WHERE evidence_id=? AND user_id=? AND order_id=? AND order_verified=1", (evidence_id, user_id, order_id)).fetchone() is not None

    def recover(self, user_id: str, request_key: str, name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        return finance.get_result(user_id, request_key, name, args, self.db_path)

    def refund(self, user_id: str, args: dict[str, Any], request_key: str | None) -> dict[str, Any]:
        return actions.execute_refund(args["order_id"], user_id, args["refund_type"],
            return_quantity=args.get("return_quantity"), reason_type=args.get("reason_type", "no_reason"),
            evidence_id=args.get("evidence_id", ""), db_path=self.db_path, request_key=request_key)

    def coupon(self, user_id: str, args: dict[str, Any], request_key: str | None) -> dict[str, Any]:
        return actions.issue_apology_coupon(args["order_id"], user_id, args["amount"], args["reason"],
            db_path=self.db_path, request_key=request_key)

    def request_status(self, user_id: str, request_key: str) -> dict[str, Any]:
        return finance.query_request(user_id, request_key, self.db_path)

    def create_pending(self, **kwargs: Any) -> dict[str, Any]:
        return finance.create_pending(**{**kwargs, "db_path": self.db_path})

    def list_approvals(self) -> list[dict[str, Any]]:
        finance.ensure_schema(self.db_path)
        with db.get_connection(self.db_path) as conn:
            rows = conn.execute("SELECT * FROM approvals ORDER BY created_at DESC").fetchall()
            return [{**dict(row), "tool_args": json.loads(row["tool_args_json"] or "{}")} for row in rows]

    def resolve_approval(self, approval_id: str, approve: bool, decision_note: str, internal_note: str) -> dict[str, Any]:
        from agent.disclosure import public_note
        return finance.resolve_approval(approval_id, approve, decision_note, self.db_path,
            public_note=public_note(decision_note), internal_note=internal_note)
