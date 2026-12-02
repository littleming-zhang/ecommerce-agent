"""tests/test_resilience.py — 生产容灾与兜底全链路离线故障注入测试。

覆盖核心故障演练：
1. SQLite WAL 模式 + busy_timeout 加固；
2. L1 瞬时超时/503 指数退避重试 vs 400/401 不可重试快速失败；
3. L2 主备热切 + 熔断器（连续失败 3 次熔断 60s 直切备路 -> 60s 后半开探测恢复）；
4. 400 context_length_exceeded 应急硬裁切自救；
5. 同参数工具连续报错 2 次死循环熔断；
6. Step 1 已落库（审批单 / 下单确认卡片），Step 2 模型断网 -> 确定性抢救回复保住单号与卡片；
7. L3 全模型不可用降级 -> 自动为售后诉求登记 ESC 人工跟进工单（且严格校验 IDOR）；
8. Web 网关 /api/health 探针 + 优雅停机 draining 排空（拒绝新请求返回 503，等待在途请求安全落盘）。
"""

from __future__ import annotations

import http.cookiejar
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener
from unittest.mock import patch

from agent import memory
from agent.context import ContextManager
from agent.hooks import HookManager
from agent.loop import TurnCancelledError, run_agent_turn, run_agent_turn_stream
from agent.prompts import ConversationContext, build_system_prompt
from agent.resilience import CircuitBreaker, ResilientLLMClient
from agent.tools import ToolContext, execute_tool
from backend import db
from web.server import ChatService, create_server


class _StatusError(RuntimeError):
    def __init__(self, msg: str, status_code: int) -> None:
        super().__init__(msg)
        self.status_code = status_code


class _SeqClient:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs: Any) -> Any:
        self.calls.append(dict(kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(kwargs)
        return item


def _mk_resp(content: str, tool_calls: list[Any] | None = None) -> Any:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content, tool_calls=tool_calls or [])
            )
        ],
        usage=SimpleNamespace(prompt_tokens=400, completion_tokens=40, prompt_cache_hit_tokens=200),
    )


class TestProductionResilience(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_resilience.db"
        db.init_db(db_path=self.db_path, reset=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_sqlite_wal_mode_and_busy_timeout_enabled(self) -> None:
        with db.get_connection(self.db_path) as conn:
            mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        self.assertEqual(mode, "wal")
        self.assertGreaterEqual(timeout, 5000)

    def test_l1_retry_transient_errors_and_fail_fast_on_non_retryable(self) -> None:
        hooks = HookManager()
        events: list[str] = []
        hooks.on("*", lambda ev: events.append(ev.name))

        # 瞬时错误：超时 -> 503 -> 第 3 次成功
        primary = _SeqClient(
            [
                TimeoutError("read timed out"),
                _StatusError("503 service unavailable", 503),
                _mk_resp("重试后成功回复"),
            ]
        )
        sleeps: list[float] = []
        client = ResilientLLMClient(
            primary_client=primary,
            primary_model="deepseek-chat",
            max_retries=2,
            base_delay=0.1,
            jitter=False,
            hooks=hooks,
            sleep_fn=sleeps.append,
        )
        resp = client.chat.completions.create(model="deepseek-chat", messages=[])
        self.assertEqual(resp.choices[0].message.content, "重试后成功回复")
        self.assertEqual(len(primary.calls), 3)
        self.assertEqual(sleeps, [0.1, 0.2])
        self.assertEqual(events.count("llm.retry"), 2)

        # 不可重试错误（401 Unauthorized）：立即失败，绝不白等重试
        primary_401 = _SeqClient([_StatusError("invalid api key", 401)])
        client_401 = ResilientLLMClient(
            primary_client=primary_401,
            primary_model="deepseek-chat",
            max_retries=2,
            base_delay=0.1,
            sleep_fn=lambda _d: None,
        )
        with self.assertRaises(_StatusError):
            client_401.chat.completions.create(model="deepseek-chat", messages=[])
        self.assertEqual(len(primary_401.calls), 1)

    def test_l2_fallback_and_circuit_breaker_open_then_half_open_recovery(self) -> None:
        now = [100.0]
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout_seconds=60.0, clock=lambda: now[0])
        hooks = HookManager()
        events: list[str] = []
        hooks.on("*", lambda ev: events.append(ev.name))

        # 主模型连续失败 2 次（每次 max_retries=0）触发熔断；之后第 3 次直接走备路不打主模型；60s 后半开探测恢复
        primary = _SeqClient(
            [
                _StatusError("503 down #1", 503),
                _StatusError("503 down #2", 503),
                _mk_resp("主模型已恢复正常"),
            ]
        )
        fallback = _SeqClient(
            [
                _mk_resp("备路回复 #1"),
                _mk_resp("备路回复 #2"),
                _mk_resp("熔断期直切备路回复 #3"),
            ]
        )
        client = ResilientLLMClient(
            primary_client=primary,
            primary_model="deepseek-chat",
            fallback_client=fallback,
            fallback_model="qwen-plus",
            max_retries=0,
            circuit_breaker=cb,
            hooks=hooks,
            sleep_fn=lambda _d: None,
        )

        with patch("agent.resilience.logging.warning"):
            r1 = client.chat.completions.create(model="deepseek-chat", messages=[])
            r2 = client.chat.completions.create(model="deepseek-chat", messages=[])
            self.assertEqual(r1.choices[0].message.content, "备路回复 #1")
            self.assertEqual(r2.choices[0].message.content, "备路回复 #2")
            self.assertEqual(cb.status()["state"], "OPEN")
            self.assertIn("llm.circuit_open", events)

            # 熔断开启期内第 3 次请求：直接走备路，主模型调用次数保持为 2！
            r3 = client.chat.completions.create(model="deepseek-chat", messages=[])
            self.assertEqual(r3.choices[0].message.content, "熔断期直切备路回复 #3")
            self.assertEqual(len(primary.calls), 2)
            self.assertEqual(fallback.calls[-1]["model"], "qwen-plus")

            # 60 秒后进入 HALF_OPEN 探测并成功 -> 熔断器恢复 CLOSED
            now[0] += 61.0
            r4 = client.chat.completions.create(model="deepseek-chat", messages=[])
            self.assertEqual(r4.choices[0].message.content, "主模型已恢复正常")
            self.assertEqual(cb.status()["state"], "CLOSED")
            self.assertEqual(len(primary.calls), 3)

    def test_context_length_400_self_heal_and_tool_loop_breaker(self) -> None:
        hooks = HookManager()
        ev_names: list[str] = []
        hooks.on("*", lambda ev: ev_names.append(ev.name))

        # 1) 400 context_length_exceeded 自动紧急裁切重试并恢复
        ctx = ConversationContext(build_system_prompt("张伟", "VIP黑金"))
        for i in range(4):
            ctx.add_user_message(f"历史第{i}轮提问")
            ctx.add_assistant_message(SimpleNamespace(content=f"历史第{i}轮答复", tool_calls=[]))

        overflow_client = _SeqClient(
            [
                _StatusError("This model's maximum context length is 65536 tokens (context_length_exceeded)", 400),
                _mk_resp("已通过紧急裁切历史正常恢复回复"),
            ]
        )
        tool_ctx = ToolContext(user_id="U001", session_id="s-ovf", db_path=self.db_path)
        reply = run_agent_turn(overflow_client, "deepseek-chat", ctx, tool_ctx, "最新一轮问题", hooks=hooks)
        self.assertIn("恢复回复", reply)
        self.assertIn("context.overflow_recovered", ev_names)
        # 第二次重试仅保留 system + 最新 1 轮（共 2 条消息）
        self.assertEqual(len(overflow_client.calls[1]["messages"]), 2)

        # 2) 同参数工具连续报错 2 次后，第 3 次触发死循环熔断 TOOL_RETRY_LIMIT_REACHED
        bad_tc = SimpleNamespace(
            id="call_bad",
            function=SimpleNamespace(name="nonexistent_tool", arguments='{"x":1}'),
        )
        loop_client = _SeqClient(
            [
                _mk_resp("", tool_calls=[bad_tc]),
                _mk_resp("", tool_calls=[bad_tc]),
                _mk_resp("", tool_calls=[bad_tc]),
                _mk_resp("已停止重复调用并告知买家。"),
            ]
        )
        ctx2 = ConversationContext(build_system_prompt("张伟", "VIP黑金"))
        reply2 = run_agent_turn(loop_client, "deepseek-chat", ctx2, tool_ctx, "测试工具死循环", hooks=hooks)
        self.assertIn("停止重复调用", reply2)
        self.assertIn("tool.loop_broken", ev_names)
        last_tool_payload = json.loads(loop_client.calls[3]["messages"][-1]["content"])
        self.assertEqual(last_tool_payload["decision_code"], "TOOL_RETRY_LIMIT_REACHED")

    def test_executed_facts_rescue_preserves_approval_and_order_card_on_step2_crash(self) -> None:
        """Step 1 已生成下单确认卡片，Step 2 断网崩溃 -> 确定性抢救保留卡片与草稿信息绝不蒸发。"""
        hooks = HookManager()
        degraded: list[dict[str, Any]] = []
        hooks.on("turn.degraded", lambda ev: degraded.append(ev.payload))

        stream_step1 = [
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None,
                            tool_calls=[
                                SimpleNamespace(
                                    index=0,
                                    id="call_card_rescue",
                                    function=SimpleNamespace(
                                        name="prepare_order_draft",
                                        arguments='{"product_id":"P003","quantity":1}',
                                    ),
                                )
                            ],
                        )
                    )
                ],
                usage=None,
            )
        ]
        client = _SeqClient([iter(stream_step1), ConnectionError("gateway disconnected on step 2")])
        ctx = ConversationContext(build_system_prompt("张伟", "VIP黑金"))
        tool_ctx = ToolContext(user_id="U001", session_id="s-rescue", db_path=self.db_path)

        deltas: list[str] = []
        cards: list[dict[str, Any]] = []
        reply, card = run_agent_turn_stream(
            client=client,
            model="deepseek-chat",
            context=ctx,
            tool_ctx=tool_ctx,
            user_input="帮我下单 1 个 P003 移动电源",
            on_text_delta=deltas.append,
            on_card=cards.append,
            hooks=hooks,
        )

        self.assertIsNotNone(card)
        assert card is not None
        self.assertEqual(card["product_id"], "P003")
        self.assertEqual(len(cards), 1)
        self.assertIn("DRF-", reply)
        self.assertIn("网络波动", reply)
        self.assertTrue("".join(deltas))
        self.assertEqual(len(degraded), 1)
        self.assertEqual(degraded[0]["mode"], "executed_facts_rescue")

    def test_l3_graceful_degradation_auto_creates_idor_safe_escalation_ticket(self) -> None:
        """L3 全模型不可用：售后带本人订单号自动建 ESC 工单；越权订单号不绑定他人订单。"""
        hooks = HookManager()
        degraded: list[dict[str, Any]] = []
        hooks.on("turn.degraded", lambda ev: degraded.append(ev.payload))

        # U002 报本人订单 ORD-1005 物流破损 -> 自动建关联 ORD-1005 的 ESC 工单
        dead_client = _SeqClient([ConnectionError("all providers down")])
        ctx = ConversationContext(build_system_prompt("李敏", "普通会员"))
        tool_ctx = ToolContext(user_id="U002", session_id="s-l3", db_path=self.db_path)
        reply = run_agent_turn(
            client=dead_client,
            model="deepseek-chat",
            context=ctx,
            tool_ctx=tool_ctx,
            user_input="我的 ORD-1005 物流滞留破损了快帮我处理",
            hooks=hooks,
            graceful_degradation=True,
        )
        self.assertIn("ESC-", reply)
        self.assertEqual(degraded[0]["mode"], "l3_offline_fallback")
        tid = degraded[0]["ticket_id"]
        with db.get_connection(self.db_path) as conn:
            row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (tid,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["user_id"], "U002")
        self.assertEqual(row["order_id"], "ORD-1005")

        # IDOR 安全测试：U002 报 U001 的 ORD-1001 -> 自动建工单但 order_id 必须为 None！
        dead_client2 = _SeqClient([ConnectionError("all providers down")])
        ctx2 = ConversationContext(build_system_prompt("李敏", "普通会员"))
        run_agent_turn(
            client=dead_client2,
            model="deepseek-chat",
            context=ctx2,
            tool_ctx=tool_ctx,
            user_input="帮我查一下 ORD-1001 退货",
            hooks=hooks,
            graceful_degradation=True,
        )
        tid2 = degraded[1]["ticket_id"]
        with db.get_connection(self.db_path) as conn:
            row2 = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (tid2,)).fetchone()
        self.assertIsNotNone(row2)
        self.assertIsNone(row2["order_id"])

    def test_gateway_health_check_and_graceful_drain_rejects_new_requests_with_503(self) -> None:
        """验证 /api/health 探针与网关优雅停机 draining：拒绝新请求返回 503，等待在途请求完成落盘。"""
        gate = threading.Event()
        started = threading.Event()

        def _slow_reply(_kwargs: dict[str, Any]) -> Any:
            started.set()
            gate.wait(timeout=3.0)
            return _mk_resp("在途请求已完成落盘")

        client = _SeqClient([_slow_reply])
        service = ChatService(client, "mock-model", db_path=self.db_path, enable_graceful_degradation=True)
        server = create_server(service, port=0)
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        base_url = f"http://127.0.0.1:{server.server_port}"
        opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))

        def _req(path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
            req = Request(
                base_url + path,
                data=json.dumps(body).encode("utf-8") if body is not None else None,
                headers={"Content-Type": "application/json"} if body is not None else {},
            )
            try:
                resp = opener.open(req)
            except HTTPError as exc:
                resp = exc
            with resp:
                return resp.status, json.load(resp)

        try:
            # 1. 正常状态 /api/health 返回 200
            st, h0 = _req("/api/health")
            self.assertEqual(st, 200)
            self.assertTrue(h0["ok"])
            self.assertFalse(h0["draining"])

            # 2. 启动一个在途聊天请求，并在其执行期间触发 begin_drain()
            in_flight_res: list[tuple[int, dict[str, Any]]] = []
            t_req = threading.Thread(
                target=lambda: in_flight_res.append(_req("/api/chat", {"message": "在途消息"})),
                daemon=True,
            )
            t_req.start()
            self.assertTrue(started.wait(timeout=2.0))

            service.begin_drain()

            # 3. draining 期间：/api/health 返回 503，新 /api/chat 与 /api/chat/stream 均被 503 清晰拒绝
            st_h, h1 = _req("/api/health")
            self.assertEqual(st_h, 503)
            self.assertTrue(h1["draining"])

            st_chat, chat_err = _req("/api/chat", {"message": "停机期间新请求"})
            self.assertEqual(st_chat, 503)
            self.assertIn("维护重启", chat_err["error"])

            st_stream, _ = _req("/api/chat/stream", {"message": "停机期间流式请求"})
            self.assertEqual(st_stream, 503)

            # 4. 放行在途请求 -> wait_for_drain 返回 True 且在途请求完整 200 落盘
            gate.set()
            self.assertTrue(service.wait_for_drain(timeout=3.0))
            t_req.join(timeout=2.0)
            self.assertEqual(in_flight_res[0][0], 200)
            self.assertEqual(in_flight_res[0][1]["reply"], "在途请求已完成落盘")
        finally:
            service.close()
            server.shutdown()
            server.server_close()
            srv_thread.join(timeout=2)

    def test_l1_tool_in_place_retry_and_structured_error_enrichment(self) -> None:
        """L1 只读工具遇瞬时异常/空结果就地重试 1 次；仍失败则补充 recovery_hint；L2 写工具绝不盲目自动重试。"""
        tool_ctx = ToolContext(user_id="U001", session_id="s-tfix", db_path=self.db_path)

        # 1) L1 工具第 1 次返回空 {}，第 2 次返回合法数据 -> 就地自愈，模型根本看不到坏结果
        calls_l1: list[int] = []

        def flaky_l1(_ctx: ToolContext, _args: dict[str, Any]) -> dict[str, Any]:
            calls_l1.append(1)
            if len(calls_l1) == 1:
                return {}
            return {"found": True, "order": {"order_id": "ORD-1001"}}

        with patch.dict("agent.tools._HANDLERS", {"get_order_detail": flaky_l1}):
            res_ok = execute_tool("get_order_detail", '{"order_id":"ORD-1001"}', tool_ctx)
        self.assertEqual(len(calls_l1), 2)
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["data"]["order"]["order_id"], "ORD-1001")

        # 2) L1 工具连续 2 次返回 None -> 补齐 TOOL_ERROR + recovery_hint，绝不返回空结果
        with patch.dict("agent.tools._HANDLERS", {"get_order_detail": lambda _c, _a: None}):
            res_empty = execute_tool("get_order_detail", '{"order_id":"ORD-1001"}', tool_ctx)
        self.assertFalse(res_empty["ok"])
        self.assertEqual(res_empty["status"], "TOOL_ERROR")
        self.assertTrue(res_empty["retryable"])
        self.assertIn("严禁", res_empty["recovery_hint"])

        # 3) L2 写工具报错绝不盲目自动重试（仅调用 1 次），并标明 retryable=False
        calls_l2: list[int] = []

        def broken_l2(_ctx: ToolContext, _args: dict[str, Any]) -> dict[str, Any]:
            calls_l2.append(1)
            raise RuntimeError("write db transient error")

        with patch.dict("agent.tools._HANDLERS", {"modify_shipping_address": broken_l2}):
            res_l2 = execute_tool(
                "modify_shipping_address",
                '{"order_id":"ORD-1001","new_address":"上海市浦东新区测试路99号"}',
                tool_ctx,
            )
        self.assertEqual(len(calls_l2), 1)
        self.assertFalse(res_l2["ok"])
        self.assertEqual(res_l2["status"], "TOOL_ERROR")
        self.assertFalse(res_l2["retryable"])
        self.assertIn("recovery_hint", res_l2)

    def test_sanitize_removes_dangling_tool_calls_and_stale_bad_tool_pairs_and_enriches_latest(self) -> None:
        """验证拼 Prompt 前：孤立/缺结果 tool_calls 精准剥离 + 历史及被取代坏工具对成对清理 + 最新一步坏输出补充引导。"""
        ctx = ConversationContext.from_messages(
            [
                {"role": "system", "content": build_system_prompt("张伟", "VIP黑金")},
                # Turn 1（历史已完成）：并行调 2 个工具（1 好 1 坏）+ 1 个孤立无响应的 tool_call
                {"role": "user", "content": "查一下我的订单"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "tc_good", "type": "function", "function": {"name": "list_my_orders", "arguments": "{}"}},
                        {"id": "tc_hist_bad", "type": "function", "function": {"name": "get_order_detail", "arguments": "{}"}},
                        {"id": "tc_missing", "type": "function", "function": {"name": "check_price_protection", "arguments": "{}"}},
                    ],
                },
                {"role": "tool", "tool_call_id": "tc_good", "content": '{"ok": true, "data": {"orders": ["ORD-1001"]}}'},
                {"role": "tool", "tool_call_id": "tc_hist_bad", "content": '{"ok": false, "status": "TOOL_ERROR", "error": "timeout"}'},
                {"role": "tool", "tool_call_id": "tc_stray", "content": '{"ok": true, "data": {"x": 1}}'},
                {"role": "assistant", "content": "已查到您的 ORD-1001 订单。"},
                # 进程中断残留的纯孤立 tool_calls（完全没有 tool 结果）
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "tc_dead_orphan", "type": "function", "function": {"name": "search_products", "arguments": "{}"}},
                    ],
                },
                # Turn 2（当前正在进行中）：Step 1 空结果（已被 Step 2 取代） -> Step 2 损坏非 JSON 结果（最新待处理）
                {"role": "user", "content": "再帮我查下 ORD-1002"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "tc_s1_empty", "type": "function", "function": {"name": "get_order_detail", "arguments": '{"order_id":"ORD-1002"}'}},
                    ],
                },
                {"role": "tool", "tool_call_id": "tc_s1_empty", "content": ""},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "tc_s2_corrupt", "type": "function", "function": {"name": "get_order_detail", "arguments": '{"order_id":"ORD-1002"}'}},
                    ],
                },
                {"role": "tool", "tool_call_id": "tc_s2_corrupt", "content": "NOT_VALID_JSON_EMPTY"},
            ]
        )

        hooks = HookManager()
        sanitized_events: list[dict[str, Any]] = []
        hooks.on("context.tools_sanitized", lambda ev: sanitized_events.append(ev.payload))

        mgr = ContextManager()
        prepared = mgr.prepare_messages(ctx, "U001", "s-san", db_path=self.db_path, hooks=hooks)

        # 收集所有残存的 tool_call_ids 与 role='tool' 的 id，必须 100% 严格一一配对！
        declared_ids = [
            tc["id"]
            for m in prepared
            if m.get("role") == "assistant"
            for tc in (m.get("tool_calls") or [])
        ]
        tool_msgs = [m for m in prepared if m.get("role") == "tool"]
        tool_ids = [m["tool_call_id"] for m in tool_msgs]

        self.assertEqual(declared_ids, tool_ids)
        # 仅保留 Turn 1 的好工具 tc_good，以及 Turn 2 最新待自纠的 tc_s2_corrupt
        self.assertEqual(declared_ids, ["tc_good", "tc_s2_corrupt"])
        # tc_hist_bad、tc_missing、tc_stray、tc_dead_orphan、tc_s1_empty 全部清理干净！
        dumped = json.dumps(prepared, ensure_ascii=False)
        for gone_id in ("tc_hist_bad", "tc_missing", "tc_stray", "tc_dead_orphan", "tc_s1_empty"):
            self.assertNotIn(gone_id, dumped)

        # 最新一步原本损坏的非 JSON 输出已被就地补充为带 recovery_hint 的标准 TOOL_ERROR JSON
        latest_payload = json.loads(tool_msgs[-1]["content"])
        self.assertFalse(latest_payload["ok"])
        self.assertEqual(latest_payload["status"], "TOOL_ERROR")
        self.assertIn("recovery_hint", latest_payload)

        # Hook 遥测完整记录清理与补充计数
        self.assertEqual(len(sanitized_events), 1)
        self.assertEqual(sanitized_events[0]["dropped_dangling_tools"], 3)  # tc_missing + tc_stray + tc_dead_orphan
        self.assertEqual(sanitized_events[0]["dropped_bad_tool_pairs"], 2)  # tc_hist_bad + tc_s1_empty
        self.assertEqual(sanitized_events[0]["enriched_latest_bad_tools"], 1)  # tc_s2_corrupt

    def test_supersede_cancels_inflight_stream_with_zero_ghost_messages(self) -> None:
        """时机 1/2a 抢占合并：旧流在未写库前收到 supersede 取消信号，立即退出且绝不写入幽灵消息到数据库。"""
        old_started = threading.Event()
        release_old = threading.Event()

        def _slow_old_stream():
            old_started.set()
            # 模拟等待首字期间（Pre-TTFT）收到新消息抢占
            release_old.wait(timeout=3.0)
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="旧的幽灵问候回复", tool_calls=None))],
                usage=None,
            )

        def _fast_new_stream():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="已合并处理：ORD-1002 可退差价 ¥100。", tool_calls=None))],
                usage=SimpleNamespace(prompt_tokens=500, completion_tokens=20, prompt_cache_hit_tokens=300),
            )

        client = _SeqClient([lambda _kw: _slow_old_stream(), lambda _kw: _fast_new_stream()])
        service = ChatService(client, "mock-model", db_path=self.db_path)
        _, browser = service.get_or_create_browser(None)

        old_outcome: list[str] = []

        def _run_old() -> None:
            try:
                service.chat_stream(browser, "你好", lambda _e, _d: None, supersede=False)
                old_outcome.append("COMPLETED")
            except TurnCancelledError:
                old_outcome.append("CANCELLED")

        t_old = threading.Thread(target=_run_old, daemon=True)
        t_old.start()
        self.assertTrue(old_started.wait(timeout=2.0))

        # 触发 supersede=True：先唤醒旧流的 cancel_event，再放行旧流迭代器观察其立即中止
        new_result_holder: list[dict[str, Any]] = []

        def _run_new() -> None:
            res = service.chat_stream(
                browser, "你好\nORD-1002 能退差价吗", lambda _e, _d: None, supersede=True
            )
            new_result_holder.append(res)

        t_new = threading.Thread(target=_run_new, daemon=True)
        t_new.start()
        # 稍等 cancel_active_turn 触发后放行旧流
        time.sleep(0.05)
        release_old.set()

        t_old.join(timeout=2.0)
        t_new.join(timeout=2.0)
        service.close()

        self.assertEqual(old_outcome, ["CANCELLED"])
        self.assertEqual(len(new_result_holder), 1)
        self.assertIn("100", new_result_holder[0]["reply"])

        # 数据库聊天记录里只有合并后的 1 问 1 答，绝无“旧的幽灵问候回复”！
        hist = memory.get_chat_history("U001", db_path=self.db_path)["messages"]
        self.assertEqual(len(hist), 2)
        self.assertEqual(hist[0]["content"], "你好\nORD-1002 能退差价吗")
        self.assertNotIn("幽灵", json.dumps(hist, ensure_ascii=False))

    def test_cancellation_refuses_to_drop_already_executed_write_tool(self) -> None:
        """写库保护底线：若 Step 1 已真实生成下单卡片，即使 Step 2 收到 cancel_event 也绝不半路丢弃。"""
        cancel_ev = threading.Event()

        stream_step1 = [
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None,
                            tool_calls=[
                                SimpleNamespace(
                                    index=0,
                                    id="call_committed_card",
                                    function=SimpleNamespace(
                                        name="prepare_order_draft",
                                        arguments='{"product_id":"P003","quantity":1}',
                                    ),
                                )
                            ],
                        )
                    )
                ],
                usage=None,
            )
        ]

        def _step2_after_cancel(_kw: dict[str, Any]):
            # 模拟 Step 1 已建好草稿卡片后，Step 2 开始前收到取消信号
            cancel_ev.set()
            return iter(
                [
                    SimpleNamespace(
                        choices=[SimpleNamespace(delta=SimpleNamespace(content="已为您生成 P003 下单确认卡片。", tool_calls=None))],
                        usage=None,
                    )
                ]
            )

        client = _SeqClient([iter(stream_step1), _step2_after_cancel])
        ctx = ConversationContext(build_system_prompt("张伟", "VIP黑金"))
        tool_ctx = ToolContext(user_id="U001", session_id="s-keep-write", db_path=self.db_path)

        reply, card = run_agent_turn_stream(
            client=client,
            model="deepseek-chat",
            context=ctx,
            tool_ctx=tool_ctx,
            user_input="帮我下单 1 个 P003",
            cancel_event=cancel_ev,
        )
        self.assertIsNotNone(card)
        self.assertIn("下单确认卡片", reply)


if __name__ == "__main__":
    unittest.main(verbosity=2)
