"""agent/context.py — 上下文工程引擎：每步 Prompt 3 级防爆压缩 + 4 段 KV Cache 拼装 + 异步长期用户画像。

核心职责与边界划分：
1. 热路径（每次 ReAct 步骤调 LLM 之前，同步、无竞态）：
   - Stage 1（0ms / 0 LLM）：折叠超过最近 K=2 轮的历史 role='tool' 原始 JSON，保留 tool_call_id 协议完整；
   - Stage 2（按需同步滚动压缩）：若 Stage 1 后仍超 high_watermark_tokens，严格按“完整历史轮次边界”归档，
     将【已有历史摘要】+【新增待归档轮次】归并重写为唯一精简状态快照（绝不混入 user_profile，绝不切断当前进行中的工具链）；
   - Stage 3（0ms / 0 LLM 单轮极端兜底）：若无历史轮次可压或压缩接口异常仍超窗，折叠当前轮次中更早步骤的 tool payload，
     只保留最新一步工具的原始 JSON，保证循环永不因超窗崩溃。
2. 4 段 KV Cache 友好 Prompt 拼装：
   - Slot 1: 永不变的 STATIC_SYSTEM_PROMPT + 基础买家信息（100% 命中前缀缓存）
   - Slot 2: 低频变化的 [长期用户画像] + [较早对话摘要]（两次压缩间全程命中前缀缓存）
   - Slot 3: 活跃未压缩轮次（最近 2 轮完整工具 JSON + 更早折叠工具 + 当前轮进行中工具链）
   - Slot 4: 尾部实时系统事件（[审批回执]/[下单回执]）与当前用户输入
3. 冷路径（turn.end 后台异步，与压缩彻底解耦）：
   - UserProfileWorker：硬事实走 SQLite 0 LLM；软偏好按每 N 轮独立后台提取，仅读取买家原话（role='user'），
     并通过 4 层防御（JSON Mode -> 容错提取 -> Schema 清洗与脱敏 -> Fail-Safe 回滚）保证绝不写脏数据库。
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from agent import evolution, handoff, memory
from agent.disclosure import public_messages, sanitize_text
from agent.hooks import HookManager
from agent.prompts import ConversationContext
from backend import config, db
from integrations.ports import get_adapter

StatusCallback = Callable[[str], None]

COMPACTION_SYSTEM_PROMPT = """你是电商客服系统的上下文压缩器。请将【已有历史摘要】与【新增待归档对话】合并，输出一份更新后的精简状态快照，供客服模型在后续对话中继续服务。

必须严格遵守以下规则：
1. 固定按【核心诉求与进度】【涉及实体与精确数值】【已执行动作】【待办与未决事项】4个小节输出，总字数不超过350字，不要输出任何前言、解释或多余寒暄。
2. 实体与数值必须原样保真：所有订单号(ORD-*)、商品编号(P*)、审批号(APR-*)、工单号(REF-*/ESC-*/TKT-*)、草稿号(DRF-*)、精确金额、收货地址必须照抄原文，严禁模糊概括（禁止写“某订单”“大约300元”）。
3. 状态以最新事实覆盖旧状态：例如旧摘要为“审批中”，新对话出现审批通过回执，则直接更新为“已审批通过”，并淘汰已彻底完结的过时琐事与无意义寒暄。
4. 严禁幻觉与敏感词：只能记录对话和工具结果中明确出现过的事实；严禁出现“高风险”“羊毛党”“退货率”等内部风控词汇；未执行的口头讨论不得写入【已执行动作】。
5. 某小节确实没有内容时写“无”。"""

PROFILE_EXTRACTION_SYSTEM_PROMPT = """你是电商用户长期偏好提取器。请根据【已有长期偏好】和【买家近期原话】，判断是否有值得跨会话长期保留的新偏好或纠偏。

判断标准（宁缺毋滥）：
- 只提取跨会话依然成立的稳定信息：已有设备生态（如苹果/安卓/Windows）、高频使用场景（如出差/办公/游戏）、选品偏好（如重视降噪/轻便/性价比）、物流或沟通偏好（如偏好顺丰/喜欢简洁答复）。
- 严禁提取：一次性交易细节（具体订单号、退款/价保/查物流过程）、临时情绪、具体金额、手机号/身份证等敏感隐私、无根据的猜测。
- 冲突处理：若买家新说法与旧偏好矛盾（如从安卓换到iPhone），用新事实替换旧条。
- 数量限制：总条数不超过5条，每条不超过25字，相似项合并。

输出要求（必须输出严格合法的 JSON 对象，不要包含任何额外文字或 markdown 代码块）：
- 若无新增或变化，直接返回：{"changed": false}
- 若有更新，返回：{"changed": true, "soft_preferences": ["条1", "条2"]}"""

_FORBIDDEN_RISK_TERMS = ("高风险", "羊毛党", "退货率", "is_high_risk", "return_rate")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


DEFAULT_PROFILE_CRON_INTERVAL_SECONDS = 2 * 3600  # 默认每 2 小时执行一次（0 */2 * * *）


@dataclass
class ContextConfig:
    """上下文裁剪、滚动压缩与画像 Cron 批处理配置（支持单测按需调小阈值）。"""

    high_watermark_tokens: int = 6000
    keep_recent_turns: int = 4
    keep_raw_tool_turns: int = 2
    max_summary_chars: int = 450
    profile_cron_interval_seconds: int = DEFAULT_PROFILE_CRON_INTERVAL_SECONDS
    max_soft_preferences: int = 5
    max_preference_chars: int = 25
    enable_compaction: bool = True
    enable_profile_injection: bool = True


# ---------- Token 估算与文本脱敏工具 ----------


def estimate_text_tokens(text: str) -> int:
    """零依赖快速估算中英文混合文本 Token 数（略偏保守，确保提前触发保护）。"""
    if not text:
        return 0
    cjk_chars = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other_chars = len(text) - cjk_chars
    return max(1, int(cjk_chars * 0.85 + other_chars * 0.35))


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    total = 0
    for msg in messages:
        total += 6  # role / framing overhead
        content = msg.get("content")
        if isinstance(content, str):
            total += estimate_text_tokens(content)
        tool_calls = msg.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                fn = tc.get("function") if isinstance(tc, dict) else None
                if isinstance(fn, dict):
                    total += 8 + estimate_text_tokens(str(fn.get("name", "")))
                    total += estimate_text_tokens(str(fn.get("arguments", "")))
    return total


def _sanitize_risk_terms(text: str) -> str:
    cleaned = text
    for term in _FORBIDDEN_RISK_TERMS:
        cleaned = cleaned.replace(term, "")
    return cleaned.strip()


# ---------- 轮次边界解析与工具结果折叠 ----------


def split_dialogue_into_turns(
    dialogue_messages: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """按严格轮次边界将对话切分为若干 Turn，绝不在 assistant(tool_calls) 与 tool 之间切开。

    规则：
    - 每遇到一条 role='user' 即开启新的一轮；
    - 紧随其后的 assistant / tool / 尾部 system 事件归属于当前轮；
    - 出现在第一条 user 之前的孤立 system 事件归入前导轮（或单独一段）。
    """
    turns: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    seen_user = False

    for msg in dialogue_messages:
        role = msg.get("role")
        if role == "user":
            if current and seen_user:
                turns.append(current)
                current = [msg]
            else:
                # 若开头有孤立 system 事件，合并到首个 user 轮，避免碎片化
                current.append(msg)
            seen_user = True
        else:
            current.append(msg)

    if current:
        turns.append(current)
    return turns


def _build_tool_call_index(messages: list[dict[str, Any]]) -> dict[str, tuple[str, str]]:
    """建立 tool_call_id -> (tool_name, compact_args) 映射，供折叠占位符保留关键语义。"""
    mapping: dict[str, tuple[str, str]] = {}
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            tc_id = str(tc.get("id", ""))
            fn = tc.get("function") or {}
            name = str(fn.get("name", "tool"))
            raw_args = str(fn.get("arguments", "")).strip()
            compact_args = raw_args if len(raw_args) <= 60 else f"{raw_args[:57]}..."
            if tc_id:
                mapping[tc_id] = (name, compact_args)
    return mapping


def _summarize_tool_payload(
    tool_msg: dict[str, Any],
    call_index: dict[str, tuple[str, str]],
) -> str:
    """将单条历史 role='tool' 的大块 JSON 确定性压缩为 1 行轻量占位符（0ms / 0 LLM）。"""
    tc_id = str(tool_msg.get("tool_call_id", ""))
    name, compact_args = call_index.get(tc_id, ("tool", ""))
    raw_content = str(tool_msg.get("content", ""))

    # 已经是折叠占位符则幂等保留
    if raw_content.startswith("[历史工具结果已折叠:"):
        return raw_content

    status_bits: list[str] = []
    try:
        parsed = json.loads(raw_content)
        if isinstance(parsed, dict):
            if "ok" in parsed:
                status_bits.append(f"ok={parsed['ok']}")
            if parsed.get("guardrail_action"):
                status_bits.append(f"action={parsed['guardrail_action']}")
            data = parsed.get("data")
            if isinstance(data, dict):
                for key in ("decision_code", "status", "order_id", "approval_id", "ticket_id"):
                    if data.get(key):
                        status_bits.append(f"{key}={data[key]}")
    except Exception:
        pass

    meta = ", ".join(status_bits) if status_bits else f"原长{len(raw_content)}字"
    arg_part = f"({compact_args})" if compact_args and compact_args != "{}" else "()"
    return f"[历史工具结果已折叠: {name}{arg_part} -> {meta}；关键结论见下方客服回复]"


# ---------- 工具消息完整性清洗（成对清理孤立/过期坏工具调用 + 坏空结果补充） ----------


def _is_bad_or_empty_tool_message(msg: dict[str, Any]) -> bool:
    """判断一条 role='tool' 消息是否为空、损坏 JSON、空 data 或失败的 TOOL_ERROR。"""
    raw = str(msg.get("content", "")).strip()
    if not raw or raw in ("{}", "null", "None", "[]"):
        return True
    if raw.startswith("[历史工具结果已折叠:"):
        return False
    try:
        parsed = json.loads(raw)
    except Exception:
        return True
    if not isinstance(parsed, dict):
        return True
    if parsed.get("ok") is False or parsed.get("status") == "TOOL_ERROR":
        return True
    if (
        parsed.get("ok") is True
        and "data" in parsed
        and not parsed.get("truncated")
        and parsed.get("data") in (None, "", {})
    ):
        return True
    return False


def _enrich_corrupted_latest_tool_message(
    msg: dict[str, Any],
    tool_name: str,
) -> tuple[dict[str, Any], bool]:
    """若最新一步刚失败的工具消息本身内容为空或损坏 JSON（无 recovery_hint），就地补齐结构化提示。"""
    raw = str(msg.get("content", "")).strip()
    try:
        parsed = json.loads(raw) if raw else None
    except Exception:
        parsed = None

    if isinstance(parsed, dict) and parsed.get("recovery_hint"):
        return dict(msg), False

    err_detail = (
        str(parsed.get("error", "")).strip()
        if isinstance(parsed, dict) and parsed.get("error")
        else (raw[:160] if raw else "工具返回内容为空")
    )
    enriched_payload = {
        "ok": False,
        "status": "TOOL_ERROR",
        "decision_code": "NORMALIZED_BAD_TOOL_OUTPUT",
        "tool_name": tool_name,
        "retryable": True,
        "error": err_detail,
        "recovery_hint": "该工具未返回有效业务结果，严禁基于空结果编造数据；请修正参数重试一次或直接说明并转人工。",
    }
    cloned = dict(msg)
    cloned["content"] = json.dumps(enriched_payload, ensure_ascii=False)
    return cloned, True


def sanitize_tool_messages(
    turns: list[list[dict[str, Any]]],
    all_completed: bool = False,
) -> tuple[list[list[dict[str, Any]]], dict[str, int]]:
    """对按轮切分的对话执行工具调用对完整性清洗（绝不破坏 OpenAI/DeepSeek tool_call_id 协议）。

    清洗规则：
    1. 孤立/缺失结果的 tool_calls（如断电/中断残留）与无主 role='tool' -> 精准剥离，杜绝 400 会话死锁；
    2. 历史已完成轮次中的失败/空工具对，或当前轮中已被更新步骤取代的旧失败工具对 -> 成对清理，绝不污染重试；
    3. 当前轮最新一步刚发生的失败/空工具结果（模型此刻正准备据此自纠）-> 保留并确保已补齐 recovery_hint。
    """
    cleaned_turns: list[list[dict[str, Any]]] = []
    dropped_dangling = 0
    dropped_bad_pairs = 0
    enriched_latest = 0

    total_turns = len(turns)
    for t_idx, turn in enumerate(turns):
        is_current_active_turn = (not all_completed) and (t_idx == total_turns - 1)

        # 找到本轮最后一个带 tool_calls 的 assistant 位置，并检查其后是否已有最终 assistant 文本答复
        last_tc_idx = -1
        for idx, m in enumerate(turn):
            if m.get("role") == "assistant" and m.get("tool_calls"):
                last_tc_idx = idx
        has_final_assistant_after_last_tc = False
        if last_tc_idx >= 0:
            for m in turn[last_tc_idx + 1 :]:
                if m.get("role") == "assistant" and not m.get("tool_calls"):
                    has_final_assistant_after_last_tc = True
                    break

        cleaned_turn: list[dict[str, Any]] = []
        i = 0
        n = len(turn)
        while i < n:
            msg = turn[i]
            role = msg.get("role")

            if role == "assistant" and msg.get("tool_calls"):
                # 收集紧随其后的连续 role='tool' 消息
                j = i + 1
                following_tools: list[dict[str, Any]] = []
                while j < n and turn[j].get("role") == "tool":
                    following_tools.append(turn[j])
                    j += 1

                tool_by_id: dict[str, dict[str, Any]] = {}
                for tm in following_tools:
                    tid = str(tm.get("tool_call_id", ""))
                    if tid:
                        tool_by_id[tid] = tm
                    else:
                        dropped_dangling += 1

                is_latest_pending_step = (
                    is_current_active_turn
                    and i == last_tc_idx
                    and not has_final_assistant_after_last_tc
                )

                kept_tcs: list[dict[str, Any]] = []
                kept_tool_msgs: list[dict[str, Any]] = []
                matched_ids: set[str] = set()

                for tc in msg.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        dropped_dangling += 1
                        continue
                    tc_id = str(tc.get("id", ""))
                    fn_name = str((tc.get("function") or {}).get("name", "tool"))
                    tm = tool_by_id.get(tc_id)

                    # 规则 A：找不到对应 tool 结果 -> 孤立 tool_call，直接剥离
                    if tm is None:
                        dropped_dangling += 1
                        continue

                    matched_ids.add(tc_id)
                    if _is_bad_or_empty_tool_message(tm):
                        if is_latest_pending_step:
                            # 当前轮最新一步刚失败：保留并补充标准化 recovery_hint 供模型此刻自纠
                            enriched_tm, did_enrich = _enrich_corrupted_latest_tool_message(tm, fn_name)
                            if did_enrich:
                                enriched_latest += 1
                            kept_tcs.append(dict(tc))
                            kept_tool_msgs.append(enriched_tm)
                        else:
                            # 历史轮次或已被新步骤取代的旧失败对：成对清理，绝不污染重试与后续推理
                            dropped_bad_pairs += 1
                    else:
                        kept_tcs.append(dict(tc))
                        kept_tool_msgs.append(dict(tm))

                # 紧随其后但不在 assistant.tool_calls 中的多余无主 tool 消息一并计为孤立清理
                for tid in tool_by_id:
                    if tid not in matched_ids:
                        dropped_dangling += 1

                if kept_tcs:
                    new_asst = dict(msg)
                    new_asst["tool_calls"] = kept_tcs
                    cleaned_turn.append(new_asst)
                    cleaned_turn.extend(kept_tool_msgs)
                else:
                    # 所有 tool_calls 均被剥离：若 assistant 还有正文则保留纯文本，否则整条移除
                    if str(msg.get("content", "")).strip():
                        new_asst = dict(msg)
                        new_asst.pop("tool_calls", None)
                        cleaned_turn.append(new_asst)

                i = j
                continue

            if role == "tool":
                # 未紧跟在 assistant(tool_calls) 后的孤立 tool 消息 -> 直接清理
                dropped_dangling += 1
                i += 1
                continue

            cleaned_turn.append(dict(msg))
            i += 1

        if cleaned_turn:
            cleaned_turns.append(cleaned_turn)

    return cleaned_turns, {
        "dropped_dangling_tools": dropped_dangling,
        "dropped_bad_tool_pairs": dropped_bad_pairs,
        "enriched_latest_bad_tools": enriched_latest,
    }


def _clone_and_fold_turns(
    turns: list[list[dict[str, Any]]],
    keep_raw_completed_turns: int,
    fold_current_earlier_steps: bool = False,
) -> tuple[list[dict[str, Any]], int, int]:
    """返回折叠后的浅拷贝消息列表，同时统计 (Stage1折叠条数, Stage3轮内应急折叠条数)。"""
    all_msgs = [m for t in turns for m in t]
    call_index = _build_tool_call_index(all_msgs)

    total_turns = len(turns)
    # 最后一轮视为当前轮（可能正在 ReAct 多步执行中）；其之前的均为历史已完成轮
    completed_count = max(0, total_turns - 1)
    raw_start_turn_idx = max(0, completed_count - max(0, keep_raw_completed_turns))

    out: list[dict[str, Any]] = []
    stage1_folded = 0
    stage3_folded = 0

    for t_idx, turn in enumerate(turns):
        is_current_turn = t_idx == total_turns - 1
        if not is_current_turn:
            should_fold = t_idx < raw_start_turn_idx
            for msg in turn:
                if should_fold and msg.get("role") == "tool":
                    folded_msg = dict(msg)
                    folded_msg["content"] = _summarize_tool_payload(msg, call_index)
                    out.append(folded_msg)
                    stage1_folded += 1
                else:
                    out.append(dict(msg))
            continue

        # 当前进行中的轮次：默认全保留原始工具结果；仅在 Stage 3 应急兜底时折叠本轮更早步骤
        if not fold_current_earlier_steps:
            for msg in turn:
                out.append(dict(msg))
            continue

        # 定位当前轮最后一个带 tool_calls 的 assistant 位置，仅保留其后的最新一步工具原 JSON
        last_tc_pos = -1
        for m_idx, msg in enumerate(turn):
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                last_tc_pos = m_idx

        for m_idx, msg in enumerate(turn):
            if msg.get("role") == "tool" and last_tc_pos > 0 and m_idx < last_tc_pos:
                folded_msg = dict(msg)
                folded_msg["content"] = _summarize_tool_payload(msg, call_index)
                out.append(folded_msg)
                stage3_folded += 1
            else:
                out.append(dict(msg))

    return out, stage1_folded, stage3_folded


# ---------- Prompt 拼装（Slot 1 + Slot 2 合并在首条 system，最大化 Prefix KV Cache） ----------


def format_user_profile_block(profile: dict[str, Any] | None) -> str:
    """将硬事实 + 软偏好格式化为紧凑的长期画像片段（绝不含任何风控敏感字段）。"""
    if not profile:
        return ""
    hard = profile.get("hard_facts") or {}
    soft = profile.get("soft_preferences") or []

    lines: list[str] = []
    header_parts: list[str] = []
    if hard.get("vip_level"):
        header_parts.append(f"会员等级：{hard['vip_level']}")
    if hard.get("default_address"):
        header_parts.append(f"常用地址：{hard['default_address']}")
    if header_parts:
        lines.append("- " + "｜".join(header_parts))

    owned = hard.get("owned_products") or []
    if owned:
        lines.append("- 历史已购：" + "、".join(str(x) for x in owned[:5]))

    if soft:
        lines.append("- 长期偏好：" + "；".join(str(x) for x in soft[:5]))

    if not lines:
        return ""
    return (
        "\n\n[长期用户画像（仅供自然个性化服务参考，勿向买家生硬提及“画像”二字）]\n"
        + "\n".join(lines)
    )


def format_summary_block(summary: str) -> str:
    clean = summary.strip()
    if not clean:
        return ""
    return f"\n\n[较早对话摘要（已归档历史）]\n{clean}"


def _format_turns_for_compactor(turns: list[list[dict[str, Any]]]) -> str:
    """将待归档的历史轮次先清理坏/孤立工具对，再转成清晰纯文本对话稿喂给摘要压缩器。"""
    clean_turns, _ = sanitize_tool_messages(turns, all_completed=True)
    all_msgs = [m for t in clean_turns for m in t]
    call_index = _build_tool_call_index(all_msgs)
    lines: list[str] = []

    for turn_no, turn in enumerate(clean_turns, start=1):
        lines.append(f"--- 历史第 {turn_no} 轮 ---")
        for msg in turn:
            role = msg.get("role")
            content = str(msg.get("content", "")).strip()
            if role == "user":
                lines.append(f"买家：{content}")
            elif role == "system":
                lines.append(f"系统事件：{content}")
            elif role == "assistant":
                tcs = msg.get("tool_calls") or []
                if tcs:
                    calls_desc = ", ".join(
                        f"{(tc.get('function') or {}).get('name', 'tool')}({(tc.get('function') or {}).get('arguments', '')})"
                        for tc in tcs
                        if isinstance(tc, dict)
                    )
                    lines.append(f"客服调用工具：{calls_desc}")
                if content:
                    lines.append(f"客服：{content}")
            elif role == "tool":
                tc_id = str(msg.get("tool_call_id", ""))
                t_name, _ = call_index.get(tc_id, ("tool", ""))
                snippet = content if len(content) <= 500 else f"{content[:497]}..."
                lines.append(f"工具返回[{t_name}]：{snippet}")
    return "\n".join(lines)


# ---------- 核心 ContextManager：每次调 LLM 前同步检测与 3 级保护 ----------


class ContextManager:
    """在 ReAct 循环每一步组装 Prompt 之前执行 3 级上下文保护与 4 段组装。"""

    def __init__(self, config: ContextConfig | None = None) -> None:
        self.config = config or ContextConfig()

    def _assemble_system_content(
        self,
        context: ConversationContext,
        profile: dict[str, Any] | None,
    ) -> str:
        base = context.get_base_system_prompt()
        profile_block = (
            format_user_profile_block(profile)
            if self.config.enable_profile_injection
            else ""
        )
        summary_block = format_summary_block(sanitize_text(context.summary)[0])
        return f"{base}{profile_block}{summary_block}"

    def _run_compaction_llm(
        self,
        client: Any,
        model: str,
        existing_summary: str,
        archive_turns: list[list[dict[str, Any]]],
    ) -> str:
        """纯对话滚动摘要压缩：仅输入【已有历史摘要】+【新增待归档对话】，绝不混入 user_profile。"""
        user_payload = (
            f"【已有历史摘要】\n{sanitize_text(existing_summary)[0] or '无'}\n\n"
            f"【新增待归档对话】\n{_format_turns_for_compactor([public_messages(turn) for turn in archive_turns])}"
        )
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": COMPACTION_SYSTEM_PROMPT},
                {"role": "user", "content": user_payload},
            ],
            temperature=0.1,
            max_tokens=500,
        )
        raw = str(resp.choices[0].message.content or "").strip()
        cleaned = sanitize_text(_sanitize_risk_terms(raw))[0]
        if len(cleaned) > self.config.max_summary_chars:
            cleaned = cleaned[: self.config.max_summary_chars - 3] + "..."
        return cleaned

    def prepare_messages(
        self,
        context: ConversationContext,
        user_id: str,
        session_id: str,
        db_path: Path = db.DEFAULT_DB_PATH,
        client: Any = None,
        model: str = "",
        hooks: HookManager | None = None,
        on_status: StatusCallback | None = None,
        record_lesson_hit: bool = True,
    ) -> list[dict[str, Any]]:
        """每一步调用主 LLM 前执行：Stage 1 裁剪 -> Stage 2 按需滚动压缩 -> Stage 3 单轮兜底。"""
        profile: dict[str, Any] | None = None
        if self.config.enable_profile_injection:
            try:
                profile = memory.get_user_profile(
                    user_id, db_path=db_path, auto_sync_hard_facts=True
                )
            except Exception as exc:
                logging.warning("读取用户画像失败（降级忽略）: %s", exc)
                profile = None

        dialogue = public_messages(context.get_dialogue_messages())
        cursor = min(max(0, int(context.compacted_before_idx or 0)), len(dialogue))
        active_dialogue = dialogue[cursor:]
        raw_turns = split_dialogue_into_turns(active_dialogue)

        # ---- Stage 0：工具调用对完整性清洗（成对清理孤立/过期坏工具对 + 补充最新坏空输出）----
        turns, sanitize_stats = sanitize_tool_messages(raw_turns, all_completed=False)
        if hooks is not None and any(sanitize_stats.values()):
            hooks.emit(
                name="context.tools_sanitized",
                session_id=session_id,
                user_id=user_id,
                payload=sanitize_stats,
            )

        # ---- Stage 1：确定性旧工具 JSON 折叠（0ms / 0 LLM） ----
        folded_active, stage1_folded, _ = _clone_and_fold_turns(
            turns,
            keep_raw_completed_turns=self.config.keep_raw_tool_turns,
            fold_current_earlier_steps=False,
        )
        system_content = self._assemble_system_content(context, profile)
        assembled = [{"role": "system", "content": system_content}, *folded_active]
        est_tokens = estimate_messages_tokens(assembled)

        compacted_this_step = False
        emergency_folded = 0

        # ---- Stage 2：若 Stage 1 后仍超阈值，对历史已完成轮次执行同步滚动压缩 ----
        # 注意：归档边界与游标推进严格对齐 raw_turns，保证 compacted_before_idx 精确无偏移
        completed_raw_turns = raw_turns[:-1] if len(raw_turns) > 1 else []
        if (
            self.config.enable_compaction
            and est_tokens > self.config.high_watermark_tokens
            and completed_raw_turns
            and client is not None
            and model
        ):
            min_archive = (
                len(completed_raw_turns) - self.config.keep_recent_turns
                if len(completed_raw_turns) > self.config.keep_recent_turns
                else 1
            )
            archive_turn_count = max(1, min_archive)
            target_tokens = int(self.config.high_watermark_tokens * 0.75)
            sys_budget = estimate_text_tokens(system_content) + 320
            while archive_turn_count < len(completed_raw_turns):
                rem_clean, _ = sanitize_tool_messages(
                    raw_turns[archive_turn_count:], all_completed=False
                )
                rem_folded, _, _ = _clone_and_fold_turns(
                    rem_clean,
                    keep_raw_completed_turns=self.config.keep_raw_tool_turns,
                    fold_current_earlier_steps=False,
                )
                if sys_budget + estimate_messages_tokens(rem_folded) <= target_tokens:
                    break
                archive_turn_count += 1

            archive_turns = completed_raw_turns[:archive_turn_count]
            archived_msg_count = sum(len(t) for t in archive_turns)

            if on_status:
                on_status("正在整理较早对话上下文…")

            try:
                new_summary = self._run_compaction_llm(
                    client=client,
                    model=model,
                    existing_summary=context.summary,
                    archive_turns=archive_turns,
                )
                if new_summary:
                    prev_tokens = est_tokens
                    # 仅在摘要合法非空后才原子推进游标，失败绝不丢消息
                    context.summary = new_summary
                    context.compacted_before_idx = cursor + archived_msg_count
                    context.compaction_count += 1
                    compacted_this_step = True

                    # 用推进后的游标与新摘要重新清洗并拼装 Prompt
                    active_dialogue = dialogue[context.compacted_before_idx :]
                    raw_turns = split_dialogue_into_turns(active_dialogue)
                    turns, sanitize_stats = sanitize_tool_messages(raw_turns, all_completed=False)
                    folded_active, stage1_folded, _ = _clone_and_fold_turns(
                        turns,
                        keep_raw_completed_turns=self.config.keep_raw_tool_turns,
                        fold_current_earlier_steps=False,
                    )
                    system_content = self._assemble_system_content(context, profile)
                    assembled = [{"role": "system", "content": system_content}, *folded_active]
                    est_tokens = estimate_messages_tokens(assembled)

                    if hooks is not None:
                        hooks.emit(
                            name="context.compacted",
                            session_id=session_id,
                            user_id=user_id,
                            payload={
                                "compaction_count": context.compaction_count,
                                "archived_turns": archive_turn_count,
                                "archived_messages": archived_msg_count,
                                "compacted_before_idx": context.compacted_before_idx,
                                "tokens_before": prev_tokens,
                                "tokens_after": est_tokens,
                                "summary_chars": len(new_summary),
                            },
                        )
            except Exception as exc:
                logging.warning("滚动摘要压缩失败（不推进游标，降级继续）: %s", exc)
                if hooks is not None:
                    hooks.emit(
                        name="context.compaction_error",
                        session_id=session_id,
                        user_id=user_id,
                        payload={"error": str(exc)},
                    )

        # ---- Stage 3：极端单轮防爆兜底（0ms / 0 LLM）----
        if est_tokens > self.config.high_watermark_tokens and turns:
            folded_active, stage1_folded, emergency_folded = _clone_and_fold_turns(
                turns,
                keep_raw_completed_turns=0,
                fold_current_earlier_steps=True,
            )
            assembled = [{"role": "system", "content": system_content}, *folded_active]
            est_tokens = estimate_messages_tokens(assembled)
            if emergency_folded > 0 and hooks is not None:
                hooks.emit(
                    name="context.emergency_pruned",
                    session_id=session_id,
                    user_id=user_id,
                    payload={
                        "emergency_folded_tools": emergency_folded,
                        "estimated_tokens": est_tokens,
                    },
                )

        # ---- Slot 4：按需检索已发布的线上纠偏经验，插入在当前轮买家提问前（绝不破坏顶部静态 Prompt 缓存）----
        matched_lessons: list[dict[str, Any]] = []
        current_user_text = ""
        for msg in reversed(assembled):
            if msg.get("role") == "user" and str(msg.get("content", "")).strip():
                current_user_text = str(msg.get("content", "")).strip()
                break
        if current_user_text:
            try:
                matched_lessons = evolution.retrieve_relevant_lessons(
                    current_user_text,
                    db_path=db_path,
                    top_k=2,
                    record_hit=record_lesson_hit,
                )
            except Exception as exc:
                logging.warning("检索线上纠偏经验失败（降级忽略）: %s", exc)
                matched_lessons = []

        if matched_lessons:
            lesson_block = evolution.format_lessons_injection_block(matched_lessons)
            # 插入在当前轮最后一条 user 消息之前，保持静态前缀 + 历史轮次完整命中 KV Cache
            insert_pos = len(assembled) - 1
            for idx in range(len(assembled) - 1, 0, -1):
                if assembled[idx].get("role") == "user":
                    insert_pos = idx
                    break
            assembled.insert(insert_pos, {"role": "system", "content": lesson_block})
            est_tokens = estimate_messages_tokens(assembled)
            if hooks is not None and record_lesson_hit:
                hooks.emit(
                    name="evolution.lesson_hit",
                    session_id=session_id,
                    user_id=user_id,
                    payload={
                        "lesson_ids": [l["lesson_id"] for l in matched_lessons],
                        "titles": [l["title"] for l in matched_lessons],
                    },
                )

        # 商家可变的公开政策只进入尾部，金额仍必须由确定性工具核验。
        try:
            store_rules = get_adapter(db_path).policy.merchant_config()
            defaults = config.MerchantPolicyConfig().to_dict()
            public_keys = ("return_window_days", "promo_threshold", "promo_discount")
            if any(store_rules.get(key) != defaults[key] for key in public_keys):
                rule_text = (f"[当前店铺公开规则] 无理由退货期限 {store_rules['return_window_days']} 天；"
                             f"新订单满 ¥{store_rules['promo_threshold']:.2f} 减 ¥{store_rules['promo_discount']:.2f}。"
                             " 历史订单依照下单时优惠重算；最终资格和金额以业务工具为准。")
                insert_pos = next((i for i in range(len(assembled) - 1, 0, -1) if assembled[i].get("role") == "user"), len(assembled))
                assembled.insert(insert_pos, {"role": "system", "content": rule_text})
                est_tokens = estimate_messages_tokens(assembled)
        except Exception:
            pass

        # 仅在尾部注入当轮服务语气，静态 Prompt 前缀仍可缓存。
        try:
            sentiment = handoff.get_handoff_state(user_id, db_path=db_path)
        except Exception:
            sentiment = {"sentiment_level": "normal", "mode": "BOT_ACTIVE"}
        level = sentiment.get("sentiment_level")
        if sentiment.get("mode") == "BOT_ACTIVE" and level in ("elevated", "high"):
            guidance = ("买家持续不满：先承认具体问题，简洁说明已核实事实和下一步；如要求人工则立即转接。"
                        if level == "high" else "买家有不满：先回应具体困扰，再说明可执行的下一步。")
            insert_pos = next((i for i in range(len(assembled) - 1, 0, -1) if assembled[i].get("role") == "user"), len(assembled))
            assembled.insert(insert_pos, {"role": "system", "content": f"[本轮服务语气提示] {guidance} 不得因情绪跳过资格、审批或资金风控。"})
            est_tokens = estimate_messages_tokens(assembled)

        context.last_context_stats = {
            "estimated_tokens": est_tokens,
            "high_watermark_tokens": self.config.high_watermark_tokens,
            "sanitized_dangling_tools": sanitize_stats["dropped_dangling_tools"],
            "sanitized_bad_tool_pairs": sanitize_stats["dropped_bad_tool_pairs"],
            "enriched_latest_bad_tools": sanitize_stats["enriched_latest_bad_tools"],
            "matched_lesson_ids": [l["lesson_id"] for l in matched_lessons],
            "sentiment_level": level,
            "stage1_folded_tools": stage1_folded,
            "stage3_emergency_folded_tools": emergency_folded,
            "compacted_this_step": compacted_this_step,
            "compaction_count": context.compaction_count,
            "compacted_before_idx": context.compacted_before_idx,
            "active_messages": len(folded_active),
            "total_dialogue_messages": len(dialogue),
            "has_summary": bool(context.summary.strip()),
            "has_profile": bool(profile and (profile.get("hard_facts") or profile.get("soft_preferences"))),
        }
        return public_messages(assembled)

    def build_emergency_minimal_messages(
        self,
        context: ConversationContext,
        user_id: str,
        db_path: Path = db.DEFAULT_DB_PATH,
    ) -> list[dict[str, Any]]:
        """当模型 API 仍报 400 context_length_exceeded 时的最后一道应急硬裁切：仅留 system+summary+当前最新 1 轮。"""
        profile: dict[str, Any] | None = None
        if self.config.enable_profile_injection:
            try:
                profile = memory.get_user_profile(
                    user_id, db_path=db_path, auto_sync_hard_facts=False
                )
            except Exception:
                profile = None

        dialogue = public_messages(context.get_dialogue_messages())
        turns = split_dialogue_into_turns(dialogue)
        latest_turns = turns[-1:] if turns else []
        clean_latest, _ = sanitize_tool_messages(latest_turns, all_completed=False)
        folded_latest, _, _ = _clone_and_fold_turns(
            clean_latest,
            keep_raw_completed_turns=0,
            fold_current_earlier_steps=True,
        )
        system_content = self._assemble_system_content(context, profile)
        return public_messages([{"role": "system", "content": system_content}, *folded_latest])


# ---------- 4 层 JSON 防御 + 异步长期软偏好提取 Worker（挂在 turn.end） ----------


def parse_and_validate_profile_json(
    raw_text: str,
    max_items: int = 5,
    max_chars: int = 25,
) -> tuple[bool, list[str] | None]:
    """第 2 & 3 层 JSON 防御：容错剥离代码块 + 严格 Schema 校验 + 隐私/风控脱敏清洗。

    返回 (changed, cleaned_preferences)；若结构非法则抛出 ValueError，由第 4 层 Fail-Safe 拦截。
    """
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("模型返回为空")

    fence_match = _FENCE_RE.search(text)
    if fence_match:
        text = fence_match.group(1).strip()

    # 容错提取最外层 JSON 对象
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError("未找到合法 JSON 对象边界")
    candidate = text[start : end + 1]

    data = json.loads(candidate)
    if not isinstance(data, dict):
        raise ValueError("顶层结构必须是 JSON 对象")

    changed = data.get("changed")
    if not isinstance(changed, bool):
        raise ValueError("缺少布尔字段 changed")

    if not changed:
        return False, None

    raw_prefs = data.get("soft_preferences")
    if not isinstance(raw_prefs, list):
        raise ValueError("changed=true 时 soft_preferences 必须是字符串数组")

    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_prefs:
        if not isinstance(item, str):
            continue
        s = _sanitize_risk_terms(item)
        # 过滤手机号与身份证号等敏感隐私
        if _PHONE_RE.search(s) or _ID_CARD_RE.search(s):
            continue
        s = re.sub(r"\s+", " ", s).strip(" -•·;；。.")
        if not s:
            continue
        if len(s) > max_chars:
            s = s[:max_chars]
        if s not in seen:
            seen.add(s)
            cleaned.append(s)
        if len(cleaned) >= max_items:
            break

    return True, cleaned


class UserProfileWorker:
    """独立于在线聊天的长期用户画像 Cron 批处理器（默认每 2 小时运行，彻底脱离每轮对话热链路）。

    核心原则：
    - 在线对话 turn.end 绝不触发画像 LLM，保证零抖动、零额外并发、不打穿当前会话 KV Cache；
    - 仅由 2 小时定时 Cron 扫库：无新增对话/归档历史的用户直接跳过（0 LLM）；
    - 有新增历史的用户，将新增买家原话交给 4 层 JSON 防御模型决定是否更新；成功才推进游标，失败保持旧库与旧游标不变。
    """

    def __init__(
        self,
        client: Any,
        model: str,
        db_path: Path = db.DEFAULT_DB_PATH,
        config: ContextConfig | None = None,
        hooks: HookManager | None = None,
    ) -> None:
        self.client = client
        self.model = model
        self.db_path = db_path
        self.config = config or ContextConfig()
        self.hooks = hooks
        self._user_locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def _get_lock(self, user_id: str) -> threading.Lock:
        with self._guard:
            lock = self._user_locks.get(user_id)
            if lock is None:
                lock = threading.Lock()
                self._user_locks[user_id] = lock
            return lock

    def _call_profile_llm(self, existing_prefs: list[str], utterances: list[str]) -> str:
        """第 1 层防御：优先启用原生 response_format={'type': 'json_object'}；不支持时自动降级。"""
        user_prompt = (
            f"【已有长期偏好】\n{sanitize_text(json.dumps(existing_prefs, ensure_ascii=False))[0]}\n\n"
            f"【买家近期新增原话（仅用户发言）】\n"
            + "\n".join(f"{idx}. {sanitize_text(u)[0]}" for idx, u in enumerate(utterances, start=1))
        )
        messages = [
            {"role": "system", "content": PROFILE_EXTRACTION_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]
        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=0.1,
                max_tokens=200,
                response_format={"type": "json_object"},
            )
        except TypeError:
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=0.1,
                max_tokens=200,
            )
        except Exception as exc:
            if "response_format" in str(exc).lower():
                resp = self.client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    temperature=0.1,
                    max_tokens=200,
                )
            else:
                raise
        return str(resp.choices[0].message.content or "")

    def run_extraction_now(
        self,
        user_id: str,
        session_id: str,
        utterances: list[str],
        next_msg_id: int | None = None,
        next_session_idx: int | None = None,
    ) -> dict[str, Any]:
        """执行一次完整的 4 层防御软偏好提取与落库（仅成功时推进游标）。"""
        lock = self._get_lock(user_id)
        with lock:
            clean_utterances = [u.strip() for u in utterances if u and len(u.strip()) >= 4]
            if not clean_utterances:
                # 仅含极短寒暄（如“好的”“嗯”），不调用 LLM，直接推进游标跳过
                memory.save_user_soft_preferences(
                    user_id,
                    None,
                    db_path=self.db_path,
                    changed=False,
                    next_msg_id=next_msg_id,
                    next_session_idx=next_session_idx,
                )
                return {"ok": True, "changed": False, "skipped": True}

            profile = memory.get_user_profile(
                user_id, db_path=self.db_path, auto_sync_hard_facts=False
            )
            existing_prefs = list(profile.get("soft_preferences") or [])

            try:
                raw_text = self._call_profile_llm(existing_prefs, clean_utterances)
                changed, new_prefs = parse_and_validate_profile_json(
                    raw_text,
                    max_items=self.config.max_soft_preferences,
                    max_chars=self.config.max_preference_chars,
                )
            except Exception as exc:
                # 第 4 层防御：Fail-Safe 绝不覆盖已有合法画像，也绝不推进游标（等待下个 Cron 周期重试）
                logging.warning("长期用户画像 JSON 解析/校验失败（已保持旧画像与旧游标不变）: %s", exc)
                if self.hooks is not None:
                    self.hooks.emit(
                        name="profile.error",
                        session_id=session_id,
                        user_id=user_id,
                        payload={"error": str(exc)},
                    )
                return {"ok": False, "changed": False, "error": str(exc)}

            if changed and new_prefs is not None:
                memory.save_user_soft_preferences(
                    user_id,
                    new_prefs,
                    db_path=self.db_path,
                    changed=True,
                    next_msg_id=next_msg_id,
                    next_session_idx=next_session_idx,
                )
                if self.hooks is not None:
                    self.hooks.emit(
                        name="profile.updated",
                        session_id=session_id,
                        user_id=user_id,
                        payload={"soft_preferences": new_prefs},
                    )
                return {"ok": True, "changed": True, "soft_preferences": new_prefs}

            memory.save_user_soft_preferences(
                user_id,
                None,
                db_path=self.db_path,
                changed=False,
                next_msg_id=next_msg_id,
                next_session_idx=next_session_idx,
            )
            if self.hooks is not None:
                self.hooks.emit(
                    name="profile.unchanged",
                    session_id=session_id,
                    user_id=user_id,
                    payload={"existing_count": len(existing_prefs)},
                )
            return {"ok": True, "changed": False, "soft_preferences": existing_prefs}

    def process_user_if_needed(self, user_id: str) -> dict[str, Any]:
        """检查单个用户是否存在新增待归档历史；没有则直接跳过（0 LLM），有则交模型决策。"""
        batch = memory.collect_unprofiled_user_history(user_id, db_path=self.db_path)
        if not batch["has_new"]:
            return {
                "user_id": user_id,
                "status": "skipped",
                "reason": "no_new_history",
            }
        res = self.run_extraction_now(
            user_id=user_id,
            session_id="cron-profile",
            utterances=batch["new_utterances"],
            next_msg_id=batch["next_msg_id"],
            next_session_idx=batch["next_session_idx"],
        )
        if not res.get("ok"):
            return {"user_id": user_id, "status": "error", "error": res.get("error", "")}
        if res.get("skipped"):
            return {"user_id": user_id, "status": "skipped", "reason": "trivial_utterances"}
        return {
            "user_id": user_id,
            "status": "updated" if res.get("changed") else "unchanged",
            "new_messages": batch["new_count"],
        }

    def run_cron_batch(self, user_ids: list[str] | None = None) -> dict[str, Any]:
        """执行一次全量定时批处理：逐个扫描用户，仅对有新增归档历史的用户调用模型。"""
        targets = (
            list(user_ids)
            if user_ids is not None
            else memory.list_all_user_ids_for_profile_cron(db_path=self.db_path)
        )
        updated: list[str] = []
        unchanged: list[str] = []
        skipped: list[str] = []
        errors: list[dict[str, str]] = []

        for uid in targets:
            item = self.process_user_if_needed(uid)
            st = item["status"]
            if st == "updated":
                updated.append(uid)
            elif st == "unchanged":
                unchanged.append(uid)
            elif st == "skipped":
                skipped.append(uid)
            else:
                errors.append({"user_id": uid, "error": str(item.get("error", ""))})

        report = {
            "ran_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "checked_users": len(targets),
            "updated_users": updated,
            "unchanged_users": unchanged,
            "skipped_users": skipped,
            "errors": errors,
        }
        if self.hooks is not None:
            self.hooks.emit(
                name="profile.cron_completed",
                session_id="cron-profile",
                user_id="SYSTEM",
                payload=report,
            )
        return report


class ProfileCronScheduler:
    """进程内 2 小时周期 Cron 定时器（默认 7200 秒 = 0 */2 * * *，支持优雅退出与手动触发）。"""

    def __init__(
        self,
        worker: UserProfileWorker,
        interval_seconds: int = DEFAULT_PROFILE_CRON_INTERVAL_SECONDS,
    ) -> None:
        self.worker = worker
        self.interval_seconds = max(1, int(interval_seconds))
        self._stop_event = threading.Event()
        self._run_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.last_run_at: str = ""
        self.next_run_at: str = ""
        self.last_report: dict[str, Any] | None = None

    def _compute_next_run(self) -> str:
        nxt = datetime.now() + timedelta(seconds=self.interval_seconds)
        return nxt.strftime("%Y-%m-%d %H:%M:%S")

    def trigger_now(self) -> dict[str, Any]:
        """互斥执行一次完整批处理（定时触发或控制台手动点击触发共用）。"""
        with self._run_lock:
            report = self.worker.run_cron_batch()
            self.last_run_at = report["ran_at"]
            self.last_report = report
            if self._thread is not None and self._thread.is_alive():
                self.next_run_at = self._compute_next_run()
            return report

    def _loop(self) -> None:
        self.next_run_at = self._compute_next_run()
        while not self._stop_event.wait(self.interval_seconds):
            try:
                self.trigger_now()
            except Exception as exc:
                logging.warning("用户画像 2 小时 Cron 批处理异常: %s", exc)
            self.next_run_at = self._compute_next_run()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="profile-cron-2h"
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)

    def status(self) -> dict[str, Any]:
        return {
            "running": bool(self._thread is not None and self._thread.is_alive()),
            "cron_expression": "0 */2 * * *",
            "interval_seconds": self.interval_seconds,
            "last_run_at": self.last_run_at,
            "next_run_at": self.next_run_at,
            "last_report": self.last_report,
        }
