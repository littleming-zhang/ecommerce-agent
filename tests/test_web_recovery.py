"""Web 入口恢复、消息投递和会话发布的事务边界。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import approval, memory
from agent.checkpoint import RequestConflictError
from backend import db, config
from web.server import ChatService
from test_checkpoint import Client, Crash, answer
from types import SimpleNamespace as NS


class TestWebRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "web.db"
        self.services = []
    def tearDown(self):
        for service in self.services:
            service.close()
        self.tmp.cleanup()
    def service(self, responses):
        client = Client(responses)
        service = ChatService(client, "mock", db_path=self.path)
        self.services.append(service)
        return service, "U001", client

    def test_restart_recovers_before_model_and_publishes_once(self):
        old, browser, _ = self.service([Crash()])
        with self.assertRaises(Crash):
            old.chat(browser, "测试", request_id="message-1")
        new, _, client = self.service([answer("已恢复")])
        self.assertEqual(new.recover_pending_runs(), 1)
        self.assertEqual(new.recover_pending_runs(), 0)
        self.assertEqual(len(client.requests), 1)
        self.assertEqual([m["content"] for m in memory.get_chat_history("U001", db_path=self.path)["messages"]], ["测试", "已恢复"])

    def test_completed_checkpoint_survives_failure_during_chat_publication(self):
        old, browser, _ = self.service([answer("业务结果已保存")])
        original = memory.append_chat_message
        def fail_after_user(user_id, role, *args, **kwargs):
            if role == "assistant":
                raise RuntimeError("disk full at assistant message")
            return original(user_id, role, *args, **kwargs)
        with patch("agent.memory.append_chat_message", side_effect=fail_after_user):
            with self.assertRaises(RuntimeError):
                old.chat(browser, "测试", request_id="message-1")
        self.assertEqual(memory.get_chat_history("U001", db_path=self.path)["messages"], [])
        new, _, client = self.service([])
        self.assertEqual(new.recover_pending_runs(), 1)
        self.assertEqual(client.requests, [])
        self.assertEqual(len(memory.get_chat_history("U001", db_path=self.path)["messages"]), 2)

    def test_duplicate_request_replays_without_duplicate_chat_or_overwriting_later_context(self):
        service, browser, client = self.service([answer("第一轮"), answer("第二轮")])
        first = service.chat(browser, "第一条", request_id="message-1")
        service.chat(browser, "第二条", request_id="message-2")
        replayed = service.chat(browser, "第一条", request_id="message-1")
        self.assertEqual(replayed["reply"], first["reply"])
        self.assertEqual(len(client.requests), 2)
        self.assertEqual(len(memory.get_chat_history("U001", db_path=self.path)["messages"]), 4)
        self.assertEqual(service._contexts["U001"].to_messages()[-1]["content"], "第二轮")
        self.assertEqual(memory.load_session("user-U001", "U001", self.path)[0].to_messages()[-1]["content"], "第二轮")
        with self.assertRaises(RequestConflictError):
            service.chat(browser, "另一个意思", request_id="message-1")

    def test_startup_backlog_finishes_before_new_message(self):
        old, browser, _ = self.service([Crash()])
        with self.assertRaises(Crash):
            old.chat(browser, "旧消息", request_id="old")
        new, browser, client = self.service([answer("旧结果"), answer("新结果")])
        self.assertEqual(new.chat(browser, "新消息", request_id="new")["reply"], "新结果")
        self.assertEqual([m["content"] for m in client.requests[-1]["messages"] if m["role"] != "system"],
                         ["旧消息", "旧结果", "新消息"])

    def test_notification_consumption_rolls_back_with_chat_and_context(self):
        service, _, _ = self.service([])
        approval._ensure_tables(self.path)
        with db.get_connection(self.path) as conn:
            conn.execute("INSERT INTO session_events VALUES ('evt','user-U001','U001','TEST','已办理',0,'2026-12-03')")
        with patch("agent.memory.save_session", side_effect=RuntimeError("save failed")):
            with self.assertRaises(RuntimeError):
                service.sync_events("U001")
        with db.get_connection(self.path) as conn:
            self.assertEqual(conn.execute("SELECT consumed FROM session_events WHERE event_id='evt'").fetchone()[0], 0)
        self.assertEqual(memory.get_chat_history("U001", db_path=self.path)["messages"], [])
        self.assertEqual(len(service.sync_events("U001")), 1)
        self.assertEqual(service.sync_events("U001"), [])

    def test_new_dialogue_preserved_and_stale_write_plan_only_queries(self):
        tool = NS(content="", tool_calls=[NS(id="refund", function=NS(name="execute_refund",
            arguments='{"order_id":"ORD-1001","refund_type":"return_refund"}'))])
        old, browser, _ = self.service([tool])
        config.update_policy_config(self.path, auto_refund_limit=500)
        original = old.checkpoints.save
        def stop_before_tool(*args, **kwargs):
            result = original(*args, **kwargs)
            if result["stage"] == "BEFORE_TOOL":
                raise Crash()
            return result
        with patch.object(old.checkpoints, "save", side_effect=stop_before_tool):
            with self.assertRaises(Crash):
                old.chat(browser, "测试", request_id="old")
        live = old._new_context("U001")
        live.add_user_message("先不要退款，等我确认")
        live.add_assistant_message(answer("好的，先等您确认"))
        memory.save_session("user-U001", "U001", live, db_path=self.path)
        new, _, client = self.service([answer("当前申请需重新核验")])
        new.recover_pending_runs()
        self.assertIn("先不要退款，等我确认", [m.get("content") for m in client.requests[0]["messages"]])
        self.assertIn("先不要退款，等我确认", [m.get("content") for m in new._contexts["U001"].to_messages()])
        self.assertEqual(db.get_order_detail("ORD-1001", "U001", self.path)["status"], "待发货")

    def test_periodic_recovery_can_pick_up_new_interrupted_run(self):
        service, browser, client = self.service([Crash(), answer("周期恢复完成")])
        with self.assertRaises(Crash):
            service.chat(browser, "测试", request_id="recent")
        with db.get_connection(self.path) as conn:
            conn.execute("UPDATE agent_runs SET updated_at=0 WHERE stage='BEFORE_MODEL'")
        self.assertEqual(service.recover_pending_runs(include_recent=True), 1)
        self.assertEqual(memory.get_chat_history("U001", db_path=self.path)["messages"][-1]["content"], "周期恢复完成")


if __name__ == "__main__":
    unittest.main()
