"""tests/test_context_engineering.py — 上下文工程全链路离线单测。

覆盖核心验证项：
1. 工具输出 2 层截断（业务 limit 分页 + 兜底 4000 字符硬截断）；
2. Stage 1：超过最近 K=2 轮的历史 role='tool' JSON 0ms 原地折叠，保留 tool_call_id 协议完整；
3. 单轮多步 ReAct 途中触发 Stage 2 滚动压缩（Step 2 前自动压缩早期已完成轮次，当前轮 Step 1 工具结果完好保留，且绝不塞 user_profile）；
4. 二次滚动压缩（游标推进 + 旧摘要与新增切片增量合并 + 持久化恢复）；
5. 压缩接口异常 Fail-Safe（绝不推进游标）+ Stage 3 单轮极端防爆兜底（折叠本轮更早步骤，保留最新一步工具原 JSON）；
6. 长期用户画像：硬事实 0 LLM 且严格不含风控敏感字段；软偏好仅读买家原话 + 4 层 JSON 防御（JSON Mode、围栏剥离、Schema/隐私清洗、非法输出不覆盖旧库）。
"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agent import handoff, memory
from agent.context import (
    DEFAULT_PROFILE_CRON_INTERVAL_SECONDS,
    ContextConfig,
    ContextManager,
    ProfileCronScheduler,
    UserProfileWorker,
    parse_and_validate_profile_json,
)
from agent.hooks import HookManager
from agent.loop import run_agent_turn
from agent.prompts import ConversationContext, build_system_prompt
from agent.tools import ToolContext, execute_tool, truncate_tool_result
from backend import db


class _SeqMockCompletions:
    def __init__(self, responses: list[Any], reject_response_format: bool = False) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.reject_response_format = reject_response_format

    def create(self, **kwargs: Any) -> Any:
        if self.reject_response_format and "response_format" in kwargs:
            raise TypeError("unexpected keyword argument 'response_format'")
        self.requests.append(copy.deepcopy(kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _mk_resp(content: str, tool_calls: list[Any] | None = None) -> Any:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content, tool_calls=tool_calls or [])
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=800, completion_tokens=60, prompt_cache_hit_tokens=500
        ),
    )


def _append_completed_tool_turn(
    ctx: ConversationContext,
    user_text: str,
    tc_id: str,
    tool_name: str,
    tool_result: dict[str, Any],
    assistant_reply: str,
) -> None:
    ctx.add_user_message(user_text)
    tc = SimpleNamespace(
        id=tc_id,
        function=SimpleNamespace(name=tool_name, arguments='{"order_id":"ORD-1003"}'),
    )
    ctx.add_assistant_message(SimpleNamespace(content="", tool_calls=[tc]))
    ctx.add_tool_result(tc_id, tool_result)
    ctx.add_assistant_message(SimpleNamespace(content=assistant_reply, tool_calls=[]))


class TestContextEngineering(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_ctx.db"
        db.init_db(db_path=self.db_path, reset=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_elevated_sentiment_changes_only_slot_four_guidance(self) -> None:
        context = ConversationContext(system_prompt=build_system_prompt("U001"))
        context.add_user_message("这体验也太差了")
        handoff.record_buyer_sentiment("U001", "这体验也太差了", db_path=self.db_path)
        messages = ContextManager().prepare_messages(context, "U001", "s-sentiment", db_path=self.db_path)
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[-2]["role"], "system")
        self.assertIn("本轮服务语气提示", messages[-2]["content"])
        self.assertIn("不得因情绪跳过资格", messages[-2]["content"])
        self.assertEqual(messages[-1]["content"], "这体验也太差了")

    def test_two_layer_tool_output_truncation(self) -> None:
        """验证第 1 层业务 limit 与第 2 层统一字符上限硬截断。"""
        tool_ctx = ToolContext(user_id="U002", session_id="s-trunc", db_path=self.db_path)

        # U002 预置 5 笔订单，limit=2 应只返回 2 笔并标注 truncated=True / total_count=5
        res = execute_tool("list_my_orders", '{"limit": 2}', tool_ctx)
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["total_count"], 5)
        self.assertEqual(res["data"]["returned_count"], 2)
        self.assertTrue(res["data"]["truncated"])

        # 第 2 层兜底硬截断：超大 payload 压缩至 max_chars 附近且仍为合法 JSON
        huge_payload = {
            "ok": True,
            "risk_level": "L1",
            "guardrail_action": "ALLOW",
            "data": {"blob": "超长详情内容" * 1500, "tail_marker": "END_OK_999"},
        }
        capped = truncate_tool_result(huge_payload, max_chars=900)
        self.assertTrue(capped["truncated"])
        self.assertGreater(capped["original_chars"], 900)
        self.assertLessEqual(len(json.dumps(capped, ensure_ascii=False)), 1050)
        self.assertIn("END_OK_999", capped["data_preview"])
        self.assertEqual(capped["guardrail_action"], "ALLOW")

    def test_stage1_prunes_old_tool_json_beyond_k2_while_keeping_protocol_valid(self) -> None:
        """验证 Stage 1：最近 K=2 轮历史工具原 JSON 保留，更早轮次折叠为 1 行占位符且不破坏 tool_call_id。"""
        ctx = ConversationContext(build_system_prompt("张伟", "VIP黑金"))
        big_data = {"ok": True, "guardrail_action": "ALLOW", "data": {"order_id": "ORD-1003", "message": "A" * 600}}
        _append_completed_tool_turn(ctx, "第1轮问订单", "call_t1", "get_order_detail", big_data, "第1轮答复")
        _append_completed_tool_turn(ctx, "第2轮问价保", "call_t2", "check_price_protection", big_data, "第2轮答复")
        _append_completed_tool_turn(ctx, "第3轮问退货", "call_t3", "check_return_eligibility", big_data, "第3轮答复")
        ctx.add_user_message("第4轮当前提问")

        mgr = ContextManager(
            ContextConfig(high_watermark_tokens=20000, keep_raw_tool_turns=2)
        )
        prepared = mgr.prepare_messages(
            context=ctx, user_id="U001", session_id="s-stage1", db_path=self.db_path
        )

        tool_msgs = [m for m in prepared if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["call_t1", "call_t2", "call_t3"])
        # 第 1 轮已超过最近 2 轮，应被折叠；第 2、3 轮完整保留原始 JSON
        self.assertTrue(tool_msgs[0]["content"].startswith("[历史工具结果已折叠: get_order_detail"))
        self.assertIn("ORD-1003", tool_msgs[0]["content"])
        self.assertIn("A" * 100, tool_msgs[1]["content"])
        self.assertIn("A" * 100, tool_msgs[2]["content"])
        self.assertEqual(ctx.last_context_stats["stage1_folded_tools"], 1)

    def test_mid_turn_react_step_triggers_stage2_compaction_without_profile_bloat(self) -> None:
        """验证单轮多步 ReAct 循环中：Step 1 未超窗，工具返回后 Step 2 前立即触发 Stage 2 同步压缩！"""
        ctx = ConversationContext(build_system_prompt("张伟", "VIP黑金"))
        # 先塞入 2 轮较长的已完成历史
        _append_completed_tool_turn(
            ctx,
            "帮我查下 ORD-1003 拆单退货规则" + "，请详细说明" * 20,
            "call_hist_1",
            "get_order_detail",
            {"ok": True, "data": {"order_id": "ORD-1003"}},
            "ORD-1003 退 1 件扩展坞扣回满减后可退 ¥299.00。" + "注意事项说明。" * 25,
        )
        _append_completed_tool_turn(
            ctx,
            "那 ORD-1002 可以申请 7 天价保吗" + "，帮我确认一下" * 20,
            "call_hist_2",
            "check_price_protection",
            {"ok": True, "data": {"order_id": "ORD-1002", "price_diff": 100.0}},
            "ORD-1002 符合 7 天价保，可退差价 ¥100.00。" + "审核说明。" * 25,
        )

        # 构造 mock：Step 1 调 get_order_detail -> 触发 Step 2 前的 Stage 2 压缩 -> Step 2 给出最终回复
        tc_live = SimpleNamespace(
            id="call_live_step1",
            function=SimpleNamespace(name="get_order_detail", arguments='{"order_id":"ORD-1001"}'),
        )
        compacted_summary = (
            "【核心诉求与进度】\n- 买家已核实 ORD-1003 退货与 ORD-1002 价保规则。\n"
            "【涉及实体与精确数值】\n- ORD-1003 可退 ¥299.00；ORD-1002 价保差价 ¥100.00。\n"
            "【已执行动作】\n- 无\n"
            "【待办与未决事项】\n- 待买家确认是否提交退款。"
        )
        mock_comp = _SeqMockCompletions(
            [
                _mk_resp("", tool_calls=[tc_live]),  # 主模型 Step 1
                _mk_resp(compacted_summary),         # Step 2 前同步压缩调用
                _mk_resp("ORD-1001 当前待发货，可以直接为您修改收货地址。"),  # 主模型 Step 2
            ]
        )
        client = SimpleNamespace(chat=SimpleNamespace(completions=mock_comp))
        hooks = HookManager()
        compacted_events: list[dict[str, Any]] = []
        hooks.on("context.compacted", lambda ev: compacted_events.append(ev.payload))

        # 精确卡定阈值：让 Step 1 刚低于阈值，Step 1 工具返回进上下文后 Step 2 超过阈值
        probe_mgr = ContextManager(ContextConfig(high_watermark_tokens=99999))
        ctx_probe = copy.deepcopy(ctx)
        ctx_probe.add_user_message("顺便查一下 ORD-1001 现在发货了吗？")
        step1_est = probe_mgr.prepare_messages(
            ctx_probe, "U001", "s-mid", db_path=self.db_path
        )
        from agent.context import estimate_messages_tokens
        threshold = estimate_messages_tokens(step1_est) + 30

        mgr = ContextManager(
            ContextConfig(high_watermark_tokens=threshold, keep_recent_turns=1, keep_raw_tool_turns=1)
        )
        tool_ctx = ToolContext(user_id="U001", session_id="s-mid", db_path=self.db_path)

        reply = run_agent_turn(
            client=client,
            model="deepseek-chat",
            context=ctx,
            tool_ctx=tool_ctx,
            user_input="顺便查一下 ORD-1001 现在发货了吗？",
            hooks=hooks,
            context_manager=mgr,
        )

        self.assertIn("ORD-1001", reply)
        self.assertEqual(len(mock_comp.requests), 3)
        self.assertEqual(len(compacted_events), 1)
        self.assertEqual(ctx.compaction_count, 1)
        self.assertGreater(ctx.compacted_before_idx, 0)

        # 验证第 2 次请求（压缩器）：绝不包含 [长期用户画像]，只含【已有历史摘要】+【新增待归档对话】
        comp_req = mock_comp.requests[1]
        comp_user_prompt = comp_req["messages"][1]["content"]
        self.assertIn("【已有历史摘要】", comp_user_prompt)
        self.assertIn("【新增待归档对话】", comp_user_prompt)
        self.assertNotIn("长期用户画像", comp_user_prompt)

        # 验证第 3 次请求（主模型 Step 2）：
        # 1) 顶部 system 已包含压缩后的摘要；
        # 2) 当前轮 Step 1 刚查出来的 call_live_step1 工具结果完好无损保留给 Step 2！
        step2_req = mock_comp.requests[2]["messages"]
        self.assertIn("[较早对话摘要（已归档历史）]", step2_req[0]["content"])
        self.assertIn("ORD-1003 可退 ¥299.00", step2_req[0]["content"])
        live_tool_msgs = [m for m in step2_req if m.get("tool_call_id") == "call_live_step1"]
        self.assertEqual(len(live_tool_msgs), 1)
        self.assertIn("ORD-1001", live_tool_msgs[0]["content"])

    def test_secondary_rolling_compaction_merges_previous_summary_and_persists(self) -> None:
        """验证二次滚动压缩：第 2 次只传 v1 摘要 + 新增增量切片（绝不重复传已归档轮次），且可持久化恢复。"""
        ctx = ConversationContext(build_system_prompt("张伟", "VIP黑金"))
        for i in range(1, 5):
            ctx.add_user_message(f"历史第{i}轮问题：关于订单 ORD-100{i} 的细节咨询 " + "详情" * 35)
            ctx.add_assistant_message(
                SimpleNamespace(content=f"历史第{i}轮答复：已核实 ORD-100{i} 状态。" + "说明" * 35, tool_calls=[])
            )
        ctx.add_user_message("第5轮当前问题")

        summary_v1 = "【核心诉求与进度】\n- 摘要V1：已讨论 ORD-1001 与 ORD-1002。\n【涉及实体与精确数值】\n- ORD-1001 / ORD-1002\n【已执行动作】\n- 无\n【待办与未决事项】\n- 无"
        summary_v2 = "【核心诉求与进度】\n- 摘要V2：合并 V1 并新增 ORD-1003 与 ORD-1004。\n【涉及实体与精确数值】\n- ORD-1001~1004\n【已执行动作】\n- 无\n【待办与未决事项】\n- 无"

        mock_comp = _SeqMockCompletions([_mk_resp(summary_v1), _mk_resp(summary_v2)])
        client = SimpleNamespace(chat=SimpleNamespace(completions=mock_comp))
        mgr = ContextManager(
            ContextConfig(high_watermark_tokens=1100, keep_recent_turns=2, keep_raw_tool_turns=1)
        )

        # 第 1 次压缩
        mgr.prepare_messages(ctx, "U001", "s-roll", db_path=self.db_path, client=client, model="mock")
        self.assertEqual(ctx.compaction_count, 1)
        idx_after_first = ctx.compacted_before_idx
        self.assertGreater(idx_after_first, 0)
        self.assertIn("摘要V1", ctx.summary)

        # 继续新增第 5 轮回复 + 第 6/7/8 轮对话，触发第 2 次滚动压缩
        ctx.add_assistant_message(SimpleNamespace(content="第5轮答复" + "内容" * 40, tool_calls=[]))
        for i in (6, 7):
            ctx.add_user_message(f"新增第{i}轮问题：继续核实售后进度 " + "细节" * 40)
            ctx.add_assistant_message(
                SimpleNamespace(content=f"新增第{i}轮答复：进度正常。" + "说明" * 40, tool_calls=[])
            )
        ctx.add_user_message("第8轮最新追问")

        mgr.prepare_messages(ctx, "U001", "s-roll", db_path=self.db_path, client=client, model="mock")
        self.assertEqual(ctx.compaction_count, 2)
        self.assertGreater(ctx.compacted_before_idx, idx_after_first)
        self.assertIn("摘要V2", ctx.summary)

        # 关键校验：第 2 次压缩的输入必须包含“摘要V1”，且绝不再重复传入第 1 轮原始消息！
        second_comp_prompt = mock_comp.requests[1]["messages"][1]["content"]
        self.assertIn("摘要V1", second_comp_prompt)
        self.assertNotIn("历史第1轮问题", second_comp_prompt)

        # 持久化落盘与重启恢复校验
        memory.save_session("s-roll", "U001", ctx, db_path=self.db_path)
        restored = memory.load_session("s-roll", "U001", db_path=self.db_path)
        self.assertIsNotNone(restored)
        restored_ctx = restored[0]
        self.assertEqual(restored_ctx.compaction_count, 2)
        self.assertEqual(restored_ctx.compacted_before_idx, ctx.compacted_before_idx)
        self.assertEqual(restored_ctx.summary, ctx.summary)

    def test_compaction_error_rollback_and_stage3_single_turn_emergency_folding(self) -> None:
        """验证压缩异常绝不推进游标，以及单轮内狂调多步工具时 Stage 3 自动折叠本轮更早工具结果。"""
        ctx = ConversationContext(build_system_prompt("张伟", "VIP黑金"))
        # 仅单轮（第 1 轮），连续调用 2 步大工具，没有历史已完成轮次可压
        ctx.add_user_message("帮我对比全部订单详情")
        tc1 = SimpleNamespace(id="call_s1", function=SimpleNamespace(name="list_my_orders", arguments="{}"))
        ctx.add_assistant_message(SimpleNamespace(content="", tool_calls=[tc1]))
        ctx.add_tool_result("call_s1", {"ok": True, "data": {"message": "订单一详情" * 200}})
        tc2 = SimpleNamespace(id="call_s2", function=SimpleNamespace(name="get_order_detail", arguments='{"order_id":"ORD-1002"}'))
        ctx.add_assistant_message(SimpleNamespace(content="", tool_calls=[tc2]))
        ctx.add_tool_result("call_s2", {"ok": True, "data": {"message": "最新一步关键详情", "order_id": "ORD-1002"}})

        hooks = HookManager()
        emergency_events: list[dict[str, Any]] = []
        hooks.on("context.emergency_pruned", lambda ev: emergency_events.append(ev.payload))

        mgr = ContextManager(ContextConfig(high_watermark_tokens=900))
        prepared = mgr.prepare_messages(
            ctx, "U001", "s-emerg", db_path=self.db_path, hooks=hooks
        )

        self.assertEqual(len(emergency_events), 1)
        tool_msgs = [m for m in prepared if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 2)
        # 本轮更早一步（call_s1）被折叠，最新一步（call_s2）完整保留原始 JSON
        self.assertTrue(tool_msgs[0]["content"].startswith("[历史工具结果已折叠:"))
        self.assertIn("最新一步关键详情", tool_msgs[1]["content"])

        # 再验证 Stage 2 压缩抛异常时，游标绝不推进
        ctx2 = ConversationContext(build_system_prompt("张伟", "VIP黑金"))
        ctx2.add_user_message("旧轮次" + "内容" * 80)
        ctx2.add_assistant_message(SimpleNamespace(content="旧答复" + "内容" * 80, tool_calls=[]))
        ctx2.add_user_message("新轮次")
        err_client = SimpleNamespace(
            chat=SimpleNamespace(completions=_SeqMockCompletions([RuntimeError("upstream 503")]))
        )
        err_events: list[dict[str, Any]] = []
        hooks.on("context.compaction_error", lambda ev: err_events.append(ev.payload))
        with patch("agent.context.logging.warning"):
            mgr.prepare_messages(
                ctx2, "U001", "s-err", db_path=self.db_path, client=err_client, model="mock", hooks=hooks
            )
        self.assertEqual(ctx2.compacted_before_idx, 0)
        self.assertEqual(ctx2.summary, "")
        self.assertEqual(len(err_events), 1)

    def test_user_profile_hard_facts_zero_risk_leak_and_four_layer_json_defense(self) -> None:
        """验证硬事实 0 LLM 不泄露风控字段 + 软偏好 4 层 JSON 防御与仅读买家原话。"""
        # 1. 高风险账号 U003 的硬事实中严禁出现 is_high_risk / return_rate / 高风险 / 羊毛党
        prof_u3 = memory.get_user_profile("U003", db_path=self.db_path, auto_sync_hard_facts=True)
        dumped = json.dumps(prof_u3, ensure_ascii=False)
        for forbidden in ("is_high_risk", "return_rate", "高风险", "羊毛党", "0.72"):
            self.assertNotIn(forbidden, dumped)
        self.assertIn("深圳市南山区", prof_u3["hard_facts"]["default_address"])

        # 2. 解析器第 2 & 3 层防御测试：剥离 markdown 围栏 + 清洗隐私/风控词 + 截断至 5 条/每条 25 字
        messy_json = (
            "好的结果如下：\n```json\n"
            + json.dumps(
                {
                    "changed": True,
                    "soft_preferences": [
                        "经常出差重视多口便携快充",
                        "我的手机号是13800138000联系我",  # 含手机号应被丢弃
                        "高风险用户偏好顺丰",             # 含风控词应脱敏
                        "使用苹果MacBook和iPhone全家桶生态设备所以需要Type-C接口支持",  # 超 25 字应硬截断
                        "偏好简洁直接的答复风格",
                        "重视音频降噪效果",
                        "看重高性价比配件",
                        "第6条超出上限应被裁剪",
                    ],
                },
                ensure_ascii=False,
            )
            + "\n```"
        )
        changed, prefs = parse_and_validate_profile_json(messy_json, max_items=5, max_chars=25)
        self.assertTrue(changed)
        assert prefs is not None
        self.assertEqual(len(prefs), 5)
        self.assertTrue(all("13800138000" not in p for p in prefs))
        self.assertTrue(all("高风险" not in p for p in prefs))
        self.assertTrue(all(len(p) <= 25 for p in prefs))

        # 3. 2 小时 Cron 批处理端到端测试：无新历史 0 LLM 跳过 + 有新历史触发更新 + 再次运行 0 LLM 跳过 + 失败不推进游标
        hooks = HookManager()
        ev_names: list[str] = []
        hooks.on("*", lambda ev: ev_names.append(ev.name))

        comp1 = _SeqMockCompletions(
            [
                _mk_resp('{"changed": true, "soft_preferences": ["经常出差重视便携快充", "偏好顺丰发货"]}'),
                _mk_resp("这不是JSON！！随便胡说八道"),  # 第 2 次返回垃圾文本 -> 绝不能覆盖旧库，也绝不推进游标！
                _mk_resp('{"changed": false}'),          # 第 3 次重试无变化 -> 保持原偏好并推进游标
            ]
        )
        worker = UserProfileWorker(
            client=SimpleNamespace(chat=SimpleNamespace(completions=comp1)),
            model="deepseek-chat",
            db_path=self.db_path,
            hooks=hooks,
        )

        # 3a. 无任何新聊天历史时运行 Cron -> 0 LLM 调用！
        empty_report = worker.run_cron_batch()
        self.assertEqual(empty_report["checked_users"], 0)
        self.assertEqual(len(comp1.requests), 0)

        # 3b. U001 产生新增对话（含助手推销话术，验证仅买家原话送入模型），U002 无对话
        memory.append_chat_message("U001", "user", "我经常出差坐飞机，想买个轻便快充头", db_path=self.db_path)
        memory.append_chat_message("U001", "assistant", "客服推销话术：强烈推荐电竞RGB机械键盘", db_path=self.db_path)
        memory.append_chat_message("U001", "user", "发货尽量给我发顺丰哈", db_path=self.db_path)

        r1 = worker.run_cron_batch()
        self.assertEqual(r1["updated_users"], ["U001"])
        self.assertEqual(len(comp1.requests), 1)
        self.assertEqual(comp1.requests[0]["response_format"], {"type": "json_object"})
        # 仅喂买家原话，绝不混入客服推销话术
        self.assertNotIn("电竞RGB机械键盘", comp1.requests[0]["messages"][1]["content"])
        saved = memory.get_user_profile("U001", db_path=self.db_path, auto_sync_hard_facts=False)
        self.assertEqual(saved["soft_preferences"], ["经常出差重视便携快充", "偏好顺丰发货"])
        cursor_after_r1 = saved["last_profiled_msg_id"]
        self.assertGreater(cursor_after_r1, 0)

        # 3c. 无新增历史时再次跑 Cron -> 立即跳过，0 LLM 调用！
        r2 = worker.run_cron_batch()
        self.assertEqual(r2["skipped_users"], ["U001"])
        self.assertEqual(len(comp1.requests), 1)

        # 3d. U001 又发新消息，但模型吐垃圾非 JSON -> 第 4 层 Fail-Safe：绝不覆盖旧偏好，也绝不推进游标！
        memory.append_chat_message("U001", "user", "帮我查一下昨天那个订单物流到哪了", db_path=self.db_path)
        with patch("agent.context.logging.warning"):
            r3 = worker.run_cron_batch()
        self.assertEqual(len(r3["errors"]), 1)
        after_bad = memory.get_user_profile("U001", db_path=self.db_path, auto_sync_hard_facts=False)
        self.assertEqual(after_bad["soft_preferences"], ["经常出差重视便携快充", "偏好顺丰发货"])
        self.assertEqual(after_bad["last_profiled_msg_id"], cursor_after_r1)
        self.assertIn("profile.error", ev_names)

        # 3e. 下个周期重试成功返回 {"changed": false} -> 保持原偏好并推进游标，后续再次运行 0 LLM 跳过
        r4 = worker.run_cron_batch()
        self.assertEqual(r4["unchanged_users"], ["U001"])
        after_retry = memory.get_user_profile("U001", db_path=self.db_path, auto_sync_hard_facts=False)
        self.assertGreater(after_retry["last_profiled_msg_id"], cursor_after_r1)
        self.assertIn("profile.unchanged", ev_names)
        r5 = worker.run_cron_batch()
        self.assertEqual(r5["skipped_users"], ["U001"])
        self.assertEqual(len(comp1.requests), 3)

        # 3f. 验证 2 小时 Cron 调度器默认配置与启停生命周期
        scheduler = ProfileCronScheduler(worker)
        self.assertEqual(scheduler.interval_seconds, DEFAULT_PROFILE_CRON_INTERVAL_SECONDS)
        self.assertEqual(scheduler.interval_seconds, 7200)
        scheduler.start()
        self.assertTrue(scheduler.status()["running"])
        self.assertEqual(scheduler.status()["cron_expression"], "0 */2 * * *")
        scheduler.stop()
        self.assertFalse(scheduler.status()["running"])

        # 3g. 不支持 response_format 的兼容模型自动降级重试
        comp_fallback = _SeqMockCompletions(
            [_mk_resp('{"changed": true, "soft_preferences": ["苹果全家桶用户"]}')],
            reject_response_format=True,
        )
        worker_fb = UserProfileWorker(
            client=SimpleNamespace(chat=SimpleNamespace(completions=comp_fallback)),
            model="legacy-model",
            db_path=self.db_path,
        )
        fb_res = worker_fb.run_extraction_now("U002", "s-fb", ["我手机电脑都是苹果的"])
        self.assertTrue(fb_res["ok"])
        self.assertTrue(fb_res["changed"])
        self.assertEqual(
            memory.get_user_profile("U002", db_path=self.db_path, auto_sync_hard_facts=False)["soft_preferences"],
            ["苹果全家桶用户"],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
