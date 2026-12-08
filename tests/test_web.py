"""网页入口离线集成测试：HTTP -> 会话 -> Agent Loop -> 模型回复。"""

from __future__ import annotations

import http.cookiejar
import copy
import base64
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener
from unittest.mock import patch

from agent import approval, memory
from backend import actions, db
from web.server import ChatService, create_server
from auth_helpers import make_auth_service, login_browser


class MockCompletions:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.requests.append(copy.deepcopy(kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if kwargs.get("stream"):
            return iter(response)
        return SimpleNamespace(choices=[SimpleNamespace(message=response)])


def answer(text: str) -> Any:
    return SimpleNamespace(content=text, tool_calls=[])


class TestWebChat(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "web.db"
        self.completions = MockCompletions([])
        client = SimpleNamespace(chat=SimpleNamespace(completions=self.completions))
        self.service = ChatService(client, "mock-model", db_path=self.db_path)
        self.auth = make_auth_service(self.db_path)
        self.server = create_server(self.service, port=0, auth_service=self.auth)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.browser = login_browser(self.base_url)
        self.merchant_browser = login_browser(self.base_url, "merchant")

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.service.close()
        self.tempdir.cleanup()

    def api(self, path: str, body: dict[str, Any] | None = None, browser: Any = None) -> tuple[int, dict[str, Any]]:
        browser = browser or (self.merchant_browser if path.startswith('/api/merchant/') else self.browser)
        request = Request(
            self.base_url + path,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers={"Content-Type": "application/json", "X-CSRF-Token": browser.csrf_token} if body is not None else {},
        )
        try:
            response = (browser or self.browser).open(request)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, json.load(response)

    def login(self, username, browser=None):
        browser = login_browser(self.base_url, username, browser or self.browser)
        return self.api('/api/session', browser=browser)

    def test_page_and_chat_call_agent_with_multiturn_context(self) -> None:
        with self.browser.open(self.base_url + "/") as response:
            self.assertIn("极客数码", response.read().decode("utf-8"))
        status, state = self.api("/api/session")
        self.assertEqual(status, 200)
        self.assertEqual(state["user"]["id"], "U001")
        self.assertNotIn("is_high_risk", json.dumps(state))

        self.completions.responses.extend([answer("您好，已收到第一条消息。"), answer("第二轮也收到了。")])
        status, first = self.api("/api/chat", {"message": "第一条消息"})
        self.assertEqual(status, 200)
        self.assertEqual(first["reply"], "您好，已收到第一条消息。")
        self.api("/api/chat", {"message": "第二条消息"})
        second_request = self.completions.requests[1]
        self.assertEqual([m["role"] for m in second_request["messages"]], ["system", "user", "assistant", "user"])
        self.assertEqual(second_request["messages"][-1]["content"], "第二条消息")
        self.assertEqual(len(self.api("/api/session")[1]["messages"]), 4)

    def test_merchant_csv_import_role_preview_and_publish(self) -> None:
        csv_text = ("product_id,name,category,price,stock,supports_7day_no_reason,"
                    "activation_voids_return,warranty_days,specs\n"
                    "SHOP-1,商家耳机,音频,299,5,1,1,365,蓝牙耳机\n")
        data_url = "data:text/csv;base64," + base64.b64encode(csv_text.encode()).decode()
        body = {"data_url": data_url, "preview": True}
        self.assertEqual(self.api("/api/merchant/import/catalog", body, browser=self.browser)[0], 403)
        status, preview = self.api("/api/merchant/import/catalog", body)
        self.assertEqual(status, 200)
        self.assertEqual(preview["count"], 1)
        self.assertFalse(any(p["product_id"] == "SHOP-1" for p in db.filter_products_sql(db_path=self.db_path)))
        status, published = self.api("/api/merchant/import/catalog", {"data_url": data_url})
        self.assertEqual(status, 200)
        self.assertEqual(published["count"], 1)
        self.assertTrue(any(p["product_id"] == "SHOP-1" for p in db.filter_products_sql(db_path=self.db_path)))

    def test_request_id_replays_and_rejects_changed_payload(self) -> None:
        self.completions.responses.append(answer("已收到"))
        body = {"message": "测试同一次提交", "request_id": "http-request-1"}
        self.assertEqual(self.api("/api/chat", body)[0], 200)
        self.assertEqual(self.api("/api/chat", body)[0], 200)
        self.assertEqual(len(self.completions.requests), 1)
        self.assertEqual(len(self.api("/api/session")[1]["messages"]), 2)
        self.assertEqual(self.api("/api/chat", {**body, "message": "不同消息"})[0], 409)
        status, result = self.api("/api/runs/status?request_id=http-request-1")
        self.assertEqual(status, 200)
        self.assertEqual(result["stage"], "COMPLETED")

    def test_relogin_isolates_context_and_tool_uses_server_identity(self) -> None:
        self.api("/api/session")
        status, state = self.login("U002")
        self.assertEqual(status, 200)
        self.assertEqual(state["messages"], [])
        tool_call = SimpleNamespace(id="call_1", function=SimpleNamespace(name="get_order_detail", arguments='{"order_id":"ORD-1002"}'))
        self.completions.responses.extend([SimpleNamespace(content="", tool_calls=[tool_call]), answer("当前账号未查到该订单。")])
        self.api("/api/chat", {"message": "查 ORD-1002", "user_id": "U001"})
        tool_result = self.completions.requests[1]["messages"][-1]["content"]
        self.assertFalse(json.loads(tool_result)["data"]["found"])
        self.assertIn("李敏", self.completions.requests[0]["messages"][0]["content"])

    def test_rejects_invalid_input_and_keeps_history_on_model_error(self) -> None:
        self.api("/api/session")
        self.assertEqual(self.api("/api/chat", {"message": "   "})[0], 400)
        self.assertEqual(self.api("/api/session", {"user_id": "U999"})[0], 404)
        self.completions.responses.extend([RuntimeError("mock outage"), answer("恢复正常")])
        with patch("web.server.logging.exception"):
            self.assertEqual(self.api("/api/chat", {"message": "测试失败"})[0], 502)
        self.assertEqual(self.api("/api/session")[1]["messages"], [])
        self.assertEqual(self.api("/api/chat", {"message": "测试重试"})[1]["reply"], "恢复正常")
        self.assertEqual(self.completions.requests[1]["messages"][-1]["content"], "测试重试")

    def test_browser_sessions_are_isolated(self) -> None:
        other = login_browser(self.base_url)
        self.login("U002")
        self.assertEqual(self.api("/api/session", browser=other)[1]["user"]["id"], "U001")

    def test_proactive_approval_notification_without_buyer_speaking(self) -> None:
        """端到端验证：买家提交审批后一句话不说，商家批准后前端轮询 /api/events 立刻收到气泡，且上下文同步。"""
        other = login_browser(self.base_url)
        self.api("/api/session")
        self.api("/api/session", browser=other)

        # 1. 买家 U001 申请 ORD-1003 退 1 件 -> Guardrail 创建 PENDING 审批单
        tool_call = SimpleNamespace(
            id="call_refund_1",
            function=SimpleNamespace(
                name="execute_refund",
                arguments='{"order_id":"ORD-1003","refund_type":"return_refund","return_quantity":1}',
            ),
        )
        self.completions.responses.extend(
            [
                SimpleNamespace(content="", tool_calls=[tool_call]),
                answer("已为您提交人工加急审核（核算可退 ¥299.00）。"),
                answer("原路退回一般 1-3 个工作日到账。"),
            ]
        )
        status, chat_res = self.api("/api/chat", {"message": "把 ORD-1003 退掉 1 个"})
        self.assertEqual(status, 200)
        self.assertIn("299", chat_res["reply"])

        pending = approval.list_approvals(status="PENDING", db_path=self.db_path)
        self.assertEqual(len(pending), 1)

        # 2. 商家后台点击【批准】
        resolved = approval.resolve_approval(
            pending[0]["approval_id"], approve=True, decision_note="核实无误", db_path=self.db_path
        )
        self.assertTrue(resolved["ok"])

        # 3. 买家一句话不说，浏览器后台轮询 GET /api/events -> 立刻拿到主动推送气泡！
        status, ev_res = self.api("/api/events")
        self.assertEqual(status, 200)
        self.assertEqual(len(ev_res["events"]), 1)
        self.assertIn("299.00", ev_res["events"][0]["content"])
        self.assertEqual(ev_res["messages"][-1]["content"], ev_res["events"][0]["content"])

        # 再次轮询不重复推送；其他浏览器会话看不到该通知
        self.assertEqual(self.api("/api/events")[1]["events"], [])
        self.assertEqual(self.api("/api/events", browser=other)[1]["events"], [])

        # 4. 买家看完推送气泡后追问“几天到账” -> 上下文里已经同步了 [审批回执]，Agent 无缝衔接！
        status, followup = self.api("/api/chat", {"message": "那大概几天到账？"})
        self.assertEqual(status, 200)
        last_req_messages = self.completions.requests[-1]["messages"]
        receipts = [
            m["content"]
            for m in last_req_messages
            if m["role"] == "system" and m["content"].startswith("[审批回执]")
        ]
        self.assertEqual(len(receipts), 1)
        self.assertIn("299.00", receipts[0])

    def test_merchant_config_approval_resolve_trajectory_and_reset_end_to_end(self) -> None:
        """端到端验证双视角后台：动态调额 -> 高风险仍拦审 -> 商家后台一键批准 -> 买家自动收气泡 -> 轨迹入账 -> 一键重置。"""
        # 1. 初始商家策略默认 Fail-Closed ¥0
        status, m0 = self.api("/api/merchant/state")
        self.assertEqual(status, 200)
        self.assertEqual(m0["config"]["auto_refund_limit"], 0.0)
        self.assertEqual(m0["pending_count"], 0)

        # 2. 负数额度被 400 拦截；合法调额到 ¥100 成功落库
        self.assertEqual(self.api("/api/merchant/config", {"auto_refund_limit": -5})[0], 400)
        status, cfg_res = self.api("/api/merchant/config", {"auto_refund_limit": 100.0})
        self.assertEqual(status, 200)
        self.assertEqual(cfg_res["config"]["auto_refund_limit"], 100.0)

        # 3. 切换为高风险账号 U003 并申请 ¥89 小额退货 -> 虽在 ¥100 内但仍被高风险规则拦进审批队列
        self.api("/api/session")
        self.login("U003")
        tc = SimpleNamespace(
            id="call_u003_ref",
            function=SimpleNamespace(
                name="execute_refund",
                arguments='{"order_id":"ORD-1011","refund_type":"return_refund"}',
            ),
        )
        self.completions.responses.extend(
            [
                SimpleNamespace(content="", tool_calls=[tc]),
                answer("已为您提交人工加急复核，请留意通知。"),
            ]
        )
        self.assertEqual(self.api("/api/chat", {"message": "帮我退掉 ORD-1011"})[0], 200)

        # 4. 商家后台看到待审单（带真实风控原因）+ 轨迹已记录
        status, m1 = self.api("/api/merchant/state")
        self.assertEqual(status, 200)
        self.assertEqual(m1["pending_count"], 1)
        apr = m1["approvals"][0]
        self.assertIn("高风险账号", apr["audit_reason"])
        self.assertGreaterEqual(m1["telemetry_summary"]["total_turns"], 1)

        # 5. 商家通过 HTTP API 点击【批准】 -> 买家不发言即可通过 /api/events 拿到回执气泡
        status, res_ok = self.api(
            "/api/merchant/approvals/resolve",
            {"approval_id": apr["approval_id"], "approve": True, "decision_note": "复核通过放行"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(res_ok["merchant"]["pending_count"], 0)

        status, ev_res = self.api("/api/events")
        self.assertEqual(status, 200)
        self.assertEqual(len(ev_res["events"]), 1)
        self.assertIn("89.00", ev_res["events"][0]["content"])

        # 6. 一键重置演示环境 -> 审批清空、额度恢复默认 ¥0
        status, reset_res = self.api("/api/merchant/reset", {})
        self.assertEqual(status, 200)
        self.assertEqual(reset_res["merchant"]["pending_count"], 0)
        self.assertEqual(reset_res["merchant"]["config"]["auto_refund_limit"], 0.0)

    def test_single_timeline_persistence_and_cursor_pagination(self) -> None:
        """验证单流按 user_id 持久化（不依赖 Cookie）+ 上滑游标分页加载。"""
        # 写入 20 条属于 U001 的历史消息
        for i in range(1, 21):
            role = "user" if i % 2 == 1 else "assistant"
            memory.append_chat_message("U001", role, f"历史消息-{i}", db_path=self.db_path)

        # 全新浏览器（无任何 Cookie）首次打开 /api/session -> 自动加载最新 15 条 + has_more=True
        fresh_browser = login_browser(self.base_url)
        status, state = self.api("/api/session", browser=fresh_browser)
        self.assertEqual(status, 200)
        self.assertEqual(len(state["messages"]), 15)
        self.assertEqual(state["messages"][0]["content"], "历史消息-6")
        self.assertEqual(state["messages"][-1]["content"], "历史消息-20")
        self.assertTrue(state["has_more"])
        self.assertIsNotNone(state["next_before_id"])

        # 上滑加载下一页 -> 返回剩余 5 条更早记录，且 has_more=False
        status, page2 = self.api(
            f"/api/history?before_id={state['next_before_id']}&limit=15",
            browser=fresh_browser,
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(page2["messages"]), 5)
        self.assertEqual(page2["messages"][0]["content"], "历史消息-1")
        self.assertEqual(page2["messages"][-1]["content"], "历史消息-5")
        self.assertFalse(page2["has_more"])

        # 切换到 U002（无历史）再切回 U001 -> U001 历史完整保留不被清空！
        self.assertEqual(self.login("U002", fresh_browser)[1]["messages"], [])
        back = self.login("U001", fresh_browser)[1]
        self.assertEqual(len(back["messages"]), 15)
        self.assertEqual(back["messages"][-1]["content"], "历史消息-20")

    def test_sse_streaming_chat_with_order_draft_card_and_confirm(self) -> None:
        """端到端验证 SSE 流式输出 + 下单确认卡片 + 点击确认真实扣库存建新单 + 缺货拦截。"""
        # 1. 缺货机械键盘 P005 不能下单
        oos = actions.prepare_order_draft("P005", "U001", quantity=1, db_path=self.db_path)
        self.assertFalse(oos["executed"])
        self.assertEqual(oos["decision_code"], "INSUFFICIENT_STOCK")

        # 2. 构造流式响应：第 1 步流式吐出 prepare_order_draft 工具调用，第 2 步逐字流式吐出回复
        stream_step1 = [
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None,
                            tool_calls=[
                                SimpleNamespace(
                                    index=0,
                                    id="call_ord_1",
                                    function=SimpleNamespace(name="prepare_order_draft", arguments='{"product_id":'),
                                )
                            ],
                        )
                    )
                ],
                usage=None,
            ),
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None,
                            tool_calls=[
                                SimpleNamespace(
                                    index=0,
                                    id=None,
                                    function=SimpleNamespace(name=None, arguments='"P003","quantity":1}'),
                                )
                            ],
                        )
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=600, completion_tokens=20, prompt_cache_hit_tokens=400),
            ),
        ]
        stream_step2 = [
            SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="已为您生成", tool_calls=None))],
                usage=None,
            ),
            SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="下单确认卡片，请核对后点击确认。", tool_calls=None))],
                usage=SimpleNamespace(prompt_tokens=700, completion_tokens=25, prompt_cache_hit_tokens=500),
            ),
        ]
        self.completions.responses.extend([stream_step1, stream_step2])

        # 调用 /api/chat/stream
        self.api("/api/session")
        req = Request(
            self.base_url + "/api/chat/stream",
            data=json.dumps({"message": "帮我买 1 个 MagSlim 移动电源"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-CSRF-Token": self.browser.csrf_token},
        )
        with self.browser.open(req) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
            raw_sse = resp.read().decode("utf-8")

        self.assertIn("event: status", raw_sse)
        self.assertIn("event: card", raw_sse)
        self.assertIn("event: delta", raw_sse)
        self.assertIn("event: done", raw_sse)
        self.assertIn("已为您生成", raw_sse)

        # 未点确认前：库存保持 65，不提前扣库存
        with db.get_connection(self.db_path) as conn:
            stock_before = conn.execute("SELECT stock FROM products WHERE product_id = 'P003'").fetchone()["stock"]
        self.assertEqual(stock_before, 65)

        # 取出生成的卡片 draft_id，买家点击【确认下单】
        state = self.api("/api/session")[1]
        assistant_msg = state["messages"][-1]
        self.assertIn("card", assistant_msg)
        draft_id = assistant_msg["card"]["draft_id"]

        status, confirmed = self.api(
            "/api/orders/confirm",
            {"draft_id": draft_id, "approve": True, "shipping_address": "上海市浦东新区碧波路690号"},
        )
        self.assertEqual(status, 200)
        new_oid = confirmed["order"]["order_id"]
        self.assertTrue(new_oid.startswith("ORD-"))

        # 验证真实扣库存（65 -> 64）、真实生成待发货新订单、历史卡片状态更新为 CONFIRMED
        with db.get_connection(self.db_path) as conn:
            stock_after = conn.execute("SELECT stock FROM products WHERE product_id = 'P003'").fetchone()["stock"]
        self.assertEqual(stock_after, 64)
        new_order = db.get_order_detail(new_oid, "U001", self.db_path)
        self.assertIsNotNone(new_order)
        self.assertEqual(new_order["status"], "待发货")
        self.assertIn("碧波路690号", new_order["shipping_address"])

        # 防重复点击确认
        self.assertEqual(self.api("/api/orders/confirm", {"draft_id": draft_id, "approve": True})[0], 400)

        # 刷新页面后，历史消息里的卡片依然保持 CONFIRMED 且展示新订单号
        reloaded = self.api("/api/session")[1]["messages"]
        card_msgs = [m for m in reloaded if "card" in m]
        self.assertEqual(card_msgs[-1]["card"]["status"], "CONFIRMED")
        self.assertEqual(card_msgs[-1]["card"]["order_id"], new_oid)


if __name__ == "__main__":
    unittest.main()
