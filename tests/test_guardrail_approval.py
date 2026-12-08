"""tests/test_guardrail_approval.py — F-005 链式 Guardrail 与非阻塞 HITL 审批全闭环测试。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agent import approval
from agent.guardrail import (
    GuardrailContext,
    GuardrailDecision,
    build_default_guardrail_chain,
)
from agent.loop import run_agent_turn
from agent.prompts import ConversationContext, build_system_prompt
from agent.tools import ToolContext, execute_tool
from backend import config, db


class _MockCompletions:
    def __init__(self, messages_seq: list[Any]) -> None:
        self._seq = list(messages_seq)
        self.recorded_messages: list[list[dict[str, Any]]] = []

    def create(self, **kwargs: Any) -> Any:
        self.recorded_messages.append(list(kwargs["messages"]))
        msg = self._seq.pop(0)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


class _MockClient:
    def __init__(self, messages_seq: list[Any]) -> None:
        self.completions = _MockCompletions(messages_seq)
        self.chat = SimpleNamespace(completions=self.completions)


class _DemoCustomRule:
    """演示开闭原则：无需改 engine/loop，直接插拔一条全新业务红线（如禁止修改含特定字样地址）。"""

    name = "demo_block_po_box"

    def evaluate(self, gctx: GuardrailContext) -> GuardrailDecision | None:
        if gctx.tool_name == "modify_shipping_address" and "邮政信箱" in str(
            gctx.args.get("new_address", "")
        ):
            return GuardrailDecision(
                action="DENY",
                rule_code="PO_BOX_NOT_SUPPORTED",
                user_safe_message="3C 贵重商品暂不支持寄送至邮政信箱，请提供可当面签收的实体地址。",
                audit_reason="自定义插件规则拦截：收货地址含邮政信箱",
                order_id=str(gctx.args.get("order_id", "")),
            )
        return None


class TestGuardrailAndNonBlockingApproval(unittest.TestCase):
    def setUp(self) -> None:
        self._env_patch = patch.dict(os.environ, {"EMBEDDING_OFFLINE_ONLY": "1"})
        self._env_patch.start()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_f005.db"
        db.init_db(db_path=self.db_path, reset=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()
        self._env_patch.stop()

    def test_non_blocking_approval_chat_other_topic_then_approve_and_receive_receipt(
        self,
    ) -> None:
        """完整验证非阻塞双环：
        Turn 1: U001 申请 ORD-1003 满减拆单退 1 件 (¥299) -> 触发审批挂起，会话不锁死
        Turn 2: 审批等待期间，买家继续咨询店里的充电头 -> 丝滑查询并回复
        中间态: 买家重复申请 ORD-1003 退款 -> PendingApprovalDedupRule 幂等拦截
        商家侧: 批准审批单 -> 自动精准退 ¥299 + 推送异步回执到 session_events
        Turn 3: 买家再说话 -> loop 自动消费回执并注入上下文，且二次审批被防重拦截
        """
        ctx = ConversationContext(
            system_prompt=build_system_prompt(user_name="张伟", user_tier="VIP黑金")
        )
        tool_ctx = ToolContext(user_id="U001", session_id="sess-u001", db_path=self.db_path)

        mock_client = _MockClient(
            [
                # Turn 1: 模型调用 execute_refund(ORD-1003, 1件) -> Guardrail 建审批单 -> 模型回复已提交
                SimpleNamespace(
                    content="",
                    tool_calls=[
                        SimpleNamespace(
                            id="call_t1",
                            function=SimpleNamespace(
                                name="execute_refund",
                                arguments='{"order_id": "ORD-1003", "refund_type": "return_refund", "return_quantity": 1}',
                            ),
                        )
                    ],
                ),
                SimpleNamespace(
                    content="已为您提交人工加急审核（核算可退 ¥299.00），审核期间随时可咨询其他问题。",
                    tool_calls=[],
                ),
                # Turn 2: 审批未完成时，买家聊别的商品 -> 正常调 search_products，会话不被锁死！
                SimpleNamespace(
                    content="",
                    tool_calls=[
                        SimpleNamespace(
                            id="call_t2",
                            function=SimpleNamespace(
                                name="search_products",
                                arguments='{"keyword": "充电头"}',
                            ),
                        )
                    ],
                ),
                SimpleNamespace(
                    content="我们店里有 GaN 100W 氮化镓快充头（¥199，现货充足）。",
                    tool_calls=[],
                ),
                # Turn 3: 商家已批准后买家再发言 -> 上下文自动收到 [审批回执]
                SimpleNamespace(
                    content="刚刚收到系统审批回执，您的 ORD-1003 退款 ¥299.00 已批准并办结！",
                    tool_calls=[],
                ),
            ]
        )

        # Turn 1：触发非阻塞审批单
        reply1 = run_agent_turn(
            mock_client, "mock", ctx, tool_ctx, "帮我把 ORD-1003 退掉 1 个扩展坞"
        )
        self.assertIn("299", reply1)

        pending_list = approval.list_approvals(status="PENDING", db_path=self.db_path)
        self.assertEqual(len(pending_list), 1)
        apr = pending_list[0]
        self.assertEqual(apr["order_id"], "ORD-1003")
        self.assertEqual(apr["computed_amount"], 299.0)
        # 尚未批准前，订单不能被改状态
        self.assertEqual(db.get_order_detail("ORD-1003", "U001", self.db_path)["status"], "已签收")

        # Turn 2：边等审批边聊其他商品，完全不阻塞！
        reply2 = run_agent_turn(
            mock_client, "mock", ctx, tool_ctx, "等审批的时候帮我看看你们有什么充电头"
        )
        self.assertIn("100W", reply2)

        # 防重：同订单处于 PENDING 时再次提交退款，直接被 PendingApprovalDedupRule 拦住
        dup = execute_tool(
            "execute_refund",
            '{"order_id": "ORD-1003", "refund_type": "return_refund", "return_quantity": 1}',
            tool_ctx,
        )
        self.assertEqual(dup["guardrail_action"], "DENY")
        self.assertEqual(dup["data"]["decision_code"], "APPROVAL_ALREADY_PENDING")
        self.assertEqual(len(approval.list_approvals(status="PENDING", db_path=self.db_path)), 1)

        # 商家后台点击【批准】
        resolved = approval.resolve_approval(
            apr["approval_id"], approve=True, decision_note="核实无误同意退1件", db_path=self.db_path
        )
        self.assertTrue(resolved["ok"])
        self.assertEqual(resolved["status"], "APPROVED")
        self.assertEqual(resolved["execution_result"]["refunded_amount"], 299.0)
        self.assertEqual(db.get_order_detail("ORD-1003", "U001", self.db_path)["status"], "部分退款")

        # 幂等防重：同一审批单不可二次审批
        dup_resolve = approval.resolve_approval(apr["approval_id"], approve=True, db_path=self.db_path)
        self.assertFalse(dup_resolve["ok"])
        self.assertEqual(dup_resolve["decision_code"], "APPROVAL_ALREADY_RESOLVED")

        # Turn 3：买家再次说话，验证异步审批回执已自动注入 LLM 收到的 messages
        reply3 = run_agent_turn(mock_client, "mock", ctx, tool_ctx, "审批结果出来了吗？")
        self.assertIn("299", reply3)
        last_sent_messages = mock_client.completions.recorded_messages[-1]
        receipt_msgs = [
            m["content"]
            for m in last_sent_messages
            if m["role"] == "system" and m["content"].startswith("[审批回执]")
        ]
        self.assertEqual(len(receipt_msgs), 1)
        self.assertIn("299.00", receipt_msgs[0])
        # 回执消费后不应重复注入
        self.assertEqual(
            approval.consume_session_events("sess-u001", "U001", db_path=self.db_path), []
        )

    def test_high_risk_dual_copy_sanitization_and_reject_flow(self) -> None:
        # 商家放权到 ¥100，高风险用户 U003 的 ¥89 单仍必须转审，且双文案严格隔离
        config.update_policy_config(self.db_path, auto_refund_limit=100.0)
        tool_ctx = ToolContext(user_id="U003", session_id="sess-u003", db_path=self.db_path)

        res = execute_tool(
            "execute_refund",
            '{"order_id": "ORD-1011", "refund_type": "return_refund"}',
            tool_ctx,
        )
        self.assertEqual(res["guardrail_action"], "REQUIRE_APPROVAL")
        self.assertEqual(res["data"]["status"], "PENDING_APPROVAL")
        # 买家侧文案严禁泄露内部风控词
        user_msg = res["data"]["message"]
        self.assertNotIn("高风险", user_msg)
        self.assertNotIn("羊毛", user_msg)
        self.assertNotIn("退货率", user_msg)

        # 商家后台看到的 audit_reason 必须清晰展示真实风控原因
        apr_id = res["data"]["approval_id"]
        apr = approval.list_approvals(user_id="U003", db_path=self.db_path)[0]
        self.assertIn("高风险账号", apr["audit_reason"])
        self.assertIn("72%", apr["audit_reason"])

        # 商家点击【拒绝】-> 绝不扣款，订单维持已签收，并推送拒绝回执
        rejected = approval.resolve_approval(
            apr_id, approve=False, decision_note="需寄回原包装核验后处理", db_path=self.db_path
        )
        self.assertTrue(rejected["ok"])
        self.assertEqual(rejected["status"], "REJECTED")
        self.assertEqual(db.get_order_detail("ORD-1011", "U003", self.db_path)["status"], "已签收")

        events = approval.consume_session_events("sess-u003", "U003", db_path=self.db_path)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "APPROVAL_REJECTED")
        self.assertIn("原包装核验", events[0]["message"])

    def test_pluggable_custom_guardrail_rule_zero_engine_change(self) -> None:
        chain = build_default_guardrail_chain()
        chain.add_rule(_DemoCustomRule())

        tool_ctx = ToolContext(user_id="U001", session_id="sess-custom", db_path=self.db_path)
        res = execute_tool(
            "modify_shipping_address",
            '{"order_id": "ORD-1001", "new_address": "上海市浦东新区邮政信箱123号"}',
            tool_ctx,
            guardrail_chain=chain,
        )
        self.assertEqual(res["guardrail_action"], "DENY")
        self.assertEqual(res["data"]["decision_code"], "PO_BOX_NOT_SUPPORTED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
