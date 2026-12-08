"""SQLite 资金业务服务：稳定申请号、原子落库、业务防重、审批和可靠回执。

本地模拟支付在事务提交时完成。未来的外部支付适配器须增加处理中/未知与渠道核验，
不能将本模块的“未找到本地申请”作为外部支付未发生的证据。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from backend import config, db, policy

FINANCIAL_TOOLS = {"execute_refund", "issue_apology_coupon"}


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex.upper()}"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def cents(value: Any) -> int:
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError("金额必须是有限数字")
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def ensure_schema(db_path: Path) -> None:
    with db.get_connection(db_path) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS financial_requests (
                user_id TEXT NOT NULL,
                request_key TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                order_id TEXT NOT NULL,
                args_json TEXT NOT NULL,
                status TEXT NOT NULL,
                amount_cents INTEGER NOT NULL DEFAULT 0,
                approval_id TEXT,
                result_json TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(user_id, request_key)
            );
            CREATE TABLE IF NOT EXISTS financial_ledger (
                entry_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                request_key TEXT NOT NULL,
                order_id TEXT NOT NULL,
                action_kind TEXT NOT NULL,
                amount_cents INTEGER NOT NULL CHECK(amount_cents >= 0),
                business_receipt TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(user_id, request_key),
                UNIQUE(user_id, order_id, action_kind)
            );
        """)
        db.ensure_note_columns(conn)
        db.ensure_columns(conn, "orders", {"refunded_quantity": "INTEGER NOT NULL DEFAULT 0"})
        if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='evidence_uploads'").fetchone():
            db.ensure_columns(conn, "evidence_uploads", {"order_verified": "INTEGER NOT NULL DEFAULT 0"})
        # 保留原表与已有数据；新增字段均有安全默认值。
        for table, column, ddl in (
            ("approvals", "request_key", "TEXT"),
            ("approvals", "authorized_amount_cents", "INTEGER"),
            ("session_events", "source_key", "TEXT"),
        ):
            db.ensure_columns(conn, table, {column: ddl})
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_finance_approval_request ON approvals(user_id,request_key) WHERE request_key IS NOT NULL")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_session_event_source ON session_events(source_key) WHERE source_key IS NOT NULL")


def normalized_args(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    oid = str(args.get("order_id", "")).strip().upper()
    if tool == "execute_refund":
        qty = args.get("return_quantity")
        result = {"order_id": oid, "refund_type": str(args.get("refund_type", "")).strip(),
                  "return_quantity": int(qty) if qty is not None else None}
        reason = str(args.get("reason_type") or "no_reason").strip()
        if reason != "no_reason":
            result["reason_type"] = reason
        evidence_id = str(args.get("evidence_id") or "").strip().upper()
        if evidence_id:
            result["evidence_id"] = evidence_id
        return result
    return {"order_id": oid, "amount": cents(args.get("amount", 0)) / 100,
            "reason": str(args.get("reason", "")).strip()}


def _encode(args: dict[str, Any]) -> str:
    return json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _deny(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"executed": False, "decision_code": code, "message": message, **extra}


def _lookup(conn: sqlite3.Connection, user_id: str, key: str, tool: str,
            args: dict[str, Any]) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM financial_requests WHERE user_id=? AND request_key=?",
                       (user_id, key)).fetchone()
    if row is None:
        return None
    if row["tool_name"] != tool or row["args_json"] != _encode(args):
        return _deny("IDEMPOTENCY_KEY_CONFLICT", "同一申请编号不能用于不同业务参数。")
    if row["status"] in ("SUCCEEDED", "FAILED", "PENDING_APPROVAL", "REVIEW_REQUIRED"):
        return {**json.loads(row["result_json"]), "replayed": True, "request_key": key}
    return None


def get_result(user_id: str, request_key: str, tool_name: str, args: dict[str, Any],
               db_path: Path = db.DEFAULT_DB_PATH) -> dict[str, Any] | None:
    ensure_schema(db_path)
    with db.get_connection(db_path) as conn:
        return _lookup(conn, user_id, request_key, tool_name, normalized_args(tool_name, args))


def query_request(user_id: str, request_key: str, db_path: Path = db.DEFAULT_DB_PATH) -> dict[str, Any]:
    """按可信买家身份查询，仅读取可对外展示的状态与结果。"""
    ensure_schema(db_path)
    with db.get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM financial_requests WHERE user_id=? AND request_key=?",
                           (user_id, request_key)).fetchone()
        if row is None:
            return {"found": False, "status": "NOT_FOUND", "message": "未在当前账号下找到该申请。"}
        return {"found": True, "request_key": request_key, "status": row["status"],
                "order_id": row["order_id"], "amount_cents": row["amount_cents"],
                "result": json.loads(row["result_json"] or "{}")}


def _ensure_request(conn: sqlite3.Connection, user: str, key: str, tool: str,
                    args: dict[str, Any]) -> None:
    conn.execute("""INSERT OR IGNORE INTO financial_requests
        (user_id,request_key,tool_name,order_id,args_json,status,created_at,updated_at)
        VALUES (?,?,?,?,?,'READY',?,?)""", (user, key, tool, args["order_id"], _encode(args), _now(), _now()))


def _record_result(conn: sqlite3.Connection, user: str, key: str, result: dict[str, Any],
                   status: str, amount_cents: int = 0, approval_id: str | None = None) -> None:
    conn.execute("""UPDATE financial_requests SET status=?,result_json=?,amount_cents=?,
        approval_id=COALESCE(?,approval_id),updated_at=? WHERE user_id=? AND request_key=?""",
        (status, _encode(result), amount_cents, approval_id, _now(), user, key))


def _event(conn: sqlite3.Connection, user: str, session: str, source: str,
           kind: str, message: str) -> str:
    existing = conn.execute("SELECT event_id FROM session_events WHERE source_key=?", (source,)).fetchone()
    if existing:
        return existing["event_id"]
    event_id = _id("EVT")
    conn.execute("""INSERT INTO session_events
        (event_id,session_id,user_id,event_type,message,consumed,created_at,source_key)
        VALUES (?,?,?,?,?,0,?,?)""", (event_id, session, user, kind, message, _now(), source))
    return event_id


def _quote(conn: sqlite3.Connection, user: str, tool: str, args: dict[str, Any],
           path: Path) -> tuple[int, dict[str, Any] | None, dict[str, Any]]:
    oid = args["order_id"]
    order = db.get_order_detail(oid, user, path, connection=conn)
    if order is None:
        return 0, _deny("ORDER_NOT_FOUND_OR_UNAUTHORIZED", f"未在当前登录账号下找到订单 {oid}。"), {}
    if tool == "issue_apology_coupon":
        amount = cents(args["amount"])
        if not 0 < amount <= 10000:
            return 0, _deny("INVALID_COUPON_AMOUNT", "单张安抚优惠券面额须在 ¥1 ~ ¥100 之间。"), {}
        if not args["reason"]:
            return 0, _deny("MISSING_COUPON_REASON", "发放安抚券必须填写明确原因。"), {}
        existing = conn.execute("SELECT coupon_id FROM coupons WHERE order_id=? AND user_id=? AND coupon_type='安抚券'", (oid, user)).fetchone()
        if existing:
            return 0, _deny("DUPLICATE_COUPON_BLOCKED", f"订单 {oid} 已发放过安抚券。", existing_coupon_id=existing["coupon_id"]), {}
        return amount, None, {"limit_field": "auto_coupon_limit", "order": order}
    kind = args["refund_type"]
    if kind not in ("return_refund", "price_protection"):
        return 0, _deny("UNSUPPORTED_REFUND_TYPE", "不支持的退款类型。"), {}
    if kind == "return_refund":
        reason = args.get("reason_type", "no_reason")
        if reason not in ("no_reason", "quality_issue", "damaged_in_transit"):
            return 0, _deny("INVALID_REFUND_REASON", "不支持该售后原因。"), {}
        if reason != "no_reason":
            evidence_id = args.get("evidence_id", "")
            evidence_table = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='evidence_uploads'").fetchone()
            evidence = conn.execute("SELECT * FROM evidence_uploads WHERE evidence_id=? AND user_id=? AND order_id=?", (evidence_id, user, oid)).fetchone() if evidence_table else None
            if not evidence or not bool(evidence["order_verified"]):
                return 0, _deny("VERIFIED_EVIDENCE_REQUIRED", "请先选择当前订单上传图片凭证，待专员核验后办理。"), {}
        check = policy.evaluate_return_eligibility(oid, user, reason_type=reason, return_quantity=args["return_quantity"], db_path=path, connection=conn)
        field, amount_field = "auto_refund_limit", "refund_amount"
    else:
        existing = conn.execute("SELECT ticket_id FROM tickets WHERE order_id=? AND user_id=? AND ticket_type='价保退款' AND status='已完结'", (oid, user)).fetchone()
        if existing:
            return 0, _deny("DUPLICATE_PRICE_PROTECTION_BLOCKED", f"订单 {oid} 已办理过价保。", existing_ticket_id=existing["ticket_id"]), {}
        check = policy.evaluate_price_protection(oid, user, path, connection=conn)
        field, amount_field = "auto_price_protection_limit", "price_diff"
    if not check["eligible"]:
        return 0, _deny(check["decision_code"], check["explanation"], computed_amount=0.0), {}
    prior_amounts = [r["amount"] for r in conn.execute("""SELECT amount FROM tickets
        WHERE order_id=? AND user_id=? AND ticket_type IN ('退货退款','价保退款') AND status='已完结'""", (oid, user))]
    balance_check = policy.evaluate_refund_balance(order["paid_amount"], prior_amounts, check[amount_field])
    amount = balance_check["amount_cents"]
    if not balance_check["eligible"]:
        return 0, _deny(balance_check["decision_code"], "当前可退余额已变化，请重新核验退款方案。"), {}
    return amount, None, {"limit_field": field, "check": check, "order": order}


def _apply(conn: sqlite3.Connection, user: str, key: str, tool: str,
           args: dict[str, Any], amount: int, quote: dict[str, Any]) -> dict[str, Any]:
    oid, yuan = args["order_id"], amount / 100
    receipt, now = _id("CPN" if tool == "issue_apology_coupon" else "REF"), _now()
    kind = "apology_coupon" if tool == "issue_apology_coupon" else args["refund_type"]
    if kind == "return_refund":
        # 旧账本保留每单每 action_kind 唯一约束；用累计退货件数区分合法的后续部分退。
        returned_after = int(quote["order"].get("refunded_quantity") or 0) + int(quote["check"]["return_quantity"])
        ledger_kind = f"return_refund:{returned_after}"
    else:
        ledger_kind = kind
    # 申请级和业务级唯一约束都在资金变更的同一事务内。
    conn.execute("INSERT INTO financial_ledger VALUES (?,?,?,?,?,?,?,?)",
                 (_id("LED"), user, key, oid, ledger_kind, amount, receipt, now))
    if tool == "issue_apology_coupon":
        conn.execute("INSERT INTO coupons (coupon_id,order_id,user_id,coupon_type,amount,reason,created_at) VALUES (?,?,?,'安抚券',?,?,?)",
                     (receipt, oid, user, yuan, args["reason"], now))
        return {"executed": True, "decision_code": "COUPON_ISSUED", "coupon_id": receipt,
                "order_id": oid, "amount": yuan, "message": f"已为您的账号发放 ¥{yuan:.2f} 店铺安抚券（券号 {receipt}，关联订单 {oid}）。"}
    if kind == "return_refund":
        total_qty = int(quote["order"]["quantity"])
        new_status = "已退款" if returned_after == total_qty else "部分退款"
        changed = conn.execute("""UPDATE orders SET status=?, refunded_quantity=?
            WHERE order_id=? AND user_id=? AND refunded_quantity=? AND status NOT IN ('已退款','退款中')""",
            (new_status, returned_after, oid, user, returned_after - int(quote["check"]["return_quantity"]))).rowcount
        if changed != 1:
            raise RuntimeError("订单状态在退款事务中发生冲突")
        if quote["order"]["status"] == "待发货" and new_status == "已退款":
            conn.execute("UPDATE products SET stock=stock+? WHERE product_id=?", (total_qty, quote["order"]["product_id"]))
            conn.execute("UPDATE logistics SET status='已取消', latest_event='订单发货前取消，库存已回补', last_update=? WHERE order_id=?", (now, oid))
    ticket_type = "退货退款" if kind == "return_refund" else "价保退款"
    check = quote["check"]
    conn.execute("""INSERT INTO tickets
        (ticket_id,order_id,user_id,ticket_type,status,amount,summary,created_at)
        VALUES (?,?,?,?,'已完结',?,?,?)""",
        (receipt, oid, user, ticket_type, yuan, check.get("calculation_breakdown", check["explanation"]), now))
    return {"executed": True, "decision_code": "REFUND_EXECUTED", "ticket_id": receipt,
            "order_id": oid, "refund_type": kind, "refunded_amount": yuan,
            "gift_notice": check.get("gift_notice", ""),
            "message": f"已为订单 {oid} 办结{ticket_type} ¥{yuan:.2f}（流水号 {receipt}），款项将原路退回。"}


def submit(user_id: str, tool_name: str, args: dict[str, Any], request_key: str | None = None,
           approved_by_human: bool = False, db_path: Path = db.DEFAULT_DB_PATH) -> dict[str, Any]:
    ensure_schema(db_path)
    normalized = normalized_args(tool_name, args)
    key = request_key or _id("REQ")
    with db.get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = _lookup(conn, user_id, key, tool_name, normalized)
        if previous is not None:
            return previous
        _ensure_request(conn, user_id, key, tool_name, normalized)
        amount, denied, quote = _quote(conn, user_id, tool_name, normalized, db_path)
        if denied is None:
            cfg = config.get_policy_config(db_path, connection=conn)
            risk = db.get_user_risk_profile(user_id, db_path, connection=conn)
            # 兼容内部 Python 调用的人审标志；模型工具始终传 False，审批接口另行核验审批记录。
            if not approved_by_human and (quote.get("check", {}).get("requires_human_review", False)
                                         or (risk["is_high_risk"] and cfg.high_risk_always_manual)
                                         or amount > cents(getattr(cfg, quote["limit_field"]))):
                denied = _deny("REQUIRES_HUMAN_APPROVAL", "当前店铺规则需人工专员复核后办理。",
                               computed_amount=amount / 100, order_id=normalized["order_id"])
        result = denied or _apply(conn, user_id, key, tool_name, normalized, amount, quote)
        result = {**result, "request_key": key}
        status = "SUCCEEDED" if result.get("executed") else ("NEEDS_APPROVAL" if result["decision_code"] == "REQUIRES_HUMAN_APPROVAL" else "FAILED")
        _record_result(conn, user_id, key, result, status, amount)
        return result


def create_pending(*, session_id: str, user_id: str, order_id: str | None,
                   tool_name: str, tool_args: dict[str, Any], computed_amount: float,
                   audit_reason: str, rule_code: str, db_path: Path,
                   request_key: str | None = None) -> dict[str, Any]:
    ensure_schema(db_path)
    args = normalized_args(tool_name, tool_args)
    aid, ticket, now = _id("APR"), _id("TKT"), _now()
    key = request_key or f"approval:{aid}"
    with db.get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        prior = _lookup(conn, user_id, key, tool_name, args)
        if prior and prior.get("decision_code") == "IDEMPOTENCY_KEY_CONFLICT":
            raise ValueError(prior["message"])
        if prior and prior.get("status") != "PENDING_APPROVAL":
            raise ValueError("该申请已有确定结果，请查询原申请，不能覆盖为新的待审申请。")
        existing = conn.execute("""SELECT * FROM approvals WHERE user_id=? AND order_id=?
            AND tool_name=? AND status='PENDING' ORDER BY created_at LIMIT 1""",
            (user_id, args["order_id"], tool_name)).fetchone()
        if existing:
            if normalized_args(tool_name, json.loads(existing["tool_args_json"])) != args:
                raise ValueError("该订单已有不同方案待审，请先处理原申请。")
            aid, ticket, amount = existing["approval_id"], existing["ticket_id"], float(existing["computed_amount"])
        else:
            amount = cents(computed_amount) / 100
            conn.execute("INSERT INTO tickets (ticket_id,order_id,user_id,ticket_type,status,amount,summary,created_at) VALUES (?,?,?,?,'待处理',?,?,?)",
                         (ticket, args["order_id"], user_id, "退款审批" if tool_name == "execute_refund" else "安抚券审批", amount, audit_reason, now))
            conn.execute("""INSERT INTO approvals
                (approval_id,ticket_id,session_id,user_id,order_id,tool_name,tool_args_json,computed_amount,
                 audit_reason,rule_code,status,created_at,request_key,authorized_amount_cents)
                VALUES (?,?,?,?,?,?,?,?,?,?,'PENDING',?,?,?)""",
                (aid, ticket, session_id, user_id, args["order_id"], tool_name, _encode(args), amount,
                 audit_reason, rule_code, now, key, cents(amount)))
        _ensure_request(conn, user_id, key, tool_name, args)
        result = {"executed": False, "status": "PENDING_APPROVAL", "decision_code": "REQUIRES_HUMAN_APPROVAL",
                  "approval_id": aid, "ticket_id": ticket, "order_id": args["order_id"],
                  "computed_amount": amount, "message": f"申请已提交人工审核（审批单号：{aid}，工单号：{ticket}）。"}
        _record_result(conn, user_id, key, result, "PENDING_APPROVAL", cents(amount), aid)
        return {"created": existing is None, "already_pending": existing is not None,
                "approval_id": aid, "ticket_id": ticket, "order_id": args["order_id"],
                "computed_amount": amount, "status": "PENDING", "request_key": key}


def resolve_approval(approval_id: str, approve: bool, decision_note: str = "",
                     db_path: Path = db.DEFAULT_DB_PATH, public_note: str = "",
                     internal_note: str = "") -> dict[str, Any]:
    ensure_schema(db_path)
    aid, note = approval_id.strip().upper(), decision_note.strip()
    with db.get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM approvals WHERE approval_id=?", (aid,)).fetchone()
        if row is None:
            return {"ok": False, "decision_code": "APPROVAL_NOT_FOUND", "message": "未找到审批单。"}
        item = dict(row)
        if item["status"] != "PENDING":
            return {"ok": False, "decision_code": "APPROVAL_ALREADY_RESOLVED", "status": item["status"], "message": "该审批单已处理。"}
        user, tool = item["user_id"], item["tool_name"]
        if tool not in FINANCIAL_TOOLS:
            return {"ok": False, "decision_code": "UNSUPPORTED_APPROVAL_TOOL", "message": "不支持该审批操作。"}
        args = normalized_args(tool, json.loads(item["tool_args_json"]))
        key = item["request_key"] or f"approval:{aid}"
        _ensure_request(conn, user, key, tool, args)
        if approve:
            amount, denied, quote = _quote(conn, user, tool, args, db_path)
            authorized = item["authorized_amount_cents"]
            if authorized is None:
                authorized = cents(item["computed_amount"])
            if denied is None and amount != authorized:
                denied = _deny("APPROVAL_AMOUNT_CHANGED", "当前核算金额已变化，请重新确认并审核。")
            result = denied or _apply(conn, user, key, tool, args, amount, quote)
            status = "APPROVED" if result.get("executed") else ("REVIEW_REQUIRED" if result.get("decision_code") == "APPROVAL_AMOUNT_CHANGED" else "REJECTED")
        else:
            amount = 0
            status = "REJECTED"
            result = _deny("APPROVAL_REJECTED", "经人工复核暂不符合当前补贴或退款条件。")
        result["request_key"] = key
        message = (f"[审批回执] 您的申请（审批单 {aid}，订单 {item['order_id']}）"
                   + (f"已通过人工审核并办结：{result['message']}" if result.get("executed") else f"暂未办结：{result['message']}"))
        if public_note:
            message += f"（专员备注：{public_note}）"
        # 原始审核备注仅落审计；公开备注由会话适配层先做出站脱敏。
        conn.execute("""UPDATE approvals SET status=?,decision_note=?,execution_result_json=?,resolved_at=?,
            public_note=?,internal_note=? WHERE approval_id=? AND status='PENDING'""",
            (status, note, _encode(result), _now(), public_note, internal_note, aid))
        conn.execute("UPDATE tickets SET status=? WHERE ticket_id=?",
                     ("已批准" if status == "APPROVED" else "已拒绝", item["ticket_id"]))
        request_status = "SUCCEEDED" if result.get("executed") else ("REVIEW_REQUIRED" if status == "REVIEW_REQUIRED" else "FAILED")
        # 同一待审业务的并发提交引用可共同指向原审批，统一回填最终结果。
        conn.execute("""UPDATE financial_requests SET status=?,result_json=?,amount_cents=?,updated_at=?
            WHERE user_id=? AND (approval_id=? OR request_key=?)""",
            (request_status, _encode(result), amount, _now(), user, aid, key))
        event_type = "APPROVAL_APPROVED" if result.get("executed") else "APPROVAL_REJECTED"
        event_id = _event(conn, user, item["session_id"], f"approval:{aid}:resolved", event_type, message)
        return {"ok": True, "approval_id": aid, "status": status, "execution_result": result,
                "event_id": event_id, "receipt_message": message}
