"""tests/test_hooks_memory.py — F-006 EventBus Hook、Telemetry/Trajectory 落盘与多用户记忆隔离测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agent import memory
from agent.hooks import HookEvent, HookManager
from agent.loop import run_agent_turn
from agent.prompts import ConversationContext, build_system_prompt
from agent.telemetry import TrajectoryRecorder, read_trajectories
from agent.tools import ToolContext
from backend import db


class _MockCompletionsWithUsage:
    def __init__(self, responses: list[Any]) -> None:
        self._seq = list(responses)

    def create(self, **kwargs: Any) -> Any:
        item = self._seq.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _MockClient:
    def __init__(self, responses: list[Any]) -> None:
        self.chat = SimpleNamespace(completions=_MockCompletionsWithUsage(responses))


def _make_resp(
    content: str,
    tool_calls: list[Any] | None = None,
    prompt_tokens: int = 1000,
    completion_tokens: int = 100,
    cache_hit_tokens: int = 800,
) -> Any:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content, tool_calls=tool_calls or [])
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            prompt_cache_hit_tokens=cache_hit_tokens,
        ),
    )


class TestHooksTelemetryAndMemory(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_f006.db"
        self.traj_path = Path(self._tmpdir.name) / "trajectories.jsonl"
        db.init_db(db_path=self.db_path, reset=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_hook_manager_fanout_wildcard_and_fail_safe_isolation(self) -> None:
        hooks = HookManager()
        seen_exact: list[str] = []
        seen_wildcard: list[str] = []

        def broken_plugin(_ev: HookEvent) -> None:
            raise RuntimeError("模拟告警插件磁盘满故障")

        def healthy_exact(ev: HookEvent) -> None:
            seen_exact.append(ev.name)

        def healthy_wildcard(ev: HookEvent) -> None:
            seen_wildcard.append(ev.name)

        hooks.on("custom.ping", broken_plugin)
        hooks.on("custom.ping", healthy_exact)
        hooks.on("*", healthy_wildcard)

        with patch("agent.hooks.logging.warning") as mock_warn:
            hooks.emit("custom.ping", session_id="s1", user_id="U001", payload={"k": 1})
            hooks.emit("future.new_event", session_id="s1", user_id="U001")

        # 故障插件被隔离，绝不影响健康监听者和通配符监听者
        self.assertEqual(mock_warn.call_count, 1)
        self.assertEqual(seen_exact, ["custom.ping"])
        self.assertEqual(seen_wildcard, ["custom.ping", "future.new_event"])

        # 支持取消订阅
        hooks.off("*", healthy_wildcard)
        hooks.emit("another.event", session_id="s1", user_id="U001")
        self.assertEqual(len(seen_wildcard), 2)

    def test_trajectory_recorder_captures_tokens_cache_cost_and_guardrail_events(self) -> None:
        hooks = HookManager()
        recorder = TrajectoryRecorder(trajectory_path=self.traj_path).attach(hooks)

        # 同时挂载一个会炸的插件，验证它绝不影响主循环与 TrajectoryRecorder 正常落盘
        hooks.on("turn.end", lambda _ev: (_ for _ in ()).throw(ValueError("boom")))

        tc = SimpleNamespace(
            id="call_refund",
            function=SimpleNamespace(
                name="execute_refund",
                arguments='{"order_id": "ORD-1003", "refund_type": "return_refund", "return_quantity": 1}',
            ),
        )
        client = _MockClient(
            [
                _make_resp("", tool_calls=[tc], prompt_tokens=1000, completion_tokens=50, cache_hit_tokens=800),
                _make_resp(
                    "已为您提交人工加急审核（可退 ¥299.00）。",
                    prompt_tokens=1200,
                    completion_tokens=60,
                    cache_hit_tokens=1000,
                ),
            ]
        )

        ctx = ConversationContext(build_system_prompt("张伟", "VIP黑金"))
        tool_ctx = ToolContext(user_id="U001", session_id="sess-traj", db_path=self.db_path)

        with patch("agent.hooks.logging.warning"):
            reply = run_agent_turn(
                client=client,
                model="deepseek-chat",
                context=ctx,
                tool_ctx=tool_ctx,
                user_input="帮我退掉 ORD-1003 中的 1 个扩展坞",
                hooks=hooks,
            )

        self.assertIn("299", reply)
        self.assertIsNotNone(recorder.last_record)

        records = read_trajectories(self.traj_path, user_id="U001", session_id="sess-traj")
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["prompt_tokens"], 2200)
        self.assertEqual(rec["completion_tokens"], 110)
        self.assertEqual(rec["cache_hit_tokens"], 1800)
        self.assertGreater(rec["cache_hit_rate"], 0.8)
        self.assertGreater(rec["cost_cny"], 0.0)
        self.assertEqual(len(rec["guardrail_events"]), 1)
        self.assertEqual(rec["guardrail_events"][0]["action"], "REQUIRE_APPROVAL")
        self.assertEqual(rec["guardrail_events"][0]["computed_amount"], 299.0)

    def test_loop_error_hook_fires_on_llm_failure(self) -> None:
        hooks = HookManager()
        errors_seen: list[str] = []
        hooks.on("loop.error", lambda ev: errors_seen.append(ev.payload["error"]))

        client = _MockClient([RuntimeError("upstream timeout")])
        ctx = ConversationContext(build_system_prompt("张伟", "VIP黑金"))
        tool_ctx = ToolContext(user_id="U001", session_id="sess-err", db_path=self.db_path)

        with self.assertRaises(RuntimeError):
            run_agent_turn(client, "mock", ctx, tool_ctx, "测试超时", hooks=hooks)

        self.assertEqual(errors_seen, ["upstream timeout"])

    def test_memory_session_persistence_and_strict_user_isolation(self) -> None:
        # 同一 session_id 下不同 user_id（U001 vs U002）必须物理隔离，重启后各自精确恢复
        ctx1 = ConversationContext(build_system_prompt("张伟", "VIP黑金"))
        ctx1.add_user_message("张伟的私密订单 ORD-1002")
        memory.save_session(
            "shared-browser-sid",
            "U001",
            ctx1,
            ui_messages=[{"role": "user", "content": "张伟的私密订单 ORD-1002"}],
            db_path=self.db_path,
        )

        ctx2 = ConversationContext(build_system_prompt("李敏", "普通会员"))
        ctx2.add_user_message("李敏的订单 ORD-1005")
        memory.save_session(
            "shared-browser-sid",
            "U002",
            ctx2,
            ui_messages=[{"role": "user", "content": "李敏的订单 ORD-1005"}],
            db_path=self.db_path,
        )

        loaded_u1 = memory.load_session("shared-browser-sid", "U001", db_path=self.db_path)
        loaded_u2 = memory.load_session("shared-browser-sid", "U002", db_path=self.db_path)
        self.assertIsNotNone(loaded_u1)
        self.assertIsNotNone(loaded_u2)
        self.assertEqual(loaded_u1[0].to_messages()[-1]["content"], "张伟的私密订单 ORD-1002")
        self.assertEqual(loaded_u2[0].to_messages()[-1]["content"], "李敏的订单 ORD-1005")
        self.assertEqual(loaded_u1[1][0]["content"], "张伟的私密订单 ORD-1002")

        # 清空 U001 不影响 U002
        memory.clear_session("shared-browser-sid", "U001", db_path=self.db_path)
        self.assertIsNone(memory.load_session("shared-browser-sid", "U001", db_path=self.db_path))
        self.assertIsNotNone(memory.load_session("shared-browser-sid", "U002", db_path=self.db_path))


if __name__ == "__main__":
    unittest.main(verbosity=2)
