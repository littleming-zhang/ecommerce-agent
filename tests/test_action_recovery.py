"""其他写工具也保存原子执行结果，保证 loop 恢复时不会重复建卡或建单。"""

import concurrent.futures
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from agent.checkpoint import CheckpointStore
from agent.loop import run_agent_turn
from agent.prompts import ConversationContext
from agent.tools import ToolContext, execute_tool
from backend import actions, db
from test_checkpoint import Client, Crash, answer


class TestActionRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "actions.db"
        db.init_db(self.path)
        self.ctx = ToolContext("U001", "session", self.path)
    def tearDown(self):
        self.tmp.cleanup()

    def test_draft_created_but_checkpoint_missing_reuses_original_card(self):
        store = CheckpointStore(self.path)
        original = store.save
        def crash(*args, **kwargs):
            if args[2] == "AFTER_TOOL":
                raise Crash()
            return original(*args, **kwargs)
        msg = NS(content="", tool_calls=[NS(id="draft", function=NS(name="prepare_order_draft",
                 arguments='{"product_id":"P002","quantity":1}'))])
        with patch.object(store, "save", side_effect=crash):
            with self.assertRaises(Crash):
                run_agent_turn(Client([msg]), "mock", ConversationContext(), self.ctx, "测试",
                               run_id="draft-run", checkpoint_store=store)
        run_agent_turn(Client([answer()]), "mock", ConversationContext(), self.ctx, "测试",
                       run_id="draft-run", resume=True, checkpoint_store=store)
        with db.get_connection(self.path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM order_drafts").fetchone()[0], 1)

    def test_address_and_ticket_replay_original_results(self):
        ctx = ToolContext("U001", "session", self.path, "address")
        raw = '{"order_id":"ORD-1001","new_address":"上海市浦东新区测试路100号"}'
        first = execute_tool("modify_shipping_address", raw, ctx)
        replay = execute_tool("modify_shipping_address", raw, ctx)
        self.assertTrue(replay["data"]["replayed"])
        self.assertEqual(first["data"]["old_address"], replay["data"]["old_address"])
        ctx = ToolContext("U001", "session", self.path, "escalation")
        raw = '{"summary":"需要人工跟进"}'
        first = execute_tool("escalate_to_human", raw, ctx)
        replay = execute_tool("escalate_to_human", raw, ctx)
        self.assertEqual(first["data"]["ticket_id"], replay["data"]["ticket_id"])

    def test_concurrent_confirm_creates_one_order_and_deducts_stock_once(self):
        draft = actions.prepare_order_draft("P002", "U001", db_path=self.path)["order_card"]
        with db.get_connection(self.path) as conn:
            before = conn.execute("SELECT stock FROM products WHERE product_id='P002'").fetchone()[0]
            orders = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: actions.confirm_order_draft(draft["draft_id"], "U001", db_path=self.path), range(4)))
        self.assertEqual(sum(r.get("ok", False) for r in results), 1)
        with db.get_connection(self.path) as conn:
            self.assertEqual(conn.execute("SELECT stock FROM products WHERE product_id='P002'").fetchone()[0], before - 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0], orders + 1)


if __name__ == "__main__":
    unittest.main()
