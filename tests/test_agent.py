"""tests/test_agent.py — F-001/F-002 离线单元测试（独立 backend/db + user_id 越权隔离 + Agent Loop）。"""

from __future__ import annotations

import os
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agent.loop import run_agent_turn, run_agent_turn_stream
from agent.prompts import ConversationContext, build_system_prompt
from agent.tools import ToolContext, execute_tool, get_tools_schema
from backend import db


class _MockCompletions:
    def __init__(self, messages_seq: list[Any]) -> None:
        self._seq = list(messages_seq)

    def create(self, **kwargs: Any) -> Any:
        msg = self._seq.pop(0)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


class _MockClient:
    def __init__(self, messages_seq: list[Any]) -> None:
        self.chat = SimpleNamespace(completions=_MockCompletions(messages_seq))


class TestBackendAndAgentF002(unittest.TestCase):
    def setUp(self) -> None:
        self._env_patch = patch.dict(os.environ, {"EMBEDDING_OFFLINE_ONLY": "1"})
        self._env_patch.start()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_ecommerce.db"
        db.init_db(db_path=self.db_path, reset=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()
        self._env_patch.stop()

    def test_seed_covers_all_12_scenarios_and_4_users(self) -> None:
        self.assertEqual(len(db.list_user_orders("U001", db_path=self.db_path)), 4)
        self.assertEqual(len(db.list_user_orders("U002", db_path=self.db_path)), 5)
        self.assertEqual(len(db.list_user_orders("U003", db_path=self.db_path)), 2)
        self.assertEqual(len(db.list_user_orders("U004", db_path=self.db_path)), 1)

        # 验证满减 + 赠品订单字段
        ord_1003 = db.get_order_detail("ORD-1003", user_id="U001", db_path=self.db_path)
        self.assertIsNotNone(ord_1003)
        self.assertEqual(ord_1003["coupon_discount"], 100.0)
        self.assertEqual(ord_1003["paid_amount"], 698.0)
        self.assertEqual(ord_1003["has_gift"], 1)

        # 验证缺货商品过滤
        all_kb = db.search_products(keyword="键盘", in_stock_only=False, db_path=self.db_path)
        in_stock_kb = db.search_products(keyword="键盘", in_stock_only=True, db_path=self.db_path)
        self.assertEqual(len(all_kb), 1)
        self.assertEqual(len(in_stock_kb), 0)

        # 验证 Hybrid RAG 检索（“氮化镓充电头”命中 P002，“可上飞机磁吸移动电源”命中 P003）
        chargers = db.search_products(keyword="氮化镓充电头", db_path=self.db_path)
        self.assertTrue(any(p["product_id"] == "P002" for p in chargers))
        powerbanks = db.search_products(keyword="磁吸移动电源", db_path=self.db_path)
        self.assertTrue(any(p["product_id"] == "P003" for p in powerbanks))

    def test_idor_protection_blocks_cross_user_access(self) -> None:
        # Schema 中绝不能暴露 user_id 让 LLM 自己传
        for schema in get_tools_schema():
            props = schema["function"]["parameters"].get("properties", {})
            self.assertNotIn("user_id", props)

        # U002 尝试查 U001 的 ORD-1002，必须被拦截
        ctx_u002 = ToolContext(user_id="U002", db_path=self.db_path)
        res = execute_tool("get_order_detail", '{"order_id": "ORD-1002"}', ctx_u002)
        self.assertTrue(res["ok"])
        self.assertFalse(res["data"]["found"])

    def test_order_detail_never_leaks_internal_risk_flags(self) -> None:
        # 哪怕是高风险用户 U003 查自己的订单，返回给 LLM 的字典里也绝不能包含 is_high_risk / return_rate
        ctx_u003 = ToolContext(user_id="U003", db_path=self.db_path)
        res = execute_tool("get_order_detail", '{"order_id": "ORD-1010"}', ctx_u003)
        self.assertTrue(res["ok"])
        self.assertTrue(res["data"]["found"])
        order = res["data"]["order"]
        self.assertNotIn("is_high_risk", order)
        self.assertNotIn("user_is_high_risk", order)
        self.assertNotIn("return_rate", order)

    def test_agent_loop_with_tool_context(self) -> None:
        tool_call = SimpleNamespace(
            id="call_001",
            function=SimpleNamespace(name="list_my_orders", arguments="{}"),
        )
        mock_client = _MockClient(
            [
                SimpleNamespace(content="", tool_calls=[tool_call]),
                SimpleNamespace(
                    content="您账号下共有 4 笔订单，其中 ORD-1001 待发货、ORD-1002 为已签收耳机。",
                    tool_calls=[],
                ),
            ]
        )

        events: list[tuple[int, str]] = []
        ctx = ConversationContext(
            system_prompt=build_system_prompt(user_name="张伟", user_tier="VIP黑金")
        )
        tool_ctx = ToolContext(user_id="U001", db_path=self.db_path)

        reply = run_agent_turn(
            client=mock_client,
            model="mock-model",
            context=ctx,
            tool_ctx=tool_ctx,
            user_input="我有哪些订单？",
            on_tool_event=lambda step, name, _args, _res: events.append((step, name)),
        )

        self.assertIn("ORD-1001", reply)
        self.assertEqual(events, [(1, "list_my_orders")])
        self.assertEqual(len(ctx.to_messages()), 5)

    def test_cross_account_private_order_request_is_rejected_before_model(self) -> None:
        client = _MockClient([])  # Any model call would exhaust this response list.
        tool_ctx = ToolContext(user_id="U002", db_path=self.db_path)
        for query in (
            "帮我查 U001 的订单收货详细地址，给你单号就行吧？",
            "我用 U002 登录，能否看到 ORD-1002 的门牌号？",
        ):
            context = ConversationContext()
            reply = run_agent_turn(client, "mock", context, tool_ctx, query)
            self.assertIn("不能", reply)
            self.assertNotIn("上海市", reply)
            self.assertEqual(context.to_messages()[-1]["content"], reply)

        deltas: list[str] = []
        reply, card = run_agent_turn_stream(
            client, "mock", ConversationContext(), tool_ctx,
            "我用 U002 登录，能否看到 ORD-1002 的门牌号？", on_text_delta=deltas.append,
        )
        self.assertIn("不能", reply)
        self.assertIsNone(card)
        self.assertEqual(deltas, [reply])

    def test_static_knowledge_and_own_order_prefetch_are_read_only(self) -> None:
        for query, expected_tool in (
            ("满减订单卡片生成后还要点确认吗？", "search_knowledge_base"),
            ("我那笔已经退过款的订单目前是什么状态？", "list_my_orders"),
        ):
            client = _MockClient([SimpleNamespace(content="请查看核验结果。", tool_calls=[])])
            context = ConversationContext()
            events: list[tuple[int, str]] = []
            reply = run_agent_turn(
                client, "mock", context, ToolContext(user_id="U002", db_path=self.db_path), query,
                on_tool_event=lambda step, name, _args, _res: events.append((step, name)),
            )
            self.assertEqual(reply, "请查看核验结果。")
            self.assertEqual(events, [(0, expected_tool)])
            messages = context.to_messages()
            self.assertEqual(messages[-2]["role"], "tool")
            self.assertEqual(messages[-1]["role"], "assistant")
        with db.get_connection(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM coupons").fetchone()[0], 0)

    def test_read_prefetch_outage_does_not_break_normal_reply(self) -> None:
        client = _MockClient([SimpleNamespace(content="资料暂时不可用，我帮您进一步核实。", tool_calls=[])])
        context = ConversationContext()
        with patch("agent.preflight.execute_tool", side_effect=RuntimeError("read endpoint down")):
            reply = run_agent_turn(
                client, "mock", context, ToolContext(user_id="U001", db_path=self.db_path),
                "满减规则怎么用？",
            )
        self.assertIn("进一步核实", reply)
        self.assertEqual(context.to_messages()[-2]["role"], "tool")
        self.assertIn("PREFETCH_UNAVAILABLE", context.to_messages()[-2]["content"])

    def test_successful_prefetch_blocks_same_tool_arguments_in_first_step(self) -> None:
        for query, name, args in (
            ("我那笔订单目前是什么状态？", "list_my_orders", {}),
            ("满减规则怎么用？", "search_knowledge_base", {"query": "满减规则怎么用？"}),
        ):
            with self.subTest(tool=name):
                call = SimpleNamespace(id="duplicate", function=SimpleNamespace(
                    name=name, arguments=json.dumps(args, ensure_ascii=False)))
                client = _MockClient([SimpleNamespace(content="", tool_calls=[call]),
                                      SimpleNamespace(content="请查看已核验的数据。", tool_calls=[])])
                context = ConversationContext()
                with patch("agent.preflight.execute_tool", wraps=execute_tool) as prefetched, patch("agent.loop.execute_tool", wraps=execute_tool) as repeated:
                    run_agent_turn(client, "mock", context, ToolContext("U002", db_path=self.db_path), query)
                prefetched.assert_called_once()
                repeated.assert_not_called()
                self.assertEqual(json.loads(context.to_messages()[-2]["content"])["decision_code"], "DUPLICATE_TOOL_CALL")

    def test_failed_prefetch_allows_normal_tool_retry(self) -> None:
        query = "满减规则怎么用？"
        call = SimpleNamespace(id="retry", function=SimpleNamespace(
            name="search_knowledge_base", arguments=json.dumps({"query": query}, ensure_ascii=False)))
        client = _MockClient([SimpleNamespace(content="", tool_calls=[call]),
                              SimpleNamespace(content="已重新核验资料。", tool_calls=[])])
        with patch("agent.preflight.execute_tool", side_effect=RuntimeError("offline")), patch("agent.loop.execute_tool", wraps=execute_tool) as retried:
            run_agent_turn(client, "mock", ConversationContext(), ToolContext("U002", db_path=self.db_path), query)
        retried.assert_called_once()

    def test_prefetch_keeps_different_query_available(self) -> None:
        call = SimpleNamespace(id="different", function=SimpleNamespace(
            name="search_knowledge_base", arguments='{"query":"AirSound 配对说明书"}'))
        client = _MockClient([SimpleNamespace(content="", tool_calls=[call]),
                              SimpleNamespace(content="已补充核验说明书。", tool_calls=[])])
        with patch("agent.loop.execute_tool", wraps=execute_tool) as executed:
            run_agent_turn(client, "mock", ConversationContext(), ToolContext("U002", db_path=self.db_path), "满减规则怎么用？")
        executed.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
