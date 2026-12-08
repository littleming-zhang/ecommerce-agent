"""tests/test_handoff_output_guard.py — 第 2 期离线单测：运行时出站护栏 + 情绪预警 + 人工坐席接管状态机。

覆盖核心验证项：
1. 运行时 Output Guardrail：实时拦截内部风控词、脱敏手机号/身份证 PII、软化违禁绝对承诺，并覆盖上下文记忆；
2. 负向情绪识别：单条强投诉词（12315/投诉）或连续 2 轮不满自动升级 high 并发出预警 Hook；
3. 人工接管状态机端到端 HTTP 闭环：
   ESC 工单入队 -> 商家点【接入人工】切 HUMAN_ASSIGNED -> 买家发消息 AI 彻底静默（0 LLM）
   -> 商家发人工回复、买家经 /api/events?after_id= 实时收到 role='human_agent'
   -> 商家点【完结并交还 AI】工单置已完结、切回 BOT_ACTIVE，且后续 AI 完整知晓人工处理结论。
"""

from __future__ import annotations

import http.cookiejar
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from agent import handoff
from agent.hooks import HookManager
from agent.loop import run_agent_turn
from agent.prompts import ConversationContext, build_system_prompt
from agent.tools import ToolContext
from backend import actions, db
from web.server import ChatService, create_server
from auth_helpers import make_auth_service, login_browser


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
        return item


def _mk_resp(content: str) -> Any:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=[]))],
        usage=SimpleNamespace(prompt_tokens=400, completion_tokens=40, prompt_cache_hit_tokens=200),
    )


class TestHandoffAndOutputGuardrail(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_phase2.db"
        db.init_db(db_path=self.db_path, reset=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_runtime_output_guardrail_sanitizes_risk_pii_and_promises(self) -> None:
        hooks = HookManager()
        sanitized_events: list[dict[str, Any]] = []
        hooks.on("guardrail.output_sanitized", lambda ev: sanitized_events.append(ev.payload))

        leaky_reply = (
            "王强您好，因为您是高风险账号（退货率 72%），我们暂无法自动退。"
            "另外为您登记了手机号 13812345678，本店保证绝对最低价且100%包赔。"
        )
        client = _SeqClient([_mk_resp(leaky_reply)])
        ctx = ConversationContext(build_system_prompt("王强", "普通会员"))
        tool_ctx = ToolContext(user_id="U003", session_id="s-outguard", db_path=self.db_path)

        reply = run_agent_turn(client, "deepseek-chat", ctx, tool_ctx, "帮我退货", hooks=hooks)
        self.assertNotIn("高风险", reply)
        self.assertNotIn("退货率", reply)
        self.assertNotIn("13812345678", reply)
        self.assertIn("138****5678", reply)
        self.assertNotIn("绝对最低价", reply)
        self.assertNotIn("100%包赔", reply)
        # 上下文末尾记录也已同步脱敏，不留污染
        self.assertEqual(ctx.to_messages()[-1]["content"], reply)
        self.assertEqual(len(sanitized_events), 1)
        codes = {v["code"] for v in sanitized_events[0]["violations"]}
        self.assertIn("INTERNAL_RISK_LEAK_REDACTED", codes)
        self.assertIn("PII_PHONE_MASKED", codes)
        self.assertIn("FORBIDDEN_PROMISE_SOFTENED", codes)

    def test_sentiment_escalation_detects_complaints_and_consecutive_frustration(self) -> None:
        hooks = HookManager()
        alerts: list[dict[str, Any]] = []
        hooks.on("handoff.sentiment_alert", lambda ev: alerts.append(ev.payload))

        # 连续 2 轮中度不满 -> 第 1 轮 elevated，第 2 轮自动升级 high 并发预警
        s1 = handoff.record_buyer_sentiment("U001", "这体验也太差了", db_path=self.db_path, hooks=hooks)
        self.assertEqual(s1["sentiment_level"], "elevated")
        self.assertEqual(len(alerts), 0)

        s2 = handoff.record_buyer_sentiment("U001", "不行我要钱", db_path=self.db_path, hooks=hooks)
        self.assertEqual(s2["sentiment_level"], "high")
        self.assertEqual(len(alerts), 1)

        # 单条强投诉词 -> 立刻 high 预警
        s3 = handoff.record_buyer_sentiment("U002", "不解决我就去12315投诉你们", db_path=self.db_path, hooks=hooks)
        self.assertEqual(s3["sentiment_level"], "high")
        self.assertEqual(len(alerts), 2)

    def test_sentiment_avoids_neutral_question_false_positive_and_decays_naturally(self) -> None:
        """中性疑问（如“行不行”）不误报负向情绪；平和消息逐步降温衰减，不永久卡死预警。"""
        q1 = handoff.record_buyer_sentiment("U004", "这个充电头给MacBook用行不行？", db_path=self.db_path)
        q2 = handoff.record_buyer_sentiment("U004", "我试试重启看行不行呢", db_path=self.db_path)
        self.assertEqual(q1["sentiment_level"], "normal")
        self.assertEqual(q2["sentiment_level"], "normal")

        # 先升温到 elevated，再发一句平和消息 -> 自动降温回 normal
        e1 = handoff.record_buyer_sentiment("U004", "这体验也太差了", db_path=self.db_path)
        self.assertEqual(e1["sentiment_level"], "elevated")
        calm = handoff.record_buyer_sentiment("U004", "好的明白，谢谢你", db_path=self.db_path)
        self.assertEqual(calm["sentiment_level"], "normal")

    def test_sliding_window_output_guard_redacts_split_chunks_without_raw_flash(self) -> None:
        """流式滑动窗口出站护栏：跨 chunk 拆分的高风险/手机号原文绝不提前裸露给前端。"""
        from agent.output_guard import SlidingWindowOutputGuard

        emitted: list[str] = []
        guard = SlidingWindowOutputGuard(send=emitted.append, holdback_chars=16)
        for piece in ("您好，因为您是高", "风险账号（退货", "率72%），登记手机138", "12345678，售价199元。"):
            guard.feed(piece)
        final_safe, violations = guard.finish()
        streamed = "".join(emitted)
        self.assertEqual(streamed, final_safe)
        self.assertNotIn("高风险", streamed)
        self.assertNotIn("72%", streamed)
        self.assertNotIn("13812345678", streamed)
        self.assertIn("138****5678", streamed)
        self.assertIn("199元", streamed)
        self.assertTrue(violations)

    def test_human_takeover_state_machine_silences_ai_and_resumes_seamlessly(self) -> None:
        """端到端 HTTP 验证：建 ESC 工单 -> 人工接管（AI 0 LLM 静默）-> 人工回复实时推买家 -> 完结交还 AI 无缝衔接。"""
        # 1. 先模拟 AI 为 U003 建好一张人工升级工单 ESC-*
        esc = actions.escalate_to_human(
            user_id="U003",
            order_id="ORD-1010",
            summary="买家耳机无声且要求额外补偿，需人工专员跟进",
            suggested_plan="核验故障视频后走质保退款 1899",
            db_path=self.db_path,
        )
        ticket_id = esc["ticket_id"]

        client = _SeqClient([_mk_resp("好的，看到专员已经为您办完 1899 元全额退款，预计 1-3 个工作日原路到账。")])
        service = ChatService(client, "mock-model", db_path=self.db_path)
        server = create_server(service, port=0, auth_service=make_auth_service(self.db_path))
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        opener = login_browser(base, "U003")
        merchant_opener = login_browser(base, "merchant")

        def _api(path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
            current = merchant_opener if path.startswith('/api/merchant/') else opener
            if path == '/api/merchant/state':
                path += '?user_id=U003'
            req = Request(
                base + path,
                data=json.dumps(body).encode("utf-8") if body is not None else None,
                headers={"Content-Type": "application/json", "X-CSRF-Token": current.csrf_token} if body is not None else {},
            )
            try:
                resp = current.open(req)
            except HTTPError as exc:
                resp = exc
            with resp:
                return resp.status, json.load(resp)

        try:
            # 切换为 U003，查看商家台已有待接工单
            _api("/api/session")
            st_m, m0 = _api("/api/merchant/state")
            self.assertEqual(st_m, 200)
            self.assertEqual(m0["handoff_overview"]["open_escalations_count"], 1)
            self.assertEqual(m0["handoff_overview"]["escalation_queue"][0]["ticket_id"], ticket_id)

            # 2. 商家点击【接入人工对话】-> 状态切为 HUMAN_ASSIGNED
            st_tk, tk_res = _api(
                "/api/merchant/handoff/takeover",
                {"user_id": "U003", "ticket_id": ticket_id, "agent_name": "售后专员·小陈"},
            )
            self.assertEqual(st_tk, 200)
            self.assertEqual(tk_res["handoff"]["mode"], "HUMAN_ASSIGNED")

            # 3. 买家在左侧发消息 -> AI 彻底静默（client.calls 仍为 0！）
            st_c, chat_res = _api("/api/chat", {"message": "专员你好，我视频已经拍好了发哪？"})
            self.assertEqual(st_c, 200)
            self.assertTrue(chat_res["human_assigned"])
            self.assertEqual(chat_res["reply"], "")
            self.assertEqual(len(client.calls), 0)
            last_buyer_msg_id = chat_res["messages"][-1]["id"]

            # 4. 商家在右侧人工台回复 -> 买家通过 /api/events?after_id= 实时拿到 role='human_agent' 气泡！
            st_rp, rp_res = _api(
                "/api/merchant/handoff/reply",
                {"user_id": "U003", "message": "王先生您好，视频已核验通过，我已为您安排 1899 元全额退款。"},
            )
            self.assertEqual(st_rp, 200)
            self.assertEqual(rp_res["message"]["role"], "human_agent")

            st_ev, ev_res = _api(f"/api/events?after_id={last_buyer_msg_id}")
            self.assertEqual(st_ev, 200)
            self.assertEqual(ev_res["handoff"]["mode"], "HUMAN_ASSIGNED")
            self.assertEqual(len(ev_res["new_messages"]), 1)
            self.assertEqual(ev_res["new_messages"][0]["role"], "human_agent")
            self.assertIn("1899", ev_res["new_messages"][0]["content"])

            # 5. 商家点击【完结工单并交还 AI】-> 工单置已完结，状态切回 BOT_ACTIVE
            st_rel, rel_res = _api(
                "/api/merchant/handoff/release",
                {"user_id": "U003", "resolution_note": "已核验故障视频并办结 1899 元全额退款"},
            )
            self.assertEqual(st_rel, 200)
            self.assertEqual(rel_res["handoff"]["mode"], "BOT_ACTIVE")
            with db.get_connection(self.db_path) as conn:
                t_row = conn.execute("SELECT status FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            self.assertEqual(t_row["status"], "已完结")

            # 6. 交还后买家追问“大概几天到账” -> AI 恢复响应且上下文里已同步人工回复与结案回执！
            st_ai, ai_res = _api("/api/chat", {"message": "好的谢谢，那退款大概几天到账？"})
            self.assertEqual(st_ai, 200)
            self.assertIn("1-3 个工作日", ai_res["reply"])
            self.assertEqual(len(client.calls), 1)
            sent_dump = json.dumps(client.calls[0]["messages"], ensure_ascii=False)
            self.assertIn("[人工专员回复]", sent_dump)
            self.assertIn("[人工结案回执]", sent_dump)
            self.assertIn("1899", sent_dump)
        finally:
            service.close()
            server.shutdown()
            server.server_close()
            srv_thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
