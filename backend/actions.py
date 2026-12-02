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
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from backend import config, db, policy


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8].upper()}"


def modify_shipping_address(
    order_id: str,
    user_id: str,
    new_address: str,
    db_path: Path = db.DEFAULT_DB_PATH,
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
        order_id=order_id, user_id=user_id, db_path=db_path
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

    with db.get_connection(db_path) as conn:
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
    order_id: str,
    user_id: str,
    refund_type: str,
    return_quantity: int | None = None,
    approved_by_human: bool = False,
    db_path: Path = db.DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """L2/L3：执行标准退货退款或 7 天价保退差价（不接受 LLM 传入金额）。

    refund_type:
      - "return_refund": 7 天无理由退货 / 待发货拦截取消
      - "price_protection": 7 天价保退差价
    """
    oid = order_id.strip().upper()
    if refund_type not in ("return_refund", "price_protection"):
        return {
            "executed": False,
            "decision_code": "UNSUPPORTED_REFUND_TYPE",
            "message": f"不支持的退款类型：{refund_type}。仅支持 return_refund 或 price_protection。",
        }

    # 1. 确定性业务规则与金额核算
    if refund_type == "return_refund":
        check = policy.evaluate_return_eligibility(
            order_id=oid,
            user_id=user_id,
            reason_type="no_reason",
            return_quantity=return_quantity,
            db_path=db_path,
        )
        if not check["eligible"]:
            return {
                "executed": False,
                "decision_code": check["decision_code"],
                "computed_amount": 0.0,
                "message": check["explanation"],
            }
        amount = float(check["refund_amount"])
        ticket_type = "退货退款"
        detail_note = check.get("calculation_breakdown", check["explanation"])
        gift_notice = check.get("gift_notice", "")
    else:
        check = policy.evaluate_price_protection(
            order_id=oid, user_id=user_id, db_path=db_path
        )
        if not check["eligible"]:
            return {
                "executed": False,
                "decision_code": check["decision_code"],
                "computed_amount": 0.0,
                "message": check["explanation"],
            }
        # 价保数据库级幂等：一单限保一次
        with db.get_connection(db_path) as conn:
            existing_pp = conn.execute(
                """
                SELECT ticket_id, amount FROM tickets
                WHERE order_id = ? AND user_id = ? AND ticket_type = '价保退款' AND status = '已完结'
                """,
                (oid, user_id),
            ).fetchone()
        if existing_pp:
            return {
                "executed": False,
                "decision_code": "DUPLICATE_PRICE_PROTECTION_BLOCKED",
                "existing_ticket_id": existing_pp["ticket_id"],
                "computed_amount": 0.0,
                "message": f"订单 {oid} 已办理过价保退款（单号 {existing_pp['ticket_id']}，已退 ¥{existing_pp['amount']:.2f}），每笔订单限享一次价保。",
            }
        amount = float(check["price_diff"])
        ticket_type = "价保退款"
        detail_note = check["explanation"]
        gift_notice = ""

    # 2. 纵深安全门禁（Fail-Closed：未人工批准时，检查商家动态额度与用户风险画像）
    if not approved_by_human:
        cfg = config.get_policy_config(db_path=db_path)
        risk = db.get_user_risk_profile(user_id, db_path=db_path)
        limit = (
            cfg.auto_refund_limit
            if refund_type == "return_refund"
            else cfg.auto_price_protection_limit
        )
        blocked_by_risk = risk["is_high_risk"] and cfg.high_risk_always_manual
        blocked_by_limit = amount > limit

        if blocked_by_risk or blocked_by_limit:
            return {
                "executed": False,
                "decision_code": "REQUIRES_HUMAN_APPROVAL",
                "order_id": oid,
                "refund_type": refund_type,
                "computed_amount": amount,
                "gift_notice": gift_notice,
                # 严禁向买家泄露 is_high_risk / 羊毛党 等内部风控标签！
                "message": (
                    f"订单 {oid} 核算可退金额 ¥{amount:.2f}，按当前店铺审核规则需由人工专员复核后办理，"
                    "系统未自动扣款。"
                ),
            }

    # 3. 真正落库执行退款（带状态前条件防并发重复退款）
    ticket_id = _new_id("REF")
    now = _now_str()

    with db.get_connection(db_path) as conn:
        if refund_type == "return_refund":
            order_row = conn.execute(
                "SELECT quantity, status FROM orders WHERE order_id = ? AND user_id = ?",
                (oid, user_id),
            ).fetchone()
            if not order_row or order_row["status"] in ("已退款", "退款中"):
                return {
                    "executed": False,
                    "decision_code": "ALREADY_REFUNDED_OR_IN_PROGRESS",
                    "computed_amount": 0.0,
                    "message": f"订单 {oid} 已在退款流程中或已完成退款，不可重复操作。",
                }
            # 整单退置为 已退款；部分退置为 退款中（或部分已退，这里保持已退款防二次误退，并在工单注明件数）
            new_status = "已退款"
            conn.execute(
                "UPDATE orders SET status = ? WHERE order_id = ? AND user_id = ?",
                (new_status, oid, user_id),
            )

        conn.execute(
            """
            INSERT INTO tickets (ticket_id, order_id, user_id, ticket_type, status, amount, summary, created_at)
            VALUES (?, ?, ?, ?, '已完结', ?, ?, ?)
            """,
            (ticket_id, oid, user_id, ticket_type, amount, detail_note, now),
        )

    return {
        "executed": True,
        "decision_code": "REFUND_EXECUTED",
        "ticket_id": ticket_id,
        "order_id": oid,
        "refund_type": refund_type,
        "refunded_amount": amount,
        "gift_notice": gift_notice,
        "message": f"已为订单 {oid} 办结{ticket_type} ¥{amount:.2f}（流水号 {ticket_id}），款项将原路退回。",
    }


def issue_apology_coupon(
    order_id: str,
    user_id: str,
    amount: float,
    reason: str,
    approved_by_human: bool = False,
    db_path: Path = db.DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """L2：为体验受损订单发放小额安抚券（数据库级唯一约束：一单限领 1 张）。"""
    oid = order_id.strip().upper()
    clean_amount = round(float(amount), 2)
    clean_reason = reason.strip()

    if clean_amount <= 0 or clean_amount > 100:
        return {
            "executed": False,
            "decision_code": "INVALID_COUPON_AMOUNT",
            "message": "单张安抚优惠券面额须在 ¥1 ~ ¥100 之间。",
        }
    if not clean_reason:
        return {
            "executed": False,
            "decision_code": "MISSING_COUPON_REASON",
            "message": "发放安抚券必须填写明确原因（如物流滞留异常）。",
        }

    # 1. 校验订单归属（防 IDOR）
    order = db.get_order_detail(oid, user_id=user_id, db_path=db_path)
    if not order:
        return {
            "executed": False,
            "decision_code": "ORDER_NOT_FOUND_OR_UNAUTHORIZED",
            "message": f"未在当前登录账号下找到订单 {oid}。",
        }

    # 2. 先查是否已发放过（幂等校验）
    with db.get_connection(db_path) as conn:
        existing = conn.execute(
            "SELECT coupon_id, amount FROM coupons WHERE order_id = ? AND coupon_type = '安抚券'",
            (oid,),
        ).fetchone()
    if existing:
        return {
            "executed": False,
            "decision_code": "DUPLICATE_COUPON_BLOCKED",
            "existing_coupon_id": existing["coupon_id"],
            "message": f"订单 {oid} 已发放过安抚券（券号 {existing['coupon_id']}，面额 ¥{existing['amount']:.2f}），同一订单限领 1 张。",
        }

    # 3. 纵深安全门禁（Fail-Closed）
    if not approved_by_human:
        cfg = config.get_policy_config(db_path=db_path)
        risk = db.get_user_risk_profile(user_id, db_path=db_path)
        if (risk["is_high_risk"] and cfg.high_risk_always_manual) or (
            clean_amount > cfg.auto_coupon_limit
        ):
            return {
                "executed": False,
                "decision_code": "REQUIRES_HUMAN_APPROVAL",
                "order_id": oid,
                "computed_amount": clean_amount,
                "message": (
                    f"申请为订单 {oid} 发放 ¥{clean_amount:.2f} 安抚券，当前店铺规则需人工复核后发放。"
                ),
            }

    # 4. 落库（由 SQLite UNIQUE(order_id, coupon_type) 兜底并发防重）
    coupon_id = _new_id("CPN")
    now = _now_str()
    try:
        with db.get_connection(db_path) as conn:
            conn.execute(
                """
                INSERT INTO coupons (coupon_id, order_id, user_id, coupon_type, amount, reason, created_at)
                VALUES (?, ?, ?, '安抚券', ?, ?, ?)
                """,
                (coupon_id, oid, user_id, clean_amount, clean_reason, now),
            )
    except sqlite3.IntegrityError:
        return {
            "executed": False,
            "decision_code": "DUPLICATE_COUPON_BLOCKED",
            "message": f"订单 {oid} 已发放过安抚券，不可重复领取。",
        }

    return {
        "executed": True,
        "decision_code": "COUPON_ISSUED",
        "coupon_id": coupon_id,
        "order_id": oid,
        "amount": clean_amount,
        "message": f"已为您的账号发放 ¥{clean_amount:.2f} 店铺安抚券（券号 {coupon_id}，关联订单 {oid}）。",
    }


def escalate_to_human(
    user_id: str,
    summary: str,
    order_id: str | None = None,
    suggested_plan: str = "",
    db_path: Path = db.DEFAULT_DB_PATH,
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
        order = db.get_order_detail(oid, user_id=user_id, db_path=db_path)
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

    with db.get_connection(db_path) as conn:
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


def _get_default_user_address(user_id: str, db_path: Path) -> str:
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT shipping_address FROM orders
            WHERE user_id = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (user_id,),
        ).fetchone()
    return str(row["shipping_address"]) if row else "上海市浦东新区张江高科技园区科苑路88号"


def prepare_order_draft(
    product_id: str,
    user_id: str,
    quantity: int = 1,
    shipping_address: str = "",
    db_path: Path = db.DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """L2：生成待买家点击确认的下单草稿卡片（绝不替买家直接扣款下单）。"""
    _ensure_order_drafts_table(db_path)
    pid = product_id.strip().upper()
    qty = int(quantity)
    if qty <= 0 or qty > 20:
        return {
            "executed": False,
            "decision_code": "INVALID_ORDER_QUANTITY",
            "message": "单次下单数量须在 1 ~ 20 件之间。",
        }

    with db.get_connection(db_path) as conn:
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
    original_amount = round(unit_price * qty, 2)
    # 复用店铺统一满 500 减 100 促销规则（确定性计算）
    coupon_discount = 100.0 if original_amount >= policy.PROMO_COUPON_THRESHOLD else 0.0
    paid_amount = round(original_amount - coupon_discount, 2)
    address = shipping_address.strip() or _get_default_user_address(user_id, db_path)

    draft_id = _new_id("DRF")
    now = _now_str()
    with db.get_connection(db_path) as conn:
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


def confirm_order_draft(
    draft_id: str,
    user_id: str,
    approve: bool = True,
    shipping_address: str | None = None,
    db_path: Path = db.DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """买家点击前端订单卡片【确认下单】或【取消】后执行真实落库。"""
    _ensure_order_drafts_table(db_path)
    did = draft_id.strip().upper()

    with db.get_connection(db_path) as conn:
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
    if not approve:
        with db.get_connection(db_path) as conn:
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

    with db.get_connection(db_path) as conn:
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

        conn.execute(
            """
            INSERT INTO orders (
                order_id, user_id, product_id, quantity,
                original_amount, coupon_discount, paid_amount,
                has_gift, gift_desc, status, shipping_address,
                is_activated, created_at, delivered_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, '', '待发货', ?, 0, ?, NULL)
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
