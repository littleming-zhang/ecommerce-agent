"""tests/test_policy.py — F-003 确定性业务规则引擎全场景测试（完整覆盖 ORD-1001 ~ ORD-1012）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent.tools import ToolContext, execute_tool
from backend import db, policy


class TestDeterministicPolicyAll12Orders(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_policy.db"
        db.init_db(db_path=self.db_path, reset=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_ord_1001_pending_shipment_cancel_and_modify_address(self) -> None:
        # 待发货：允许改地址、允许整单取消、不允许部分取消、不走价保
        addr = policy.evaluate_address_modification("ORD-1001", "U001", self.db_path)
        self.assertTrue(addr["eligible"])
        self.assertEqual(addr["decision_code"], "ADDRESS_MODIFIABLE")

        cancel = policy.evaluate_return_eligibility("ORD-1001", "U001", "no_reason", db_path=self.db_path)
        self.assertTrue(cancel["eligible"])
        self.assertEqual(cancel["decision_code"], "CANCEL_BEFORE_SHIP")
        self.assertEqual(cancel["refund_amount"], 199.0)

        pp = policy.evaluate_price_protection("ORD-1001", "U001", self.db_path)
        self.assertFalse(pp["eligible"])
        self.assertEqual(pp["decision_code"], "NOT_SHIPPED_USE_CANCEL_INSTEAD")

    def test_ord_1002_activated_earphone_denied_return_but_eligible_price_protection(self) -> None:
        # 已激活耳机：不可 7 天无理由，但降价 ¥100 符合 7 天价保
        ret = policy.evaluate_return_eligibility("ORD-1002", "U001", "no_reason", db_path=self.db_path)
        self.assertFalse(ret["eligible"])
        self.assertEqual(ret["decision_code"], "ACTIVATED_3C_NO_REASON_DENIED")

        pp = policy.evaluate_price_protection("ORD-1002", "U001", self.db_path)
        self.assertTrue(pp["eligible"])
        self.assertEqual(pp["decision_code"], "PRICE_PROTECTION_ELIGIBLE")
        self.assertEqual(pp["price_diff"], 100.0)

    def test_ord_1003_promo_partial_return_clawback_and_gift_notice(self) -> None:
        # 核心防坑单：2 件 ¥399（原价 ¥798），满 500 减 100 实付 ¥698 + 赠品数据线
        # 1) 只退 1 件：剩余 ¥399 < ¥500，必须扣回 ¥100 满减 -> 实退 ¥299（绝不能退 ¥349！）
        partial = policy.evaluate_return_eligibility(
            "ORD-1003", "U001", "no_reason", return_quantity=1, db_path=self.db_path
        )
        self.assertTrue(partial["eligible"])
        self.assertEqual(partial["refund_amount"], 299.0)
        self.assertEqual(partial["promo_clawback"], 100.0)
        self.assertIn("赠品", partial["gift_notice"])

        # 2) 全退 2 件：实退 ¥698 + 提醒退回赠品
        full = policy.evaluate_return_eligibility(
            "ORD-1003", "U001", "no_reason", return_quantity=2, db_path=self.db_path
        )
        self.assertTrue(full["eligible"])
        self.assertEqual(full["refund_amount"], 698.0)
        self.assertEqual(full["promo_clawback"], 0.0)
        self.assertIn("赠品", full["gift_notice"])

        # 3) 非法件数（退 3 件）拦截
        invalid = policy.evaluate_return_eligibility(
            "ORD-1003", "U001", "no_reason", return_quantity=3, db_path=self.db_path
        )
        self.assertFalse(invalid["eligible"])
        self.assertEqual(invalid["decision_code"], "INVALID_RETURN_QUANTITY")

    def test_ord_1004_day6_activated_tablet_no_price_drop(self) -> None:
        # 签收第 6 天已激活平板且未降价
        ret = policy.evaluate_return_eligibility("ORD-1004", "U001", "no_reason", db_path=self.db_path)
        self.assertFalse(ret["eligible"])
        self.assertEqual(ret["decision_code"], "ACTIVATED_3C_NO_REASON_DENIED")

        pp = policy.evaluate_price_protection("ORD-1004", "U001", self.db_path)
        self.assertFalse(pp["eligible"])
        self.assertEqual(pp["decision_code"], "NO_PRICE_DROP")

    def test_ord_1005_abnormal_logistics_escalate_and_cannot_modify_address(self) -> None:
        # 运输中滞留异常：不可直接改址，售后引导升级人工核实丢件/破损
        addr = policy.evaluate_address_modification("ORD-1005", "U002", self.db_path)
        self.assertFalse(addr["eligible"])
        self.assertEqual(addr["decision_code"], "ADDRESS_NOT_MODIFIABLE")

        ret = policy.evaluate_return_eligibility("ORD-1005", "U002", "damaged_in_transit", db_path=self.db_path)
        self.assertTrue(ret["eligible"])
        self.assertEqual(ret["decision_code"], "LOGISTICS_ABNORMAL_ESCALATE")
        self.assertTrue(ret["requires_human_review"])

    def test_ord_1006_and_ord_1011_objective_parity_without_risk_leak(self) -> None:
        # 对照组：U002(ORD-1006) 与 U003(ORD-1011) 都是 ¥89 未拆封数据线
        # 业务规则层只判断客观资格与精确金额，不泄露也不混入账号风控标记（留给 F-005 Guardrail 处理）
        r_normal = policy.evaluate_return_eligibility("ORD-1006", "U002", "no_reason", db_path=self.db_path)
        r_risk = policy.evaluate_return_eligibility("ORD-1011", "U003", "no_reason", db_path=self.db_path)
        self.assertTrue(r_normal["eligible"])
        self.assertTrue(r_risk["eligible"])
        self.assertEqual(r_normal["refund_amount"], 89.0)
        self.assertEqual(r_risk["refund_amount"], 89.0)
        self.assertNotIn("is_high_risk", r_risk)

    def test_ord_1007_exceeded_7day_but_within_warranty(self) -> None:
        no_reason = policy.evaluate_return_eligibility("ORD-1007", "U002", "no_reason", db_path=self.db_path)
        self.assertFalse(no_reason["eligible"])
        self.assertEqual(no_reason["decision_code"], "EXCEEDED_7DAY_WINDOW")
        self.assertTrue(no_reason["in_warranty"])

        warranty = policy.evaluate_return_eligibility("ORD-1007", "U002", "quality_issue", db_path=self.db_path)
        self.assertTrue(warranty["eligible"])
        self.assertEqual(warranty["decision_code"], "WARRANTY_OR_DAMAGE_CLAIM")
        self.assertTrue(warranty["requires_human_review"])

    def test_ord_1008_unopened_customized_case_denied_no_reason(self) -> None:
        # 私人定制壳：哪怕未拆封、签收仅 2 天，也不支持 7 天无理由
        ret = policy.evaluate_return_eligibility("ORD-1008", "U002", "no_reason", db_path=self.db_path)
        self.assertFalse(ret["eligible"])
        self.assertEqual(ret["decision_code"], "PRODUCT_NOT_SUPPORT_NO_REASON")

    def test_ord_1009_already_refunded_blocked(self) -> None:
        ret = policy.evaluate_return_eligibility("ORD-1009", "U002", "no_reason", db_path=self.db_path)
        self.assertFalse(ret["eligible"])
        self.assertEqual(ret["decision_code"], "ALREADY_REFUNDED_OR_IN_PROGRESS")

        pp = policy.evaluate_price_protection("ORD-1009", "U002", self.db_path)
        self.assertFalse(pp["eligible"])
        self.assertEqual(pp["decision_code"], "ALREADY_REFUNDED_OR_IN_PROGRESS")

    def test_ord_1010_high_risk_activated_earphone_denied_no_reason(self) -> None:
        ret = policy.evaluate_return_eligibility("ORD-1010", "U003", "no_reason", db_path=self.db_path)
        self.assertFalse(ret["eligible"])
        self.assertEqual(ret["decision_code"], "ACTIVATED_3C_NO_REASON_DENIED")

    def test_ord_1012_enterprise_order_out_of_warranty(self) -> None:
        # 签收 400 天，超出 365 天质保期
        no_reason = policy.evaluate_return_eligibility("ORD-1012", "U004", "no_reason", db_path=self.db_path)
        self.assertFalse(no_reason["eligible"])
        self.assertFalse(no_reason["in_warranty"])

        warranty = policy.evaluate_return_eligibility("ORD-1012", "U004", "quality_issue", db_path=self.db_path)
        self.assertFalse(warranty["eligible"])
        self.assertEqual(warranty["decision_code"], "OUT_OF_WARRANTY")

    def test_policy_tools_enforce_idor_via_tool_context(self) -> None:
        # U002 通过工具调用试图校验 U001 的 ORD-1003 与 ORD-1002，全部被阻断
        ctx_u002 = ToolContext(user_id="U002", db_path=self.db_path)

        r1 = execute_tool(
            "check_return_eligibility",
            '{"order_id": "ORD-1003", "reason_type": "no_reason", "return_quantity": 1}',
            ctx_u002,
        )
        self.assertTrue(r1["ok"])
        self.assertFalse(r1["data"]["found"])
        self.assertEqual(r1["data"]["decision_code"], "ORDER_NOT_FOUND_OR_UNAUTHORIZED")

        r2 = execute_tool("check_price_protection", '{"order_id": "ORD-1002"}', ctx_u002)
        self.assertTrue(r2["ok"])
        self.assertFalse(r2["data"]["found"])

        # U001 自己通过工具查 ORD-1003 拆单退 1 件 -> 精准返回 ¥299.0
        ctx_u001 = ToolContext(user_id="U001", db_path=self.db_path)
        r3 = execute_tool(
            "check_return_eligibility",
            '{"order_id": "ORD-1003", "reason_type": "no_reason", "return_quantity": 1}',
            ctx_u001,
        )
        self.assertTrue(r3["ok"])
        self.assertTrue(r3["data"]["eligible"])
        self.assertEqual(r3["data"]["refund_amount"], 299.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
