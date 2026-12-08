"""backend/actions.py — L2/L3 电商业务写操作与数据库级幂等落库。

核心安全设计：
1. 身份零信任：所有写操作必须传入服务端可信 user_id，并在执行前校验订单归属。
2. 严禁外部传入退款金额：execute_refund 只接收 refund_type (return_refund / price_protection)，
   实际金额 100% 由 backend.policy 确定性现算。
3. 数据库级幂等防重：
   - 同订单不可重复全额退/部分退；
   - 同订单不可重复办理 7 天价保退差价；
   - 同订单同类型安抚券受 SQLite UNIQUE(order_id, coupon_type) 硬约束，限领 1 张；
   - 同订单已有未完结人工升级工单时直接复用，不刷屏建重单。
4. 纵深防御（Fail-Closed）：
   - 当 approved_by_human=False 时，自动校验 MerchantPolicyConfig（默认 ¥0）与用户风险画像；
   - 未获自动授权的资金操作绝不落库扣款，返回脱敏的 REQUIRES_HUMAN_APPROVAL，
     为 F-005（链式 Guardrail + 非阻塞 HITL 审批服务）做好无缝对接。
"""

from __future__ import annotations

import sqlite3
import json
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend import config, db, policy


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8].upper()}"


IDEMPOTENT_TOOLS = {"modify_shipping_address", "prepare_order_draft", "escalate_to_human"}
DRAFT_TTL = timedelta(minutes=15)


def _order_quote(unit_price: float, quantity: int, cfg: config.MerchantPolicyConfig) -> tuple[float, float, float]:
    original = Decimal(str(unit_price)) * quantity
    discount = Decimal(str(cfg.promo_discount)) if original >= Decimal(str(cfg.promo_threshold)) else Decimal("0")
    return float(original), float(discount), float(original - discount)


def _ensure_action_requests(db_path: Path) -> None:
    with db.get_connection(db_path) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS action_requests (
            user_id TEXT NOT NULL, request_key TEXT NOT NULL, tool_name TEXT NOT NULL,
            args_json TEXT NOT NULL, result_json TEXT NOT NULL, PRIMARY KEY(user_id,request_key))""")


def _normalize_action(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "modify_shipping_address":
        return {"order_id": str(args.get("order_id", "")).strip().upper(), "new_address": str(args.get("new_address", "")).strip()}
    if name == "prepare_order_draft":
        return {"product_id": str(args.get("product_id", "")).strip().upper(),
                "quantity": int(args.get("quantity", 1) or 1), "shipping_address": str(args.get("shipping_address", "")).strip()}
    if name == "escalate_to_human":
        return {"order_id": str(args.get("order_id") or "").strip().upper() or None,
                "summary": str(args.get("summary", "")).strip(), "suggested_plan": str(args.get("suggested_plan", "")).strip()}
    return {"draft_id": str(args["draft_id"]).strip().upper(), "approve": bool(args.get("approve", True)),
            "shipping_address": str(args.get("shipping_address") or "").strip()}


def _action_result(conn, user_id, key, name, args):
    row = conn.execute("SELECT * FROM action_requests WHERE user_id=? AND request_key=?", (user_id, key)).fetchone()
    if row is None:
        return None
    encoded = json.dumps(args, sort_keys=True, ensure_ascii=False)
    if row["tool_name"] != name or row["args_json"] != encoded:
        return {"executed": False, "decision_code": "IDEMPOTENCY_KEY_CONFLICT", "message": "同一请求编号不能用于不同业务参数。"}
    return {**json.loads(row["result_json"]), "replayed": True}


def get_write_result(user_id: str, key: str, name: str, args: dict[str, Any], db_path: Path) -> dict[str, Any] | None:
    _ensure_action_requests(db_path)
    with db.get_connection(db_path) as conn:
        return _action_result(conn, user_id, key, name, _normalize_action(name, args))


def _write(user_id: str, name: str, args: dict[str, Any], request_key: str | None, db_path: Path, handler) -> dict[str, Any]:
    _ensure_action_requests(db_path)
    if name in ("prepare_order_draft", "confirm_order_draft"):
        _ensure_order_drafts_table(db_path)
    key, args = request_key or _new_id("REQ"), _normalize_action(name, args)
    with db.get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = _action_result(conn, user_id, key, name, args)
        if previous is not None:
            return previous
        result = handler(connection=conn, **args, user_id=user_id, db_path=db_path)
        result["request_key"] = key
        conn.execute("INSERT INTO action_requests VALUES (?,?,?,?,?)", (user_id, key, name,
            json.dumps(args, sort_keys=True, ensure_ascii=False), json.dumps(result, ensure_ascii=False)))
        return result


def modify_shipping_address(order_id: str, user_id: str, new_address: str,
                            db_path: Path = db.DEFAULT_DB_PATH, request_key: str | None = None) -> dict[str, Any]:
    return _write(user_id, "modify_shipping_address", {"order_id": order_id, "new_address": new_address},
                  request_key, db_path, _modify_shipping_address)


def escalate_to_human(user_id: str, summary: str, order_id: str | None = None,
                      suggested_plan: str = "", db_path: Path = db.DEFAULT_DB_PATH,
                      request_key: str | None = None) -> dict[str, Any]:
    return _write(user_id, "escalate_to_human", {"order_id": order_id, "summary": summary, "suggested_plan": suggested_plan},
                  request_key, db_path, _escalate_to_human)


def prepare_order_draft(product_id: str, user_id: str, quantity: int = 1,
                        shipping_address: str = "", db_path: Path = db.DEFAULT_DB_PATH,
                        request_key: str | None = None) -> dict[str, Any]:
    return _write(user_id, "prepare_order_draft", {"product_id": product_id, "quantity": quantity, "shipping_address": shipping_address},
                  request_key, db_path, _prepare_order_draft)


def confirm_order_draft(draft_id: str, user_id: str, approve: bool = True,
                        shipping_address: str | None = None, db_path: Path = db.DEFAULT_DB_PATH,
                        request_key: str | None = None) -> dict[str, Any]:
    return _write(user_id, "confirm_order_draft", {"draft_id": draft_id, "approve": approve, "shipping_address": shipping_address},
                  request_key, db_path, _confirm_order_draft)


def _modify_shipping_address(
    order_id: str,
    user_id: str,
    new_address: str,
    db_path: Path = db.DEFAULT_DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """L2：修改待发货订单的收货地址。"""
    clean_addr = new_address.strip()
    if len(clean_addr) < 6:
        return {
            "executed": False,
            "decision_code": "INVALID_NEW_ADDRESS",
            "message": "新收货地址信息不完整，请提供包含省市区与详细门牌号的完整地址。",
        }

    check = policy.evaluate_address_modification(
        order_id=order_id, user_id=user_id, db_path=db_path, connection=connection
    )
    if not check["eligible"]:
        return {
            "executed": False,
            "decision_code": check["decision_code"],
            "message": check["explanation"],
        }

    oid = order_id.strip().upper()
    old_address = check["current_address"]
    if clean_addr == old_address:
        return {
            "executed": True,
            "decision_code": "ADDRESS_UNCHANGED_IDEMPOTENT",
            "order_id": oid,
            "shipping_address": clean_addr,
            "message": "新地址与原收货地址一致，无需重复修改。",
        }

    with db.get_connection(db_path, connection) as conn:
        updated = conn.execute(
            """
            UPDATE orders
            SET shipping_address = ?
            WHERE order_id = ? AND user_id = ? AND status = '待发货'
            """,
            (clean_addr, oid, user_id),
        ).rowcount

    if updated == 0:
        return {
            "executed": False,
            "decision_code": "ORDER_STATE_CHANGED_CONCURRENTLY",
            "message": "订单状态已变更，当前无法修改收货地址。",
        }

    return {
        "executed": True,
        "decision_code": "ADDRESS_MODIFIED",
        "order_id": oid,
        "old_address": old_address,
        "new_address": clean_addr,
        "message": f"订单 {oid} 收货地址已更新为：{clean_addr}。",
    }


def execute_refund(
    order_id: str, user_id: str, refund_type: str,
    return_quantity: int | None = None, approved_by_human: bool = False,
    db_path: Path = db.DEFAULT_DB_PATH, request_key: str | None = None,
    reason_type: str = "no_reason", evidence_id: str = "",
) -> dict[str, Any]:
    """兼容业务入口；资金事务和幂等结果统一由 finance 管理。"""
    from backend import finance
    return finance.submit(user_id, "execute_refund",
        {"order_id": order_id, "refund_type": refund_type, "return_quantity": return_quantity,
         "reason_type": reason_type, "evidence_id": evidence_id},
        request_key=request_key, approved_by_human=approved_by_human, db_path=db_path)


def issue_apology_coupon(
    order_id: str, user_id: str, amount: float, reason: str,
    approved_by_human: bool = False, db_path: Path = db.DEFAULT_DB_PATH,
    request_key: str | None = None,
) -> dict[str, Any]:
    from backend import finance
    return finance.submit(user_id, "issue_apology_coupon",
        {"order_id": order_id, "amount": amount, "reason": reason},
        request_key=request_key, approved_by_human=approved_by_human, db_path=db_path)


def _escalate_to_human(
    user_id: str,
    summary: str,
    order_id: str | None = None,
    suggested_plan: str = "",
    db_path: Path = db.DEFAULT_DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """L3：创建结构化人工升级工单（同订单未完结工单幂等复用）。"""
    clean_summary = summary.strip()
    if not clean_summary:
        return {
            "executed": False,
            "decision_code": "MISSING_ESCALATION_SUMMARY",
            "message": "转人工工单必须包含问题摘要。",
        }

    oid: str | None = None
    if order_id and order_id.strip():
        oid = order_id.strip().upper()
        order = db.get_order_detail(oid, user_id=user_id, db_path=db_path, connection=connection)
        if not order:
            return {
                "executed": False,
                "decision_code": "ORDER_NOT_FOUND_OR_UNAUTHORIZED",
                "message": f"未在当前登录账号下找到订单 {oid}，无法关联建单。",
            }

    clean_issue = clean_summary[:60]
    clean_reason = suggested_plan.strip()[:60]
    full_summary = f"问题：{clean_issue}"
    if clean_reason:
        full_summary += f" | 转人工原因：{clean_reason}"

    with db.get_connection(db_path, connection) as conn:
        if oid:
            existing = conn.execute(
                """
                SELECT ticket_id FROM tickets
                WHERE order_id = ? AND user_id = ? AND ticket_type = '人工升级' AND status = '待处理'
                """,
                (oid, user_id),
            ).fetchone()
            if existing:
                return {
                    "executed": True,
                    "decision_code": "ESCALATION_ALREADY_OPEN",
                    "ticket_id": existing["ticket_id"],
                    "order_id": oid,
                    "message": f"订单 {oid} 已有人工升级工单（单号 {existing['ticket_id']}）正在加急处理中，已为您同步最新备注。",
                }

        ticket_id = _new_id("ESC")
        conn.execute(
            """
            INSERT INTO tickets (ticket_id, order_id, user_id, ticket_type, status, amount, summary, created_at)
            VALUES (?, ?, ?, '人工升级', '待处理', 0.0, ?, ?)
            """,
            (ticket_id, oid, user_id, full_summary, _now_str()),
        )

    return {
        "executed": True,
        "decision_code": "ESCALATED_TO_HUMAN",
        "ticket_id": ticket_id,
        "order_id": oid,
        "message": f"已为您升级转接人工专员（工单号 {ticket_id}），已同步您刚才的全部排查信息，无需重复说明。",
    }


# ---------- 模拟下单：先出确认卡片，买家点击确认后真实扣库存建单 ----------

def _ensure_order_drafts_table(db_path: Path) -> None:
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS order_drafts (
                draft_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                product_id TEXT NOT NULL,
                product_name TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                unit_price REAL NOT NULL,
                original_amount REAL NOT NULL,
                coupon_discount REAL NOT NULL,
                paid_amount REAL NOT NULL,
                shipping_address TEXT NOT NULL,
                status TEXT NOT NULL,
                created_order_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                resolved_at TEXT
            )
            """
        )


def _get_default_user_address(user_id: str, db_path: Path, connection: sqlite3.Connection | None = None) -> str:
    with db.get_connection(db_path, connection) as conn:
        row = conn.execute(
            """
            SELECT shipping_address FROM orders
            WHERE user_id = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (user_id,),
        ).fetchone()
    return str(row["shipping_address"]) if row else "上海市浦东新区张江高科技园区科苑路88号"


def _prepare_order_draft(
    product_id: str,
    user_id: str,
    quantity: int = 1,
    shipping_address: str = "",
    db_path: Path = db.DEFAULT_DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """L2：生成待买家点击确认的下单草稿卡片（绝不替买家直接扣款下单）。"""
    if connection is None:
        _ensure_order_drafts_table(db_path)
    pid = product_id.strip().upper()
    qty = int(quantity)
    if qty <= 0 or qty > 20:
        return {
            "executed": False,
            "decision_code": "INVALID_ORDER_QUANTITY",
            "message": "单次下单数量须在 1 ~ 20 件之间。",
        }

    with db.get_connection(db_path, connection) as conn:
        prod = conn.execute(
            "SELECT * FROM products WHERE product_id = ?", (pid,)
        ).fetchone()
    if not prod:
        return {
            "executed": False,
            "decision_code": "PRODUCT_NOT_FOUND",
            "message": f"未找到商品编号 {pid}，请先调用 search_products 核实商品编号。",
        }

    stock = int(prod["stock"])
    if stock < qty:
        return {
            "executed": False,
            "decision_code": "INSUFFICIENT_STOCK",
            "available_stock": stock,
            "message": (
                f"抱歉，商品《{prod['name']}》当前库存为 {stock} 件，无法下单 {qty} 件。"
            ),
        }

    unit_price = float(prod["price"])
    cfg = config.get_policy_config(db_path, connection)
    original_amount, coupon_discount, paid_amount = _order_quote(unit_price, qty, cfg)
    address = shipping_address.strip() or _get_default_user_address(user_id, db_path, connection)

    draft_id = _new_id("DRF")
    now = _now_str()
    with db.get_connection(db_path, connection) as conn:
        conn.execute(
            """
            INSERT INTO order_drafts (
                draft_id, user_id, product_id, product_name, quantity,
                unit_price, original_amount, coupon_discount, paid_amount,
                shipping_address, status, created_order_id, created_at, resolved_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING_CONFIRM', '', ?, NULL)
            """,
            (
                draft_id,
                user_id,
                pid,
                prod["name"],
                qty,
                unit_price,
                original_amount,
                coupon_discount,
                paid_amount,
                address,
                now,
            ),
        )

    order_card = {
        "type": "order_draft",
        "draft_id": draft_id,
        "product_id": pid,
        "product_name": prod["name"],
        "quantity": qty,
        "unit_price": unit_price,
        "original_amount": original_amount,
        "coupon_discount": coupon_discount,
        "paid_amount": paid_amount,
        "shipping_address": address,
        "stock_remaining": stock,
        "status": "PENDING_CONFIRM",
        "order_id": "",
    }
    return {
        "executed": False,
        "status": "PENDING_USER_CONFIRM",
        "decision_code": "ORDER_DRAFT_READY",
        "order_card": order_card,
        "message": (
            f"已为您生成待确认订单卡片（草稿号 {draft_id}）：《{prod['name']}》x{qty}，"
            f"原价 ¥{original_amount:.2f}，满减优惠 ¥{coupon_discount:.2f}，实付 ¥{paid_amount:.2f}。"
            "请核对下方卡片中的商品和收货地址，点击【确认下单】即可完成模拟下单。"
        ),
    }


def _confirm_order_draft(
    draft_id: str,
    user_id: str,
    approve: bool = True,
    shipping_address: str | None = None,
    db_path: Path = db.DEFAULT_DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """买家点击前端订单卡片【确认下单】或【取消】后执行真实落库。"""
    if connection is None:
        _ensure_order_drafts_table(db_path)
    did = draft_id.strip().upper()

    with db.get_connection(db_path, connection) as conn:
        row = conn.execute(
            "SELECT * FROM order_drafts WHERE draft_id = ? AND user_id = ?",
            (did, user_id),
        ).fetchone()
    if not row:
        return {
            "ok": False,
            "decision_code": "DRAFT_NOT_FOUND_OR_UNAUTHORIZED",
            "message": f"未找到订单草稿 {did}。",
        }

    draft = dict(row)
    if draft["status"] != "PENDING_CONFIRM":
        return {
            "ok": False,
            "decision_code": "DRAFT_ALREADY_RESOLVED",
            "status": draft["status"],
            "message": f"该订单卡片已处理（当前状态：{draft['status']}），不可重复操作。",
        }

    now = _now_str()
    created_at = datetime.strptime(draft["created_at"], "%Y-%m-%d %H:%M:%S")
    if datetime.now() >= created_at + DRAFT_TTL:
        with db.get_connection(db_path, connection) as conn:
            conn.execute("UPDATE order_drafts SET status='EXPIRED',resolved_at=? WHERE draft_id=? AND user_id=? AND status='PENDING_CONFIRM'", (now, did, user_id))
        return {"ok": False, "decision_code": "DRAFT_EXPIRED", "status": "EXPIRED", "message": "订单草稿已超过 15 分钟，请重新生成并确认最新价格。"}
    if not approve:
        with db.get_connection(db_path, connection) as conn:
            conn.execute(
                "UPDATE order_drafts SET status = 'CANCELLED', resolved_at = ? WHERE draft_id = ?",
                (now, did),
            )
        card = {
            "type": "order_draft",
            "draft_id": did,
            "product_id": draft["product_id"],
            "product_name": draft["product_name"],
            "quantity": int(draft["quantity"]),
            "unit_price": float(draft["unit_price"]),
            "original_amount": float(draft["original_amount"]),
            "coupon_discount": float(draft["coupon_discount"]),
            "paid_amount": float(draft["paid_amount"]),
            "shipping_address": draft["shipping_address"],
            "status": "CANCELLED",
            "order_id": "",
        }
        return {
            "ok": True,
            "status": "CANCELLED",
            "order_card": card,
            "message": f"已取消订单草稿 {did}。",
        }

    final_addr = (shipping_address or "").strip() or draft["shipping_address"]
    if len(final_addr) < 6:
        return {
            "ok": False,
            "decision_code": "INVALID_NEW_ADDRESS",
            "message": "收货地址不完整，请填写省市区及详细门牌号。",
        }

    order_id = _new_id("ORD")
    tracking_no = _new_id("SF")

    with db.get_connection(db_path, connection) as conn:
        current = conn.execute("SELECT price FROM products WHERE product_id=?", (draft["product_id"],)).fetchone()
        if current is None:
            return {"ok": False, "decision_code": "PRODUCT_NOT_FOUND", "message": "商品已下架，请重新选购。"}
        cfg = config.get_policy_config(db_path, connection=conn)
        latest_quote = _order_quote(float(current["price"]), int(draft["quantity"]), cfg)
        stored_quote = (float(draft["original_amount"]), float(draft["coupon_discount"]), float(draft["paid_amount"]))
        if latest_quote != stored_quote:
            conn.execute("UPDATE order_drafts SET status='REQUOTE_REQUIRED',resolved_at=? WHERE draft_id=? AND user_id=?", (now, did, user_id))
            return {"ok": False, "decision_code": "DRAFT_PRICE_CHANGED", "status": "REQUOTE_REQUIRED", "latest_paid_amount": latest_quote[2], "message": "商品价格或促销规则已变化，请重新生成订单草稿后确认。"}
        # 原子扣减库存，防止并发超卖
        updated_stock = conn.execute(
            """
            UPDATE products
            SET stock = stock - ?
            WHERE product_id = ? AND stock >= ?
            """,
            (int(draft["quantity"]), draft["product_id"], int(draft["quantity"])),
        ).rowcount
        if updated_stock == 0:
            return {
                "ok": False,
                "decision_code": "INSUFFICIENT_STOCK",
                "message": f"抱歉，商品《{draft['product_name']}》库存不足，下单失败。",
            }

        db.ensure_columns(conn, "orders", {"promo_threshold_at_purchase": "REAL NOT NULL DEFAULT 500"})
        conn.execute(
            """
            INSERT INTO orders (
                order_id, user_id, product_id, quantity,
                original_amount, coupon_discount, paid_amount,
                has_gift, gift_desc, status, shipping_address,
                is_activated, created_at, delivered_at, promo_threshold_at_purchase
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, '', '待发货', ?, 0, ?, NULL, ?)
            """,
            (
                order_id,
                user_id,
                draft["product_id"],
                int(draft["quantity"]),
                float(draft["original_amount"]),
                float(draft["coupon_discount"]),
                float(draft["paid_amount"]),
                final_addr,
                now,
                cfg.promo_threshold,
            ),
        )
        conn.execute(
            """
            INSERT INTO logistics (tracking_no, order_id, carrier, status, last_update, latest_event, is_abnormal)
            VALUES (?, ?, '顺丰速运', '待揽收', ?, '新订单已确认，仓库正在安排配货打包', 0)
            """,
            (tracking_no, order_id, now),
        )
        conn.execute(
            """
            UPDATE order_drafts
            SET status = 'CONFIRMED', shipping_address = ?, created_order_id = ?, resolved_at = ?
            WHERE draft_id = ?
            """,
            (final_addr, order_id, now, did),
        )

    card = {
        "type": "order_draft",
        "draft_id": did,
        "product_id": draft["product_id"],
        "product_name": draft["product_name"],
        "quantity": int(draft["quantity"]),
        "unit_price": float(draft["unit_price"]),
        "original_amount": float(draft["original_amount"]),
        "coupon_discount": float(draft["coupon_discount"]),
        "paid_amount": float(draft["paid_amount"]),
        "shipping_address": final_addr,
        "status": "CONFIRMED",
        "order_id": order_id,
    }
    return {
        "ok": True,
        "status": "CONFIRMED",
        "order_id": order_id,
        "tracking_no": tracking_no,
        "order_card": card,
        "message": (
            f"[下单回执] 模拟下单成功！新订单号 {order_id}：《{draft['product_name']}》x{draft['quantity']}，"
            f"实付 ¥{float(draft['paid_amount']):.2f}，当前状态【待发货】，收货地址：{final_addr}。"
        ),
    }
