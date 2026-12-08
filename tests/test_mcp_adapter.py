"""MCP 业务契约与未知资金结果的离线正反例。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent.tools import ToolContext, execute_tool, recover_tool
from backend import db
from integrations.mcp_adapter import MCPPortError, MCPToolAdapter


class MCPAdapterTests(unittest.TestCase):
    def test_port_routes_server_identity_and_read_only_result(self) -> None:
        calls = []

        def caller(name, args):
            calls.append((name, args))
            if name == "commerce.get_order":
                return {"order": {"order_id": args["order_id"], "user_id": args["user_id"]}}
            raise AssertionError(name)

        adapter = MCPToolAdapter("http://127.0.0.1:8765/mcp", caller=caller)
        result = execute_tool("get_order_detail", json.dumps({"order_id": "ORD-1001", "user_id": "U999"}),
                              ToolContext("U001", ports=adapter))
        self.assertTrue(result["ok"])
        self.assertEqual(calls, [("commerce.get_order", {"order_id": "ORD-1001", "user_id": "U001"})])

    def test_finance_timeout_queries_once_and_never_resubmits(self) -> None:
        calls = []

        def caller(name, args):
            calls.append(name)
            if name == "finance.refund":
                raise TimeoutError("connection lost after write")
            if name == "finance.request_status":
                return {"found": False, "status": "UNKNOWN"}
            raise AssertionError(name)

        adapter = MCPToolAdapter("http://localhost:8765/mcp", caller=caller)
        result = adapter.refund("U001", {"order_id": "ORD-1001"}, "run-1:tool-2")
        self.assertEqual(result["decision_code"], "EXTERNAL_OUTCOME_UNKNOWN")
        self.assertEqual(calls, ["finance.refund", "finance.request_status"])
        with self.assertRaises(MCPPortError):
            adapter.refund("U001", {"order_id": "ORD-1001"}, None)

    def test_checkpoint_resume_with_no_remote_result_stays_unknown(self) -> None:
        calls = []

        def caller(name, args):
            calls.append(name)
            return {"result": None}

        adapter = MCPToolAdapter("http://localhost:8765/mcp", caller=caller)
        ctx = ToolContext("U001", request_key="run-1:tool-2", ports=adapter)
        result = recover_tool("execute_refund", json.dumps({"order_id": "ORD-1001", "refund_type": "return_refund"}), ctx)
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(calls, ["finance.recover"])

    def test_approval_timeout_reads_original_pending_request(self) -> None:
        calls = []

        def caller(name, args):
            calls.append(name)
            if name == "finance.create_pending":
                raise TimeoutError("approval committed before response")
            if name == "finance.request_status":
                return {"found": True, "status": "PENDING_APPROVAL", "result": {
                    "approval_id": "APR-1", "ticket_id": "TKT-1", "order_id": "ORD-1001", "computed_amount": 199.0}}
            raise AssertionError(name)

        adapter = MCPToolAdapter("http://localhost:8765/mcp", caller=caller)
        result = adapter.create_pending(user_id="U001", request_key="run-1:tool-2", tool_name="execute_refund")
        self.assertEqual(result["approval_id"], "APR-1")
        self.assertEqual(calls, ["finance.create_pending", "finance.request_status"])

    def test_reference_server_exposes_the_complete_contract(self) -> None:
        try:
            from integrations.mcp_reference_server import create_server
        except ImportError:
            self.skipTest("mcp optional dependency not installed")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "business.db"
            db.init_db(path, reset=True)
            server = create_server(path)
            names = {tool.name for tool in server._tool_manager.list_tools()}
            self.assertIn("commerce.search_products", names)
            self.assertIn("policy.verified_evidence", names)
            self.assertIn("finance.request_status", names)
            self.assertIn("finance.resolve_approval", names)
            self.assertEqual(len(names), 26)


if __name__ == "__main__":
    unittest.main()
