"""资金事务、业务防重和 checkpoint 滞后窗口的离线故障注入。"""

from __future__ import annotations

import concurrent.futures
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agent import approval
from agent.checkpoint import CheckpointStore
from agent.loop import run_agent_turn
from agent.prompts import ConversationContext
from agent.tools import ToolContext, execute_tool
from backend import actions, config, db, finance, policy
from test_checkpoint import Client, Crash, answer
from types import SimpleNamespace as NS


class TestFinanceRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "money.db"
        db.init_db(self.path)
        finance.ensure_schema(self.path)
        self.ctx = ToolContext("U002", "session", self.path, request_key="refund-one")
        self.args = {"order_id": "ORD-1006", "refund_type": "return_refund"}
    def tearDown(self):
        self.tmp.cleanup()
    def allow(self):
        config.update_policy_config(self.path, auto_refund_limit=100, auto_price_protection_limit=100,
                                    auto_coupon_limit=20)
    def refund(self, key="refund-one"):
        return actions.execute_refund("ORD-1006", "U002", "return_refund", db_path=self.path, request_key=key)
    def scalar(self, sql, args=()):
        with db.get_connection(self.path) as conn:
            return conn.execute(sql, args).fetchone()[0]

    def test_same_request_returns_original_success_before_guardrail_denies_refunded_order(self):
        self.allow()
        first = execute_tool("execute_refund", json.dumps(self.args), self.ctx)
        second = execute_tool("execute_refund", json.dumps(self.args), self.ctx)
        self.assertTrue(second["data"]["executed"])
        self.assertTrue(second["data"]["replayed"])
        self.assertEqual(first["data"]["ticket_id"], second["data"]["ticket_id"])
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM financial_ledger"), 1)

    def test_new_request_id_cannot_refund_same_business_twice(self):
        self.allow()
        self.assertTrue(self.refund()["executed"])
        self.assertFalse(self.refund("another-request")["executed"])
        self.assertEqual(self.scalar("SELECT SUM(amount_cents) FROM financial_ledger"), 8900)

    def test_parameter_conflict_and_user_isolation(self):
        self.allow()
        self.refund()
        result = actions.execute_refund("ORD-1005", "U002", "return_refund", db_path=self.path, request_key="refund-one")
        self.assertEqual(result["decision_code"], "IDEMPOTENCY_KEY_CONFLICT")
        self.assertFalse(finance.query_request("U001", "refund-one", self.path)["found"])

    def test_concurrent_same_and_different_request_keys_do_not_double_refund(self):
        self.allow()
        barrier = threading.Barrier(6)
        def call(i):
            barrier.wait()
            return self.refund("refund-one" if i < 3 else f"request-{i}")
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(call, range(6)))
        self.assertTrue(any(r["executed"] for r in results))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM financial_ledger"), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM tickets WHERE ticket_type='退货退款'"), 1)

    def test_failure_between_business_change_and_result_rolls_back_everything(self):
        self.allow()
        with patch("backend.finance._record_result", side_effect=RuntimeError("disk failure")):
            with self.assertRaises(RuntimeError):
                self.refund()
        self.assertEqual(db.get_order_detail("ORD-1006", "U002", self.path)["status"], "已签收")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM financial_ledger"), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM financial_requests"), 0)
        self.assertTrue(self.refund()["executed"])

    def test_real_process_exit_before_and_after_commit(self):
        self.allow()
        script = '''import os,sys
from pathlib import Path
from backend import finance
if sys.argv[2] == "before":
    def crash(*a,**k): os._exit(21)
    finance._record_result = crash
finance.submit("U002","execute_refund",{"order_id":"ORD-1006","refund_type":"return_refund"},
               request_key="process-request",db_path=Path(sys.argv[1]))
os._exit(22)
'''
        root = Path(__file__).resolve().parents[1]
        proc = subprocess.run([sys.executable, "-c", script, str(self.path), "before"], cwd=root, capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 21, proc.stderr.decode(errors="replace"))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM financial_ledger"), 0)
        self.assertEqual(db.get_order_detail("ORD-1006", "U002", self.path)["status"], "已签收")
        proc = subprocess.run([sys.executable, "-c", script, str(self.path), "after"], cwd=root, capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 22, proc.stderr.decode(errors="replace"))
        result = self.refund("process-request")
        self.assertTrue(result["replayed"])
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM financial_ledger"), 1)

    def test_refund_committed_but_after_tool_checkpoint_not_saved(self):
        self.allow()
        store = CheckpointStore(self.path)
        original = store.save
        def crash(*args, **kwargs):
            if args[2] == "AFTER_TOOL":
                raise Crash()
            return original(*args, **kwargs)
        tool = NS(content="", tool_calls=[NS(id="refund_call", function=NS(
            name="execute_refund", arguments=json.dumps(self.args)))])
        with patch.object(store, "save", side_effect=crash):
            with self.assertRaises(Crash):
                run_agent_turn(Client([tool]), "mock", ConversationContext(), self.ctx, "测试",
                               run_id="gap-run", checkpoint_store=store)
        self.assertEqual(store.load("gap-run", "U002", "session")["stage"], "BEFORE_TOOL")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM financial_ledger"), 1)
        client = Client([answer("已退89元")])
        with patch("backend.finance._apply", side_effect=AssertionError("must not execute twice")):
            run_agent_turn(client, "mock", ConversationContext(), self.ctx, "测试", run_id="gap-run",
                           resume=True, checkpoint_store=store)
        result = json.loads(client.requests[0]["messages"][-1]["content"])["data"]
        self.assertTrue(result["replayed"])
        self.assertTrue(result["executed"])

    def test_approval_result_and_event_rollback_then_concurrent_retry(self):
        execute_tool("execute_refund", json.dumps(self.args), self.ctx)
        aid = approval.list_approvals(db_path=self.path)[0]["approval_id"]
        with patch("backend.finance._event", side_effect=RuntimeError("notification write failed")):
            with self.assertRaises(RuntimeError):
                approval.resolve_approval(aid, True, db_path=self.path)
        self.assertEqual(approval.list_approvals(db_path=self.path)[0]["status"], "PENDING")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM financial_ledger"), 0)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: approval.resolve_approval(aid, True, db_path=self.path), range(2)))
        self.assertEqual(sum(r["ok"] for r in results), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM financial_ledger"), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM session_events"), 1)
        self.assertTrue(execute_tool("execute_refund", json.dumps(self.args), self.ctx)["data"]["executed"])

    def test_changed_approval_amount_requires_review(self):
        ctx = ToolContext("U001", "session", self.path, request_key="pp")
        execute_tool("execute_refund", '{"order_id":"ORD-1002","refund_type":"price_protection"}', ctx)
        aid = approval.list_approvals(db_path=self.path)[0]["approval_id"]
        with db.get_connection(self.path) as conn:
            conn.execute("UPDATE products SET price=1799 WHERE product_id='P001'")
        result = approval.resolve_approval(aid, True, db_path=self.path)
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM financial_ledger"), 0)

    def test_concurrent_price_protection_and_coupon_business_uniqueness(self):
        self.allow()
        def pp(i):
            return actions.execute_refund("ORD-1002", "U001", "price_protection", db_path=self.path, request_key=f"pp-{i}")
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(pp, range(3)))
        self.assertEqual(sum(r["executed"] for r in results), 1)
        def coupon(i):
            return actions.issue_apology_coupon("ORD-1005", "U002", 20, "物流安抚", db_path=self.path, request_key=f"coupon-{i}")
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(coupon, range(3)))
        self.assertEqual(sum(r["executed"] for r in results), 1)

    def test_nonfinite_amounts_and_over_refund_are_rejected(self):
        self.allow()
        with self.assertRaises(ValueError):
            config.update_policy_config(self.path, auto_refund_limit=float("nan"))
        result = execute_tool("issue_apology_coupon", '{"order_id":"ORD-1005","amount":NaN,"reason":"x"}', self.ctx)
        self.assertFalse(result["ok"])
        self.assertEqual(result["decision_code"], "INVALID_TOOL_ARGS")
        denied = execute_tool("issue_apology_coupon", '{"order_id":"ORD-1005","amount":NaN,"reason":"x"}', replace(self.ctx, request_key=None))
        self.assertEqual(denied["guardrail_action"], "DENY")
        with db.get_connection(self.path) as conn:
            conn.execute("INSERT INTO tickets (ticket_id,order_id,user_id,ticket_type,status,amount,summary,created_at) VALUES ('old','ORD-1006','U002','价保退款','已完结',10,'old','2026-12-01')")
        self.assertFalse(self.refund()["executed"])
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM financial_ledger"), 0)

    def test_money_rounding_is_decimal_half_up(self):
        result = policy.calculate_refund_amount({"quantity": 2, "original_amount": 5.57,
            "paid_amount": 5.57, "coupon_discount": 0, "has_gift": False}, 1)
        self.assertEqual(result["refund_amount"], 2.79)
        self.assertEqual(finance.cents("2.785"), 279)


if __name__ == "__main__":
    unittest.main()
