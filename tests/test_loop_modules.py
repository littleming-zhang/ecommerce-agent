"""验证拆分后的模块边界、流式协议和可恢复控制状态。"""

from __future__ import annotations

import ast
import json
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

from agent import handoff, llm, loop, output_guard, runtime
from agent.loop_guard import LoopGuard


class ClosingStream:
    def __init__(self, chunks, failure=None):
        self.chunks = chunks
        self.failure = failure
        self.closed = False

    def __iter__(self):
        yield from self.chunks
        if self.failure is not None:
            raise self.failure

    def close(self):
        self.closed = True


def make_client(response):
    create = Mock(return_value=response)
    return NS(chat=NS(completions=NS(create=create))), create


def chunk(text=None, calls=None):
    return NS(choices=[NS(delta=NS(content=text, tool_calls=calls))], usage=None)


class TestLoopModules(unittest.TestCase):
    def test_module_dependencies_keep_policies_outside_orchestrator(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("preflight", "loop_guard", "fallback", "output_guard", "llm", "runtime"):
            tree = ast.parse((root / "agent" / f"{name}.py").read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    self.assertNotEqual(node.module, "agent.loop", name)
                    if node.module == "agent":
                        self.assertNotIn("loop", [item.name for item in node.names], name)
                elif isinstance(node, ast.Import):
                    self.assertNotIn("agent.loop", [item.name for item in node.names], name)
        tree = ast.parse((root / "agent" / "loop.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                self.assertFalse((node.module or "").startswith("backend"))
            elif isinstance(node, ast.Import):
                self.assertFalse(any(item.name == "re" or item.name.startswith("backend") for item in node.names))
        self.assertIs(loop.TurnCancelledError, runtime.TurnCancelledError)

    def test_guard_roundtrip_preserves_pending_write_lock_and_search_budget(self):
        guard = LoopGuard()
        guard.record_after_call("execute_refund", '{"order_id":"ORD-1003"}', {
            "ok": True, "guardrail_action": "REQUIRE_APPROVAL",
            "data": {"order_id": "ORD-1003"},
        })
        for keyword in ("a", "b"):
            guard.record_after_call("search_products", json.dumps({"keyword": keyword}), {"ok": True})
        restored = LoopGuard.from_state(json.loads(json.dumps(guard.to_state())))
        blocked, _, _ = restored.before_call("execute_refund", '{"order_id":"ORD-1003","return_quantity":2}', 2)
        self.assertEqual(blocked["decision_code"], "GUARDRAIL_LOCKED_IN_TURN")
        blocked, _, _ = restored.before_call("search_products", '{"keyword":"c"}', 2)
        self.assertEqual(blocked["decision_code"], "SEARCH_SPIN_DETECTED")
        restored.call_history.append("new-call")
        self.assertNotIn("new-call", guard.call_history)

    def test_sync_transport_preserves_provider_response(self):
        message = NS(content="查询完成", tool_calls=[])
        response = NS(choices=[NS(message=message)])
        client, create = make_client(response)
        request = {"model": "mock", "messages": []}
        actual, usage = llm.request_model(client, request)
        self.assertIs(actual, message)
        self.assertIs(usage, response)
        create.assert_called_once_with(**request)

    def test_stream_transport_assembles_tool_fragments_and_closes(self):
        usage_chunk = NS(choices=[], usage=NS(prompt_tokens=10))
        stream = ClosingStream([
            chunk("正在", [NS(index=0, id="call_", function=NS(name="get_order_", arguments='{"order_id":'))]),
            chunk("查询", [NS(index=0, id="1", function=NS(name="detail", arguments='"ORD-1001"}'))]),
            usage_chunk,
        ])
        client, create = make_client(stream)
        deltas, checks = [], []
        request = {"model": "mock", "messages": []}
        message, usage = llm.request_model(
            client, request, streaming=True, on_text_delta=deltas.append,
            check_cancelled=lambda: checks.append(True),
        )
        self.assertEqual(message.content, "正在查询")
        self.assertEqual(deltas, ["正在", "查询"])
        self.assertEqual(len(checks), 3)
        self.assertIs(usage, usage_chunk)
        self.assertTrue(stream.closed)
        call = message.tool_calls[0]
        self.assertEqual(call.id, "call_1")
        self.assertEqual(call.function.name, "get_order_detail")
        self.assertEqual(json.loads(call.function.arguments), {"order_id": "ORD-1001"})
        self.assertTrue(create.call_args.kwargs["stream"])
        self.assertNotIn("stream", request)

    def test_stream_transport_closes_on_cancellation_and_provider_error(self):
        for cancelled in (True, False):
            with self.subTest(cancelled=cancelled):
                stream = ClosingStream([chunk("部分内容")], ConnectionError("interrupted"))
                client, _ = make_client(stream)

                def check():
                    if cancelled:
                        raise runtime.TurnCancelledError("cancelled")

                with self.assertRaises(runtime.TurnCancelledError if cancelled else ConnectionError):
                    llm.request_model(client, {"model": "mock"}, streaming=True, check_cancelled=check)
                self.assertTrue(stream.closed)

    def test_output_guard_shared_by_handoff_preserves_public_numbers(self):
        self.assertIs(handoff.sanitize_outbound_reply, output_guard.sanitize_outbound_reply)
        safe, violations = output_guard.sanitize_outbound_reply(
            "100W商品售价199元，退款299元；高风险账号，手机13800138000。"
        )
        for value in ("100W", "199", "299", "138****8000"):
            self.assertIn(value, safe)
        self.assertNotIn("高风险", safe)
        self.assertNotIn("13800138000", safe)
        self.assertTrue(violations)


if __name__ == "__main__":
    unittest.main()
