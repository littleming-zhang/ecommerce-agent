"""agent/guardrail.py — 可插拔链式风控中间件（F-005）。

设计亮点（开闭原则：对新风控规则开放，对核心引擎修改关闭）：
1. 每条风控规则实现 GuardrailRule 协议（返回 None 表示放行到下一条；返回 GuardrailDecision 表示短路裁决）。
2. 双文案输出：
   - user_safe_message：返回给 LLM 用来安抚买家（严禁含“高风险 / 羊毛党 / 退货率”等内部标签）；
   - audit_reason：写入商家后台审批工单（如实展示触发的规则、退货率、超额细节，供人工快速决策）。
3. 以后新增“单日退款频次限制”“大促期间全人工审”等新需求，只需写一个新 Rule 类挂进 GuardrailChain，
   agent/loop.py 零改动！
"""

from __future__ import annotations

import math

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from integrations.ports import CommerceAdapter, get_adapter

GuardrailAction = Literal["ALLOW", "REQUIRE_APPROVAL", "DENY"]

FINANCIAL_TOOLS = {"execute_refund", "issue_apology_coupon"}


@dataclass
class GuardrailContext:
    """在规则链各节点之间传递的共享评估上下文（避免重复查库/重复算金额）。"""

    user_id: str
    session_id: str
    db_path: Path
    tool_name: str
    args: dict[str, Any]
    adapter: CommerceAdapter | None = None
    order_id: str | None = None
    computed_amount: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GuardrailDecision:
    action: GuardrailAction
    rule_code: str
    user_safe_message: str
    audit_reason: str
    computed_amount: float = 0.0
    order_id: str | None = None


class GuardrailRule(Protocol):
    name: str

    def evaluate(self, gctx: GuardrailContext) -> GuardrailDecision | None:
        """返回 None 表示当前规则放行，继续下一条；返回 GuardrailDecision 表示立即裁决。"""
        ...


class FinancialEligibilityAndAmountRule:
    """规则 1：前置校验资金类工具的客观资格、IDOR 归属、金额精算与业务级防重。

    不合格的请求（如已激活耳机无理由、跨账号订单、已退款/已领券）直接 DENY，
    绝不给商家后台制造垃圾待审工单！
    """

    name = "financial_eligibility_and_amount"

    def evaluate(self, gctx: GuardrailContext) -> GuardrailDecision | None:
        if gctx.tool_name not in FINANCIAL_TOOLS:
            return None

        oid = str(gctx.args.get("order_id", "")).strip().upper()
        gctx.order_id = oid or None

        if gctx.tool_name == "execute_refund":
            refund_type = str(gctx.args.get("refund_type", "")).strip()
            if refund_type not in ("return_refund", "price_protection"):
                return GuardrailDecision(
                    action="DENY",
                    rule_code="UNSUPPORTED_REFUND_TYPE",
                    user_safe_message=f"不支持的退款类型：{refund_type}。",
                    audit_reason=f"非法退款类型参数：{refund_type}",
                    order_id=oid,
                )

            if refund_type == "return_refund":
                reason = str(gctx.args.get("reason_type") or "no_reason").strip()
                if reason not in ("no_reason", "quality_issue", "damaged_in_transit"):
                    return GuardrailDecision("DENY", "INVALID_REFUND_REASON", "不支持该售后原因。", "非法售后原因", order_id=oid)
                if reason != "no_reason":
                    eid = str(gctx.args.get("evidence_id") or "").strip().upper()
                    if not gctx.adapter.policy.verified_evidence(eid, gctx.user_id, oid):
                        return GuardrailDecision("DENY", "VERIFIED_EVIDENCE_REQUIRED", "请先选择当前订单上传图片凭证。", "缺少当前买家与订单匹配的已验证凭证", order_id=oid)
                    gctx.extra["force_approval"] = True
                raw_qty = gctx.args.get("return_quantity")
                qty: int | None = None
                if raw_qty is not None and raw_qty != "":
                    if isinstance(raw_qty, bool):
                        return GuardrailDecision(
                            action="DENY",
                            rule_code="INVALID_RETURN_QUANTITY",
                            user_safe_message="退货件数必须是正整数，请核对后重试。",
                            audit_reason=f"非法退货件数参数（布尔值）：{raw_qty!r}",
                            order_id=oid,
                        )
                    try:
                        parsed_float = float(raw_qty)
                        if not math.isfinite(parsed_float) or parsed_float != int(parsed_float) or int(parsed_float) <= 0:
                            raise ValueError("must be positive integer")
                        qty = int(parsed_float)
                    except (TypeError, ValueError):
                        return GuardrailDecision(
                            action="DENY",
                            rule_code="INVALID_RETURN_QUANTITY",
                            user_safe_message="退货件数必须是正整数，请核对后重试。",
                            audit_reason=f"非法退货件数参数：{raw_qty!r}",
                            order_id=oid,
                        )
                check = gctx.adapter.policy.return_eligibility(
                    order_id=oid,
                    user_id=gctx.user_id,
                    reason_type=reason,
                    return_quantity=qty,
                )
                if not check["eligible"]:
                    return GuardrailDecision(
                        action="DENY",
                        rule_code=check["decision_code"],
                        user_safe_message=check["explanation"],
                        audit_reason=f"退货规则前置拦截({check['decision_code']}): {check['explanation']}",
                        order_id=oid,
                    )
                gctx.computed_amount = float(check["refund_amount"])
                gctx.extra["gift_notice"] = check.get("gift_notice", "")
                gctx.extra["limit_field"] = "auto_refund_limit"
                return None

            # price_protection
            check = gctx.adapter.policy.price_protection(order_id=oid, user_id=gctx.user_id)
            if not check["eligible"]:
                return GuardrailDecision(
                    action="DENY",
                    rule_code=check["decision_code"],
                    user_safe_message=check["explanation"],
                    audit_reason=f"价保规则前置拦截({check['decision_code']}): {check['explanation']}",
                    order_id=oid,
                )
            # 检查是否已经办结过价保（一单限一次）
            existing_pp = gctx.adapter.policy.completed_price_protection(gctx.user_id, oid)
            if existing_pp:
                msg = (
                    f"订单 {oid} 已办理过价保退款（单号 {existing_pp['ticket_id']}，"
                    f"已退 ¥{existing_pp['amount']:.2f}），每笔订单限享一次价保。"
                )
                return GuardrailDecision(
                    action="DENY",
                    rule_code="DUPLICATE_PRICE_PROTECTION_BLOCKED",
                    user_safe_message=msg,
                    audit_reason=f"重复价保拦截：{msg}",
                    order_id=oid,
                )
            gctx.computed_amount = float(check["price_diff"])
            gctx.extra["limit_field"] = "auto_price_protection_limit"
            return None

        # issue_apology_coupon
        try:
            amount = round(float(gctx.args.get("amount", 0)), 2)
        except (TypeError, ValueError):
            amount = 0.0
        reason = str(gctx.args.get("reason", "")).strip()

        if not math.isfinite(amount) or amount <= 0 or amount > 100:
            return GuardrailDecision(
                action="DENY",
                rule_code="INVALID_COUPON_AMOUNT",
                user_safe_message="单张安抚优惠券面额须在 ¥1 ~ ¥100 之间。",
                audit_reason=f"非法安抚券面额：{amount}",
                order_id=oid,
            )
        if not reason:
            return GuardrailDecision(
                action="DENY",
                rule_code="MISSING_COUPON_REASON",
                user_safe_message="发放安抚券必须填写明确原因。",
                audit_reason="缺少安抚券发放原因",
                order_id=oid,
            )
        order = gctx.adapter.commerce.get_order(oid, gctx.user_id)
        if not order:
            return GuardrailDecision(
                action="DENY",
                rule_code="ORDER_NOT_FOUND_OR_UNAUTHORIZED",
                user_safe_message=f"未在当前登录账号下找到订单 {oid}。",
                audit_reason=f"跨账号或不存在订单发券拦截：{oid}",
                order_id=oid,
            )
        existing_cpn = gctx.adapter.policy.issued_coupon(oid)
        if existing_cpn:
            msg = f"订单 {oid} 已发放过安抚券（券号 {existing_cpn['coupon_id']}），同一订单限领 1 张。"
            return GuardrailDecision(
                action="DENY",
                rule_code="DUPLICATE_COUPON_BLOCKED",
                user_safe_message=msg,
                audit_reason=f"重复安抚券拦截：{msg}",
                order_id=oid,
            )

        gctx.computed_amount = amount
        gctx.extra["limit_field"] = "auto_coupon_limit"
        return None


class PendingApprovalDedupRule:
    """规则 2：同订单已有 PENDING 审批单时直接幂等拦截，防止重复建单或并发双退。"""

    name = "pending_approval_dedup"

    def evaluate(self, gctx: GuardrailContext) -> GuardrailDecision | None:
        if gctx.tool_name not in FINANCIAL_TOOLS or not gctx.order_id:
            return None

        existing = gctx.adapter.policy.pending_approval(
            user_id=gctx.user_id,
            order_id=gctx.order_id,
            tool_name=gctx.tool_name,
        )
        if not existing:
            return None

        return GuardrailDecision(
            action="DENY",
            rule_code="APPROVAL_ALREADY_PENDING",
            user_safe_message=(
                f"订单 {gctx.order_id} 已有待审核申请（审批单 {existing['approval_id']}，"
                f"工单 {existing['ticket_id']}）正在加急处理中，无需重复提交；"
                "审核期间您随时可以继续咨询其他商品或订单问题。"
            ),
            audit_reason=f"同订单已有待审审批单 {existing['approval_id']}，阻断重复提交。",
            computed_amount=float(existing["computed_amount"]),
            order_id=gctx.order_id,
        )


class HighRiskUserRule:
    """规则 3：高风险账号无视商家自动放行额度，强制转人工审批（且对买家彻底脱敏）。"""

    name = "high_risk_user"

    def evaluate(self, gctx: GuardrailContext) -> GuardrailDecision | None:
        if gctx.tool_name not in FINANCIAL_TOOLS:
            return None

        cfg = gctx.adapter.policy.merchant_config()
        if not cfg["high_risk_always_manual"]:
            return None

        risk = gctx.adapter.policy.risk_profile(gctx.user_id)
        if not risk["is_high_risk"]:
            return None

        return GuardrailDecision(
            action="REQUIRE_APPROVAL",
            rule_code="HIGH_RISK_USER_MANUAL_REVIEW",
            # 脱敏买家文案：绝不暴露“高风险/羊毛党/退货率”！
            user_safe_message=(
                f"订单 {gctx.order_id} 的申请（核算金额 ¥{gctx.computed_amount:.2f}）"
                "已提交人工专员加急复核，审核期间您随时可以继续咨询其他商品或订单问题。"
            ),
            # 真实商家审计原因：清清楚楚告诉人工为什么拦下来
            audit_reason=(
                f"触发高风险账号强制人工复核（用户 {gctx.user_id}，历史退货率 {risk['return_rate']:.0%}），"
                f"操作 {gctx.tool_name}，系统核算金额 ¥{gctx.computed_amount:.2f}。"
            ),
            computed_amount=gctx.computed_amount,
            order_id=gctx.order_id,
        )


class MerchantLimitRule:
    """规则 4：读取商家动态策略配置（默认 Fail-Closed ¥0），超额一律转人工审批。"""

    name = "merchant_dynamic_limit"

    def evaluate(self, gctx: GuardrailContext) -> GuardrailDecision | None:
        if gctx.tool_name not in FINANCIAL_TOOLS:
            return None

        cfg = gctx.adapter.policy.merchant_config()
        limit_field = str(gctx.extra.get("limit_field", "auto_refund_limit"))
        limit = float(cfg.get(limit_field, 0.0))
        if gctx.extra.get("force_approval"):
            return GuardrailDecision(
                action="REQUIRE_APPROVAL", rule_code="EVIDENCE_REQUIRES_HUMAN_REVIEW",
                user_safe_message="图片凭证已关联申请，需由售后专员核验后办理。",
                audit_reason="质量或破损申请：图片仅作待核验凭证，必须人工审查，额度不自动放行。",
                computed_amount=gctx.computed_amount, order_id=gctx.order_id,
            )

        if gctx.computed_amount <= limit and gctx.computed_amount > 0:
            return None

        return GuardrailDecision(
            action="REQUIRE_APPROVAL",
            rule_code="AMOUNT_EXCEEDS_MERCHANT_LIMIT",
            user_safe_message=(
                f"订单 {gctx.order_id} 的申请（核算金额 ¥{gctx.computed_amount:.2f}）"
                "按当前店铺审核规则已提交人工专员加急复核，审核期间您随时可以继续咨询其他商品或订单问题。"
            ),
            audit_reason=(
                f"金额 ¥{gctx.computed_amount:.2f} 超过商家当前自动放行额度 ¥{limit:.2f}"
                f"（配置项：{limit_field}），需人工审批。"
            ),
            computed_amount=gctx.computed_amount,
            order_id=gctx.order_id,
        )


class GuardrailChain:
    """可插拔风控规则链：按顺序执行，命中 DENY 或 REQUIRE_APPROVAL 立即短路返回。"""

    def __init__(self, rules: list[GuardrailRule] | None = None) -> None:
        self._rules: list[GuardrailRule] = list(rules) if rules is not None else []

    def add_rule(self, rule: GuardrailRule) -> None:
        """动态挂载新风控规则（支持未来未知业务红线零侵入扩展）。"""
        self._rules.append(rule)

    def evaluate(
        self,
        tool_name: str,
        args: dict[str, Any],
        user_id: str,
        session_id: str,
        db_path: Path,
        adapter: CommerceAdapter | None = None,
    ) -> GuardrailDecision:
        gctx = GuardrailContext(
            user_id=user_id,
            session_id=session_id,
            db_path=db_path,
            tool_name=tool_name,
            args=args,
            adapter=adapter or get_adapter(db_path),
        )
        for rule in self._rules:
            decision = rule.evaluate(gctx)
            if decision is not None:
                return decision

        return GuardrailDecision(
            action="ALLOW",
            rule_code="ALLOWED",
            user_safe_message="",
            audit_reason="全部风控规则校验通过",
            computed_amount=gctx.computed_amount,
            order_id=gctx.order_id,
        )


def build_default_guardrail_chain() -> GuardrailChain:
    """默认四段式风控链：客观资格/金额 → 待审去重 → 高风险强制人工 → 商家动态额度。"""
    return GuardrailChain(
        rules=[
            FinancialEligibilityAndAmountRule(),
            PendingApprovalDedupRule(),
            HighRiskUserRule(),
            MerchantLimitRule(),
        ]
    )
