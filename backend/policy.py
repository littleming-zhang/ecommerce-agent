"""backend/policy.py — 3C 电商确定性业务规则引擎。

架构边界（严格对齐 DESIGN.md v1.1）：
- 本模块只负责【客观业务事实与确定性数学计算】：
  1. 退换货 / 质保 / 物流异常资格判定（7 天时限、3C 激活、私人定制、1 年质保、已退款防重）
  2. 满减拆单部分退款与赠品提醒的精确计算（绝不让大模型心算！）
  3. 7 天价保资格与精确差价计算
  4. 待发货改地址资格判定
- 本模块【不】决定“是否自动退款”或“高风险账号拦截”，也不输出任何内部风控标签（is_high_risk）；
  资金放权额度与账号风控策略留给 F-004（商家动态配置）与 F-005（Guardrail 风控链）处理，保持高内聚低耦合。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import sqlite3
from pathlib import Path
from typing import Any

from backend import config, db

# 店铺公开的客观售后规则常量
NO_REASON_RETURN_DAYS = 7
PRICE_PROTECTION_DAYS = 7
PROMO_COUPON_THRESHOLD = 500.0  # 满 500 减 100 促销门槛（用于部分拆单退款重算）


def evaluate_refund_balance(paid_amount: Any, prior_amounts: list[Any], requested_amount: Any) -> dict[str, Any]:
    """跨退款类型的累计金额硬约束，调用方在同一写事务中提供当前流水快照。"""
    def as_cents(value: Any) -> int:
        number = Decimal(str(value))
        if not number.is_finite():
            raise ValueError("金额必须是有限数字")
        return int((number * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    remaining = max(0, as_cents(paid_amount) - sum(as_cents(x) for x in prior_amounts))
    amount = as_cents(requested_amount)
    return {"eligible": 0 < amount <= remaining, "remaining_cents": remaining,
            "amount_cents": amount, "decision_code": "REFUND_WITHIN_BALANCE" if 0 < amount <= remaining else "REFUND_BALANCE_EXCEEDED"}


def _days_since(iso_ts: str | None) -> int | None:
    if not iso_ts:
        return None
    dt = datetime.strptime(iso_ts, "%Y-%m-%d %H:%M:%S")
    return max(0, (datetime.now() - dt).days)


def calculate_refund_amount(
    order: dict[str, Any],
    return_quantity: int,
) -> dict[str, Any]:
    """确定性计算全额退款或部分拆单（含满减优惠回扣）的精确可退金额。

    重点防坑场景（ORD-1003）：
    - 买 2 件 ¥399（原价 ¥798），用满 500 减 100 券实付 ¥698。
    - 若退 2 件（全退）：退实付 ¥698.00。
    - 若只退 1 件：剩余 1 件原价 ¥399 < ¥500，不再满足满减门槛，
      需扣回满减优惠 ¥100，应退 698 - 399 = ¥299.00（绝不是 698/2 = ¥349！）。
    """
    total_qty = int(order["quantity"])
    original_amount = Decimal(str(order["original_amount"]))
    coupon_discount = Decimal(str(order["coupon_discount"]))
    paid_amount = Decimal(str(order["paid_amount"]))
    promo_threshold = Decimal(str(order.get("promo_threshold_at_purchase") or PROMO_COUPON_THRESHOLD))
    has_gift = bool(order["has_gift"])
    gift_desc = str(order.get("gift_desc") or "")

    if return_quantity == total_qty:
        breakdown = f"整单退货 {total_qty} 件，按实际支付金额全额退款 ¥{paid_amount:.2f}。"
        if coupon_discount > 0:
            breakdown += f"（下单使用优惠券 ¥{coupon_discount:.2f} 不折现）"
        gift_notice = (
            f"本单包含赠品（{gift_desc}），整单退货须将赠品一并完好退回。"
            if has_gift
            else ""
        )
        return {
            "return_quantity": return_quantity,
            "refund_amount": float(paid_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "promo_clawback": 0.0,
            "calculation_breakdown": breakdown,
            "gift_notice": gift_notice,
        }

    # 部分拆单退货计算
    unit_original = original_amount / total_qty
    remaining_qty = total_qty - return_quantity
    remaining_original = (unit_original * remaining_qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    if coupon_discount > 0 and remaining_original < promo_threshold:
        refund_amount = max(Decimal("0"), (paid_amount - remaining_original).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        breakdown = (
            f"部分退货 {return_quantity}/{total_qty} 件：保留 {remaining_qty} 件原价 ¥{remaining_original:.2f}，"
            f"低于满 ¥{promo_threshold:.0f} 减 ¥{coupon_discount:.0f} 门槛，需扣回满减优惠 ¥{coupon_discount:.2f}，"
            f"实际应退 ¥{paid_amount:.2f} - ¥{remaining_original:.2f} = ¥{refund_amount:.2f}。"
        )
        promo_clawback = coupon_discount
    else:
        refund_amount = (paid_amount * Decimal(return_quantity) / total_qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        breakdown = (
            f"部分退货 {return_quantity}/{total_qty} 件：按实付比例核算可退 ¥{refund_amount:.2f}。"
        )
        promo_clawback = 0.0

    gift_notice = (
        f"本单包含赠品（{gift_desc}）；部分退货后若剩余金额不满足活动赠品门槛，需退回赠品或按赠品规则扣减。"
        if has_gift
        else ""
    )

    return {
        "return_quantity": return_quantity,
        "refund_amount": float(refund_amount),
        "promo_clawback": float(promo_clawback),
        "calculation_breakdown": breakdown,
        "gift_notice": gift_notice,
    }


def evaluate_return_eligibility(
    order_id: str,
    user_id: str,
    reason_type: str = "no_reason",
    return_quantity: int | None = None,
    db_path: Path = db.DEFAULT_DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """确定性校验订单退换货 / 质保 / 物流异常理赔资格，并计算精确退款金额。

    reason_type:
      - "no_reason": 7 天无理由退货 / 发货前取消
      - "quality_issue": 商品质量或功能故障（质保期内换新/保修）
      - "damaged_in_transit": 物流破损或疑似丢件
    """
    order = db.get_order_detail(order_id, user_id=user_id, db_path=db_path, connection=connection)
    if not order:
        return {
            "found": False,
            "eligible": False,
            "decision_code": "ORDER_NOT_FOUND_OR_UNAUTHORIZED",
            "explanation": f"未在当前登录账号下找到订单 {order_id}，请核对订单号。",
        }

    status = order["status"]
    total_qty = int(order["quantity"])
    already_returned = int(order.get("refunded_quantity") or 0)
    qty = (total_qty - already_returned) if return_quantity is None else int(return_quantity)

    # 0. 防重复退款：已退款或退款中直接拦截
    if status in ("已退款", "退款中"):
        return {
            "found": True,
            "eligible": False,
            "decision_code": "ALREADY_REFUNDED_OR_IN_PROGRESS",
            "order_status": status,
            "refund_amount": 0.0,
            "explanation": f"订单 {order['order_id']} 当前状态为【{status}】，不可重复申请退货或退款。",
        }

    remaining_qty = total_qty - already_returned
    # 部分退货按剩余可退件数核验，避免再次退同一件。
    if qty <= 0 or qty > remaining_qty:
        return {
            "found": True,
            "eligible": False,
            "decision_code": "INVALID_RETURN_QUANTITY",
            "order_quantity": total_qty,
            "refund_amount": 0.0,
            "explanation": f"退货件数不合法：当前剩余可退 {remaining_qty} 件，请求退货 {qty} 件。",
        }

    # 1. 待发货订单：发货前拦截取消（仅支持整单取消）
    if status == "待发货":
        if qty < total_qty:
            return {
                "found": True,
                "eligible": False,
                "decision_code": "PARTIAL_CANCEL_BEFORE_SHIP_NOT_SUPPORTED",
                "refund_amount": 0.0,
                "explanation": "待发货订单暂不支持拆单部分取消，建议整单取消后重新下单。",
            }
        calc = calculate_refund_amount(order, total_qty)
        return {
            "found": True,
            "eligible": True,
            "decision_code": "CANCEL_BEFORE_SHIP",
            "order_status": status,
            "requires_human_review": False,
            **calc,
            "suggested_action": "订单尚未发出，支持发货前拦截取消并全额退款。",
            "explanation": "订单处于待发货状态，符合发货前取消条件。",
        }

    # 2. 运输中订单：区分物流滞留/破损异常与正常派送
    if status == "运输中":
        if order["logistics_is_abnormal"]:
            calc = calculate_refund_amount(order, total_qty)
            return {
                "found": True,
                "eligible": True,
                "decision_code": "LOGISTICS_ABNORMAL_ESCALATE",
                "order_status": status,
                "requires_human_review": True,
                **calc,
                "suggested_action": "物流已确认滞留/异常，建议升级人工专员核实快递丢件破损，并安排优先补发或全额退款。",
                "explanation": f"物流异常：{order['logistics_latest_event']}",
            }
        return {
            "found": True,
            "eligible": False,
            "decision_code": "IN_TRANSIT_WAIT_OR_REJECT",
            "order_status": status,
            "refund_amount": 0.0,
            "suggested_action": "包裹正在正常运输途中，如需退货可在快递派送时当面拒收，退回后原路退款。",
            "explanation": "订单处于正常运输途中，暂不支持直接按已签收退货处理。",
        }

    # 3. 已签收订单：按诉求类型分别校验
    days_delivered = _days_since(order["delivered_at"])
    warranty_days = int(order["warranty_days"])

    if reason_type == "no_reason":
        # 3.1 商品属性不支持 7 天无理由（如私人定制品 ORD-1008）
        if not order["supports_7day_no_reason"]:
            return {
                "found": True,
                "eligible": False,
                "decision_code": "PRODUCT_NOT_SUPPORT_NO_REASON",
                "days_since_delivered": days_delivered,
                "refund_amount": 0.0,
                "suggested_action": (
                    f"该商品为特殊/定制品类，不支持 7 天无理由退货。"
                    f"如存在商品质量问题，在 {warranty_days} 天质保期内可提供凭证申请质保处理。"
                ),
                "explanation": f"商品《{order['product_name']}》不支持 7 天无理由退货。",
            }

        # 3.2 超过 7 天无理由时效（区分仍在质保期内 vs 已过保）
        return_days = config.get_policy_config(db_path, connection).return_window_days
        if days_delivered is not None and days_delivered > return_days:
            in_warranty = days_delivered <= warranty_days
            alt_tip = (
                f"若商品存在质量/功能故障，仍在 {warranty_days} 天质保期内，可走免费保修或换新。"
                if in_warranty
                else f"同时已超出 {warranty_days} 天免费质保期，如有硬件故障可引导至官方付费维修服务。"
            )
            return {
                "found": True,
                "eligible": False,
                "decision_code": "EXCEEDED_7DAY_WINDOW",
                "days_since_delivered": days_delivered,
                "in_warranty": in_warranty,
                "refund_amount": 0.0,
                "suggested_action": f"已签收 {days_delivered} 天，超出 {return_days} 天无理由时限。{alt_tip}",
                "explanation": f"订单已签收 {days_delivered} 天，超过 {return_days} 天无理由退货期。",
            }

        # 3.3 3C 激活不可无理由（如耳机/平板 ORD-1002 / ORD-1004 / ORD-1010）
        if order["activation_voids_return"] and order["is_activated"]:
            return {
                "found": True,
                "eligible": False,
                "decision_code": "ACTIVATED_3C_NO_REASON_DENIED",
                "days_since_delivered": days_delivered,
                "refund_amount": 0.0,
                "suggested_action": (
                    "该 3C 设备已完成联网激活，根据国家三包与平台规则不支持 7 天无理由退货。"
                    "若因降价考虑退货，建议立即调用 check_price_protection 核查 7 天价保；"
                    "若存在质量故障，可走 1 年质保检测。"
                ),
                "explanation": f"商品《{order['product_name']}》已激活，不符合 7 天无理由退货条件。",
            }

        # 3.4 客观符合 7 天无理由（精确算出全退或满减拆单金额）
        calc = calculate_refund_amount(order, already_returned + qty)
        if already_returned:
            with db.get_connection(db_path, connection) as conn:
                prior = conn.execute("SELECT COALESCE(SUM(amount),0) FROM tickets WHERE order_id=? AND user_id=? AND ticket_type='退货退款' AND status='已完结'", (order_id, user_id)).fetchone()[0]
            calc["refund_amount"] = float(Decimal(str(calc["refund_amount"])) - Decimal(str(prior)))
            calc["return_quantity"] = qty
            calc["calculation_breakdown"] += f" 本次新增退 {qty} 件，扣除此前已退 ¥{float(prior):.2f}，本次可退 ¥{calc['refund_amount']:.2f}。"
        return {
            "found": True,
            "eligible": True,
            "decision_code": "NO_REASON_ELIGIBLE",
            "days_since_delivered": days_delivered,
            "requires_human_review": False,
            **calc,
            "suggested_action": "客观规则校验通过，符合 7 天无理由退货条件。",
            "explanation": (
                f"已签收 {days_delivered} 天、商品未激活，{calc['calculation_breakdown']}"
            ),
        }

    if reason_type in ("quality_issue", "damaged_in_transit"):
        if days_delivered is not None and days_delivered <= warranty_days:
            calc = calculate_refund_amount(order, already_returned + qty)
            if already_returned:
                with db.get_connection(db_path, connection) as conn:
                    prior = conn.execute("SELECT COALESCE(SUM(amount),0) FROM tickets WHERE order_id=? AND user_id=? AND ticket_type='退货退款' AND status='已完结'", (order_id, user_id)).fetchone()[0]
                calc["refund_amount"] = float(Decimal(str(calc["refund_amount"])) - Decimal(str(prior)))
                calc["return_quantity"] = qty
            return {
                "found": True,
                "eligible": True,
                "decision_code": "WARRANTY_OR_DAMAGE_CLAIM",
                "days_since_delivered": days_delivered,
                "warranty_days": warranty_days,
                "requires_human_review": True,  # 质量/破损理赔需人工核验故障视频或照片凭证
                **calc,
                "suggested_action": (
                    "在质保/理赔有效期内，请引导买家提供故障视频或破损照片凭证，"
                    "并转人工售后审核办理换新、维修或退款。"
                ),
                "explanation": f"已签收 {days_delivered} 天（在 {warranty_days} 天质保期内），支持走质保/破损理赔流程。",
            }
        return {
            "found": True,
            "eligible": False,
            "decision_code": "OUT_OF_WARRANTY",
            "days_since_delivered": days_delivered,
            "warranty_days": warranty_days,
            "refund_amount": 0.0,
            "suggested_action": (
                f"订单已签收 {days_delivered} 天，超出 {warranty_days} 天免费质保期，"
                "无法免费退换，可为买家提供官方售后付费维修渠道指引。"
            ),
            "explanation": f"已签收 {days_delivered} 天，超出 {warranty_days} 天质保期。",
        }

    return {
        "found": True,
        "eligible": False,
        "decision_code": "UNKNOWN_REASON_TYPE",
        "refund_amount": 0.0,
        "explanation": f"不支持的售后原因类型：{reason_type}。",
    }


def evaluate_price_protection(
    order_id: str,
    user_id: str,
    db_path: Path = db.DEFAULT_DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """确定性校验 7 天价保资格并计算精确差价。"""
    order = db.get_order_detail(order_id, user_id=user_id, db_path=db_path, connection=connection)
    if not order:
        return {
            "found": False,
            "eligible": False,
            "decision_code": "ORDER_NOT_FOUND_OR_UNAUTHORIZED",
            "price_diff": 0.0,
            "explanation": f"未在当前登录账号下找到订单 {order_id}。",
        }

    status = order["status"]
    if status in ("已退款", "退款中"):
        return {
            "found": True,
            "eligible": False,
            "decision_code": "ALREADY_REFUNDED_OR_IN_PROGRESS",
            "price_diff": 0.0,
            "explanation": f"订单状态为【{status}】，不支持申请价保。",
        }

    if status == "待发货":
        return {
            "found": True,
            "eligible": False,
            "decision_code": "NOT_SHIPPED_USE_CANCEL_INSTEAD",
            "price_diff": 0.0,
            "explanation": "订单尚未发货，如遇降价建议直接取消订单按最新价重拍。",
        }

    days_delivered = _days_since(order["delivered_at"])
    if days_delivered is not None and days_delivered > PRICE_PROTECTION_DAYS:
        return {
            "found": True,
            "eligible": False,
            "decision_code": "EXCEEDED_PRICE_PROTECTION_WINDOW",
            "days_since_delivered": days_delivered,
            "price_diff": 0.0,
            "explanation": f"订单已签收 {days_delivered} 天，超过 {PRICE_PROTECTION_DAYS} 天价保周期。",
        }

    paid_amount = float(order["paid_amount"])
    current_decimal = (Decimal(str(order["current_price"])) * int(order["quantity"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    current_total = float(current_decimal)
    diff = float((Decimal(str(paid_amount)) - current_decimal).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    if diff <= 0:
        return {
            "found": True,
            "eligible": False,
            "decision_code": "NO_PRICE_DROP",
            "paid_amount": paid_amount,
            "current_total": current_total,
            "price_diff": 0.0,
            "explanation": f"当前同规格总价 ¥{current_total:.2f} 未低于您的实付金额 ¥{paid_amount:.2f}，暂无价保差价。",
        }

    return {
        "found": True,
        "eligible": True,
        "decision_code": "PRICE_PROTECTION_ELIGIBLE",
        "days_since_delivered": days_delivered,
        "paid_amount": paid_amount,
        "current_total": current_total,
        "price_diff": diff,
        "explanation": (
            f"商品《{order['product_name']}》实付 ¥{paid_amount:.2f}，当前售价 ¥{current_total:.2f}，"
            f"在 {PRICE_PROTECTION_DAYS} 天价保期内，精确可退差价 ¥{diff:.2f}。"
        ),
    }


def evaluate_address_modification(
    order_id: str,
    user_id: str,
    db_path: Path = db.DEFAULT_DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """确定性校验订单是否支持直接修改收货地址（仅待发货允许）。"""
    order = db.get_order_detail(order_id, user_id=user_id, db_path=db_path, connection=connection)
    if not order:
        return {
            "found": False,
            "eligible": False,
            "decision_code": "ORDER_NOT_FOUND_OR_UNAUTHORIZED",
            "explanation": f"未在当前登录账号下找到订单 {order_id}。",
        }

    if order["status"] == "待发货":
        return {
            "found": True,
            "eligible": True,
            "decision_code": "ADDRESS_MODIFIABLE",
            "current_address": order["shipping_address"],
            "explanation": "订单尚未发货，符合直接修改收货地址条件。",
        }

    return {
        "found": True,
        "eligible": False,
        "decision_code": "ADDRESS_NOT_MODIFIABLE",
        "current_status": order["status"],
        "explanation": (
            f"订单当前状态为【{order['status']}】，已发出无法直接修改系统地址，"
            "需联系快递尝试拦截转寄（可能产生转寄费）。"
        ),
    }
