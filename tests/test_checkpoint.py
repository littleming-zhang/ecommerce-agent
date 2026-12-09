"""用中断点验证同步/流式的同一恢复语义，而非只检查快照字段。"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from agent.checkpoint import CheckpointError, CheckpointStore, RunBusyError
from agent.loop import run_agent_turn, run_agent_turn_stream
from agent.prompts import ConversationContext
from agent.runtime import RunRuntime
from agent.tools import ToolContext, execute_tool
from backend import db


class Crash(BaseException):
    pass


class CrashStore(CheckpointStore):
    crash_at: str = ""
    def save(self, *args, **kwargs):
        result = super().save(*args, **kwargs)
        if result["stage"] == self.crash_at:
            self.crash_at = ""
            raise Crash()
        return result


class Client:
    def __init__(self, responses):
        self.responses, self.requests = list(responses), []
        self.chat = NS(completions=self)
    def create(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        if kwargs.get("stream"):
            return iter(response)
        return NS(choices=[NS(message=response)])


def answer(text="已查询"):
    return NS(content=text, tool_calls=[])


def calls(*order_ids):
    return NS(content="", tool_calls=[NS(id=f"c{i}", function=NS(
        name="get_order_detail", arguments='{"order_id":"' + oid + '"}'))
        for i, oid in enumerate(order_ids)])


class TestCheckpoint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "db.sqlite"
        db.init_db(self.path)
        self.ctx = ToolContext("U001", "session", self.path)
        self.store = CrashStore(self.path)
    def tearDown(self):
        self.tmp.cleanup()
    def run_turn(self, client, context=None, **kwargs):
        return run_agent_turn(client, "mock", context or ConversationContext(), self.ctx,
                              "测试", run_id="request-1", checkpoint_store=self.store, **kwargs)

    def test_before_model_persists_input_and_replays_same_request(self):
        client = Client([Crash()])
        with self.assertRaises(Crash):
            self.run_turn(client)
        row = self.store.load("request-1", "U001", "session")
        self.assertEqual(row["stage"], "BEFORE_MODEL")
        context, restored = ConversationContext(), Client([answer("恢复成功")])
        self.assertEqual(self.run_turn(restored, context, resume=True), "恢复成功")
        self.assertEqual(client.requests[0], restored.requests[0])
        self.assertEqual(sum(m["role"] == "user" for m in context.to_messages()), 1)

    def test_resume_before_model_preserves_prefetch_deduplication(self):
        query = "我那笔订单目前是什么状态？"
        with patch("agent.preflight.execute_tool", wraps=execute_tool) as prefetched:
            with self.assertRaises(Crash):
                run_agent_turn(Client([Crash()]), "mock", ConversationContext(), self.ctx,
                               query, run_id="prefetch-resume", checkpoint_store=self.store)
            resumed_call = NS(content="", tool_calls=[NS(id="repeat", function=NS(name="list_my_orders", arguments="{}"))])
            restored = ConversationContext()
            with patch("agent.loop.execute_tool", wraps=execute_tool) as repeated:
                run_agent_turn(Client([resumed_call, answer()]), "mock", restored, self.ctx,
                               query, run_id="prefetch-resume", resume=True, checkpoint_store=self.store)
            prefetched.assert_called_once()
            repeated.assert_not_called()
        self.assertEqual(json.loads(restored.to_messages()[-2]["content"])["decision_code"], "DUPLICATE_TOOL_CALL")

    def test_before_tool_restores_plan_without_reasking_model(self):
        self.store.crash_at = "BEFORE_TOOL"
        with self.assertRaises(Crash):
            self.run_turn(Client([calls("ORD-1001")]))
        client = Client([answer()])
        self.run_turn(client, resume=True)
        messages = client.requests[0]["messages"]
        self.assertEqual(messages[-1]["role"], "tool")
        self.assertEqual(messages[-1]["tool_call_id"], "c0")

    def test_resume_can_reuse_the_interrupted_context_object(self):
        context = ConversationContext()
        self.store.crash_at = "BEFORE_TOOL"
        with self.assertRaises(Crash):
            self.run_turn(Client([calls("ORD-1001")]), context)
        client = Client([answer()])
        self.run_turn(client, context, resume=True)
        roles = [m["role"] for m in client.requests[0]["messages"]]
        self.assertEqual(roles, ["system", "user", "assistant", "tool"])

    def test_after_tool_restores_batch_cursor_and_completed_result(self):
        self.store.crash_at = "AFTER_TOOL"
        with self.assertRaises(Crash):
            self.run_turn(Client([calls("ORD-1001", "ORD-1002")]))
        with patch("agent.loop.execute_tool", wraps=execute_tool) as spy:
            client = Client([answer()])
            self.run_turn(client, resume=True)
            self.assertEqual(spy.call_count, 1)
            self.assertIn("ORD-1002", spy.call_args.args[1])
        tool_messages = [m for m in client.requests[0]["messages"] if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_messages], ["c0", "c1"])

    def test_storage_error_prevents_tool_and_is_not_swallowed_by_degradation(self):
        original = self.store.save
        def fail(*args, **kwargs):
            if args[2] == "BEFORE_TOOL":
                raise CheckpointError("disk full")
            return original(*args, **kwargs)
        with patch.object(self.store, "save", side_effect=fail), patch("agent.loop.execute_tool") as tool:
            with self.assertRaises(CheckpointError):
                self.run_turn(Client([calls("ORD-1001")]), graceful_degradation=True)
            tool.assert_not_called()

    def test_completed_reply_replayed_without_model_call(self):
        self.store.crash_at = "COMPLETED"
        with self.assertRaises(Crash):
            self.run_turn(Client([answer("已办结")]))
        client = Client([])
        self.assertEqual(self.run_turn(client, resume=True), "已办结")
        self.assertEqual(client.requests, [])

    def test_identity_and_concurrent_owner_checks(self):
        with RunRuntime(ConversationContext(), self.ctx, "mock", "测试", 6,
                        "request-1", store=self.store):
            with self.assertRaises(RunBusyError):
                with RunRuntime(ConversationContext(), self.ctx, "mock", "测试", 6,
                                "request-1", resume=True, store=self.store):
                    pass
        with self.assertRaises(CheckpointError):
            self.store.load("request-1", "U002", "session")

    def test_stream_and_sync_share_completed_checkpoint(self):
        chunks = [NS(choices=[NS(delta=NS(content="流式完成", tool_calls=[]))], usage=None)]
        reply, card = run_agent_turn_stream(Client([chunks]), "mock", ConversationContext(),
            self.ctx, "测试", run_id="request-1", checkpoint_store=self.store)
        self.assertEqual(reply, "流式完成")
        self.assertEqual(self.run_turn(Client([]), resume=True), reply)
        self.assertIsNone(card)

    def test_resume_preserves_original_step_budget(self):
        self.store.crash_at = "AFTER_TOOL"
        with self.assertRaises(Crash):
            self.run_turn(Client([calls("ORD-1001")]), max_steps=1)
        client = Client([])
        self.assertIn("步骤超出上限", self.run_turn(client, resume=True, max_steps=100))
        self.assertEqual(client.requests, [])

    def test_expired_lease_can_be_claimed_but_old_owner_cannot_save(self):
        run = self.store.open(user_id="U001", session_id="session", model="mock", user_input="测试",
                              max_steps=6, payload={"context": {}}, run_id="lease-test")
        self.store.claim(run, "old-worker", 60)
        with db.get_connection(self.path) as conn:
            conn.execute("UPDATE agent_runs SET lease_until=0 WHERE run_id='lease-test'")
        self.store.claim(run, "new-worker", 60)
        with self.assertRaises(CheckpointError):
            self.store.save(run, "old-worker", "BEFORE_TOOL", 1, {})

    def test_partial_stream_tool_arguments_are_not_executed(self):
        def broken():
            yield NS(choices=[NS(delta=NS(content=None, tool_calls=[NS(index=0, id="partial", function=NS(
                name="get_order_detail", arguments='{"order_id":'))]))], usage=None)
            raise ConnectionError("stream interrupted")
        client = Client([broken()])
        with patch("agent.loop.execute_tool") as execute:
            with self.assertRaises(ConnectionError):
                run_agent_turn_stream(client, "mock", ConversationContext(), self.ctx, "测试",
                    run_id="request-1", checkpoint_store=self.store)
            execute.assert_not_called()
        row = self.store.load("request-1", "U001", "session")
        self.assertEqual(row["stage"], "BEFORE_MODEL")


if __name__ == "__main__":
    unittest.main()
