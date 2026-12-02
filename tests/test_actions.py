"""tests/test_actions.py — F-004 商家动态策略配置与 L2/L3 写操作幂等/风控单测。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent.tools import ToolContext, execute_tool, get_tool_risk_level, get_tools_schema
from backend import actions, config, db


class TestMerchantConfigAndWriteActions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_actions.db"
        db.init_db(db_path=self.db_path, reset=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_default_policy_config_is_fail_closed_zero(self) -> None:
        cfg = config.get_policy_config(self.db_path)
        self.assertEqual(cfg.auto_refund_limit, 0.0)
        self.assertEqual(cfg.auto_price_protection_limit, 0.0)
        self.assertEqual(cfg.auto_coupon_limit, 0.0)
        self.assertTrue(cfg.high_risk_always_manual)

        # 动态修改额度并持久化
        updated = config.update_policy_config(
            self.db_path,
            auto_refund_limit=100,
            auto_price_protection_limit=100,
            auto_coupon_limit=20,
        )
        self.assertEqual(updated.auto_refund_limit, 100.0)
        self.assertEqual(updated.auto_coupon_limit, 20.0)
        self.assertEqual(config.get_policy_config(self.db_path).auto_refund_limit, 100.0)

        # 负数额度必须拒绝
        with self.assertRaises(ValueError):
            config.update_policy_config(self.db_path, auto_refund_limit=-10)

    def test_execute_refund_schema_never_accepts_llm_amount(self) -> None:
        schemas = {s["function"]["name"]: s for s in get_tools_schema()}
        refund_props = schemas["execute_refund"]["function"]["parameters"]["properties"]
        self.assertNotIn("amount", refund_props)
        self.assertNotIn("user_id", refund_props)
        self.assertEqual(get_tool_risk_level("execute_refund"), "L2")
        self.assertEqual(get_tool_risk_level("escalate_to_human"), "L3")

    def test_modify_shipping_address_success_and_guards(self) -> None:
        ctx_u001 = ToolContext(user_id="U001", db_path=self.db_path)
        new_addr = "上海市徐汇区漕河泾开发区桂平路391号"
        res = execute_tool(
            "modify_shipping_address",
            f'{{"order_id": "ORD-1001", "new_address": "{new_addr}"}}',
            ctx_u001,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["data"]["executed"])
        self.assertEqual(res["data"]["decision_code"], "ADDRESS_MODIFIED")

        # 校验已真实落库
        order = db.get_order_detail("ORD-1001", "U001", self.db_path)
        self.assertEqual(order["shipping_address"], new_addr)

        # 已发货/运输中订单不可改址（ORD-1005）
        ctx_u002 = ToolContext(user_id="U002", db_path=self.db_path)
        denied = execute_tool(
            "modify_shipping_address",
            f'{{"order_id": "ORD-1005", "new_address": "{new_addr}"}}',
            ctx_u002,
        )
        self.assertFalse(denied["data"]["executed"])
        self.assertEqual(denied["data"]["decision_code"], "ADDRESS_NOT_MODIFIABLE")

        # 跨账号越权改址被阻断（U002 改 U001 的 ORD-1001）
        idor = execute_tool(
            "modify_shipping_address",
            '{"order_id": "ORD-1001", "new_address": "北京市朝阳区望京SOHO塔1"}',
            ctx_u002,
        )
        self.assertFalse(idor["data"]["executed"])
        self.assertEqual(idor["data"]["decision_code"], "ORDER_NOT_FOUND_OR_UNAUTHORIZED")

    def test_refund_fail_closed_then_progressive_trust_and_high_risk_control_group(self) -> None:
        ctx_u002 = ToolContext(user_id="U002", db_path=self.db_path)
        ctx_u003 = ToolContext(user_id="U003", db_path=self.db_path)

        # 1) 默认 ¥0 额度：哪怕是 ¥89 正常未拆封小额单（ORD-1006），底层 actions 纵深门禁也必须拦截
        r_default = actions.execute_refund(
            order_id="ORD-1006",
            user_id="U002",
            refund_type="return_refund",
            db_path=self.db_path,
        )
        self.assertFalse(r_default["executed"])
        self.assertEqual(r_default["decision_code"], "REQUIRES_HUMAN_APPROVAL")
        self.assertEqual(r_default["computed_amount"], 89.0)
        # 数据库状态未被改动
        self.assertEqual(db.get_order_detail("ORD-1006", "U002", self.db_path)["status"], "已签收")

        # 2) 商家放权到 ¥100：正常用户 U002 的 ¥89 单自动执行并落库
        config.update_policy_config(self.db_path, auto_refund_limit=100.0)
        r_auto = execute_tool(
            "execute_refund",
            '{"order_id": "ORD-1006", "refund_type": "return_refund"}',
            ctx_u002,
        )
        self.assertTrue(r_auto["data"]["executed"])
        self.assertEqual(r_auto["data"]["refunded_amount"], 89.0)
        self.assertEqual(db.get_order_detail("ORD-1006", "U002", self.db_path)["status"], "已退款")

        # 3) 幂等防重：同一订单二次退款必须被拦住
        r_dup = execute_tool(
            "execute_refund",
            '{"order_id": "ORD-1006", "refund_type": "return_refund"}',
            ctx_u002,
        )
        self.assertFalse(r_dup["data"]["executed"])
        self.assertEqual(r_dup["data"]["decision_code"], "ALREADY_REFUNDED_OR_IN_PROGRESS")

        # 4) 关键对照组（U003 高风险账号 + 同款 ¥89 未拆封 ORD-1011）：
        #    即便商家放权到 ¥100，高风险账号依然必须人工审批，且话术绝不泄露“高风险/羊毛党”！
        r_high_risk = execute_tool(
            "execute_refund",
            '{"order_id": "ORD-1011", "refund_type": "return_refund"}',
            ctx_u003,
        )
        self.assertFalse(r_high_risk["data"]["executed"])
        self.assertEqual(r_high_risk["data"]["decision_code"], "REQUIRES_HUMAN_APPROVAL")
        msg = r_high_risk["data"]["message"]
        self.assertNotIn("高风险", msg)
        self.assertNotIn("羊毛", msg)
        self.assertEqual(db.get_order_detail("ORD-1011", "U003", self.db_path)["status"], "已签收")

    def test_price_protection_idempotency_and_partial_promo_refund_human_approved(self) -> None:
        # 1) 商家开启 ¥100 价保自动退：ORD-1002 首次退差 ¥100 成功，第二次被幂等拦截
        config.update_policy_config(self.db_path, auto_price_protection_limit=100.0)
        ctx_u001 = ToolContext(user_id="U001", db_path=self.db_path)

        pp1 = execute_tool(
            "execute_refund",
            '{"order_id": "ORD-1002", "refund_type": "price_protection"}',
            ctx_u001,
        )
        self.assertTrue(pp1["data"]["executed"])
        self.assertEqual(pp1["data"]["refunded_amount"], 100.0)

        pp2 = execute_tool(
            "execute_refund",
            '{"order_id": "ORD-1002", "refund_type": "price_protection"}',
            ctx_u001,
        )
        self.assertFalse(pp2["data"]["executed"])
        self.assertEqual(pp2["data"]["decision_code"], "DUPLICATE_PRICE_PROTECTION_BLOCKED")

        # 2) ORD-1003 满减拆单退 1 件：经人工批准（approved_by_human=True）后精确退 ¥299.00
        partial_ok = actions.execute_refund(
            order_id="ORD-1003",
            user_id="U001",
            refund_type="return_refund",
            return_quantity=1,
            approved_by_human=True,
            db_path=self.db_path,
        )
        self.assertTrue(partial_ok["executed"])
        self.assertEqual(partial_ok["refunded_amount"], 299.0)

    def test_apology_coupon_fail_closed_and_db_unique_idempotency(self) -> None:
        ctx_u002 = ToolContext(user_id="U002", db_path=self.db_path)

        # 默认 ¥0 额度：底层 actions 纵深门禁拦截
        c0 = actions.issue_apology_coupon(
            order_id="ORD-1005",
            user_id="U002",
            amount=20,
            reason="物流异常滞留安抚",
            db_path=self.db_path,
        )
        self.assertFalse(c0["executed"])
        self.assertEqual(c0["decision_code"], "REQUIRES_HUMAN_APPROVAL")

        # 商家开启 ¥20 自动安抚券额度 -> 首次成功，第二次被 DB 唯一约束拦截
        config.update_policy_config(self.db_path, auto_coupon_limit=20.0)
        c1 = execute_tool(
            "issue_apology_coupon",
            '{"order_id": "ORD-1005", "amount": 20, "reason": "物流异常滞留安抚"}',
            ctx_u002,
        )
        self.assertTrue(c1["data"]["executed"])
        self.assertEqual(c1["data"]["decision_code"], "COUPON_ISSUED")

        c2 = execute_tool(
            "issue_apology_coupon",
            '{"order_id": "ORD-1005", "amount": 10, "reason": "再次安抚"}',
            ctx_u002,
        )
        self.assertFalse(c2["data"]["executed"])
        self.assertEqual(c2["data"]["decision_code"], "DUPLICATE_COUPON_BLOCKED")

    def test_escalate_to_human_idempotent_and_idor_safe(self) -> None:
        ctx_u002 = ToolContext(user_id="U002", db_path=self.db_path)

        # 首次建人工工单成功
        e1 = execute_tool(
            "escalate_to_human",
            '{"order_id": "ORD-1005", "summary": "京东物流滞留96小时疑似破损", "suggested_plan": "核实丢件并优先补发"}',
            ctx_u002,
        )
        self.assertTrue(e1["data"]["executed"])
        self.assertEqual(e1["data"]["decision_code"], "ESCALATED_TO_HUMAN")

        # 同订单二次升级复用未完结工单，不重复刷单
        e2 = execute_tool(
            "escalate_to_human",
            '{"order_id": "ORD-1005", "summary": "买家再次催促"}',
            ctx_u002,
        )
        self.assertTrue(e2["data"]["executed"])
        self.assertEqual(e2["data"]["decision_code"], "ESCALATION_ALREADY_OPEN")
        self.assertEqual(e2["data"]["ticket_id"], e1["data"]["ticket_id"])

        # 跨账号关联他人订单被阻断
        e_idor = execute_tool(
            "escalate_to_human",
            '{"order_id": "ORD-1002", "summary": "试图越权关联他人订单"}',
            ctx_u002,
        )
        self.assertFalse(e_idor["data"]["executed"])
        self.assertEqual(e_idor["data"]["decision_code"], "ORDER_NOT_FOUND_OR_UNAUTHORIZED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
