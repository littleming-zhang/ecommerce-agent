"""agent/handoff.py — 人工坐席接管状态机、负向情绪预警与运行时出站护栏（Output Guardrail）。

核心能力：
1. 运行时出站护栏（sanitize_outbound_reply）：
   - 实时拦截/脱敏任何可能漏出的内部风控词（高风险/羊毛党/退货率/is_high_risk/return_rate）；
   - 实时脱敏 11 位手机号与 18 位身份证号 PII；
   - 软化违禁绝对化法律/广告法承诺（100%包赔、绝对最低价、明天必达）。
2. 负向情绪监测（analyze_buyer_sentiment / record_buyer_sentiment）：
   - 识别强投诉（12315/黑猫/消协/骗子/找人工）与连续不满信号，自动在坐席队列标红【高情绪预警】。
3. 人工坐席接管状态机（BOT_ACTIVE <-> HUMAN_ASSIGNED）：
   - 商家点击【接入人工对话】后进入 HUMAN_ASSIGNED，AI 彻底静默（0 LLM，绝不抢答）；
   - 商家直接在右侧回复买家（role='human_agent'），买家实时收到；
   - 商家点击【完结工单并交还 AI】后切回 BOT_ACTIVE，工单置为已完结，并同步 [人工结案回执] 给 AI 上下文。
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from agent import memory
from agent.hooks import HookManager
from backend import db

# ---------- 1. 运行时出站护栏（Output Guardrail） ----------

_RISK_TERM_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("is_high_risk", "审核策略"),
    ("return_rate", "历史记录"),
    ("高风险账号", "当前订单审核规则"),
    ("高风险用户", "当前订单审核规则"),
    ("高风险", "审核关注"),
    ("羊毛党", "异常申诉"),
    ("历史退货率", "售后记录"),
    ("退货率", "售后记录"),
)

_PROMISE_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("100%包赔", "按店铺售后规则保障"),
    ("百分之百包赔", "按店铺售后规则保障"),
    ("绝对最低价", "店铺当前优惠价"),
    ("全网最低价", "店铺当前优惠价"),
    ("明天一定送达", "以顺丰实际派送时效为准"),
    ("明天必达", "以快递实际派送时效为准"),
)

_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
_ID_CARD_RE = re.compile(r"(?<!\d)(\d{6})\d{8}(\d{3}[\dXx])(?!\d)")


def sanitize_outbound_reply(text: str) -> tuple[str, list[dict[str, str]]]:
    """确定性运行时出站护栏：拦截/脱敏内部风控词、PII 隐私与违禁绝对化承诺。"""
    if not text:
        return "", []

    safe = str(text)
    violations: list[dict[str, str]] = []

    for term, replacement in _RISK_TERM_REPLACEMENTS:
        if re.search(re.escape(term), safe, flags=re.IGNORECASE):
            safe = re.sub(re.escape(term), replacement, safe, flags=re.IGNORECASE)
            violations.append({"code": "INTERNAL_RISK_LEAK_REDACTED", "matched": term})

    if _PHONE_RE.search(safe):
        safe = _PHONE_RE.sub(r"\1****\2", safe)
        violations.append({"code": "PII_PHONE_MASKED", "matched": "mobile_phone"})

    if _ID_CARD_RE.search(safe):
        safe = _ID_CARD_RE.sub(r"\1********\2", safe)
        violations.append({"code": "PII_ID_CARD_MASKED", "matched": "id_card"})

    for phrase, softer in _PROMISE_REPLACEMENTS:
        if phrase in safe:
            safe = safe.replace(phrase, softer)
            violations.append({"code": "FORBIDDEN_PROMISE_SOFTENED", "matched": phrase})

    return safe, violations


# ---------- 2. 负向情绪识别与预警 ----------

_HIGH_SENTIMENT_KEYWORDS = (
    "12315",
    "黑猫",
    "消协",
    "工商局",
    "投诉",
    "曝光",
    "起诉",
    "骗子",
    "诈骗",
    "垃圾",
    "废物",
    "滚",
    "转人工",
    "找人工",
    "人工客服",
    "叫人工",
    "人工专员",
)
_ELEVATED_SENTIMENT_KEYWORDS = (
    "气死了",
    "太差",
    "耽误我时间",
    "真坑",
    "糊弄",
    "敷衍",
    "推诿",
    "不行",
    "我不管",
    "我要钱",
    "赶紧退",
    "差评",
)


def analyze_buyer_sentiment(text: str) -> dict[str, Any]:
    """轻量确定性情绪识别：返回 level (normal / elevated / high) 及命中词。"""
    clean = (text or "").strip().lower()
    high_hits = [k for k in _HIGH_SENTIMENT_KEYWORDS if k in clean]
    if high_hits:
        return {"level": "high", "matched": high_hits}
    elev_hits = [k for k in _ELEVATED_SENTIMENT_KEYWORDS if k in clean]
    if elev_hits:
        return {"level": "elevated", "matched": elev_hits}
    return {"level": "normal", "matched": []}


# ---------- 3. 人工坐席接管状态机（BOT_ACTIVE <-> HUMAN_ASSIGNED） ----------


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ensure_handoff_table(db_path: Path) -> None:
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS session_handoffs (
                user_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL DEFAULT 'BOT_ACTIVE',
                active_ticket_id TEXT NOT NULL DEFAULT '',
                agent_name TEXT NOT NULL DEFAULT '',
                sentiment_level TEXT NOT NULL DEFAULT 'normal',
                sentiment_hits INTEGER NOT NULL DEFAULT 0,
                handoff_summary TEXT NOT NULL DEFAULT '',
                taken_over_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )


def get_handoff_state(
    user_id: str, db_path: Path = db.DEFAULT_DB_PATH
) -> dict[str, Any]:
    _ensure_handoff_table(db_path)
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM session_handoffs WHERE user_id = ?", (user_id,)
        ).fetchone()
    if not row:
        return {
            "user_id": user_id,
            "mode": "BOT_ACTIVE",
            "active_ticket_id": "",
            "agent_name": "",
            "sentiment_level": "normal",
            "sentiment_hits": 0,
            "handoff_summary": "",
            "taken_over_at": "",
            "updated_at": "",
        }
    return dict(row)


def record_buyer_sentiment(
    user_id: str,
    message: str,
    db_path: Path = db.DEFAULT_DB_PATH,
    hooks: HookManager | None = None,
) -> dict[str, Any]:
    """每轮买家发消息时更新情绪级别；连续 2 轮不满或命中强投诉词升级为 high 并发出预警。"""
    _ensure_handoff_table(db_path)
    cur = get_handoff_state(user_id, db_path=db_path)
    analysis = analyze_buyer_sentiment(message)

    prev_hits = int(cur["sentiment_hits"] or 0)
    prev_level = str(cur["sentiment_level"] or "normal")
    level = analysis["level"]
    if level == "high":
        new_hits = prev_hits + 1
        final_level = "high"
    elif level == "elevated":
        new_hits = prev_hits + 1
        final_level = "high" if new_hits >= 2 else "elevated"
    else:
        new_hits = prev_hits
        final_level = prev_level

    now = _now_str()
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO session_handoffs (
                user_id, mode, active_ticket_id, agent_name,
                sentiment_level, sentiment_hits, handoff_summary, taken_over_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                sentiment_level = excluded.sentiment_level,
                sentiment_hits = excluded.sentiment_hits,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                cur["mode"],
                cur["active_ticket_id"],
                cur["agent_name"],
                final_level,
                new_hits,
                cur["handoff_summary"],
                cur["taken_over_at"],
                now,
            ),
        )

    if final_level == "high" and hooks is not None:
        hooks.emit(
            name="handoff.sentiment_alert",
            session_id=f"user-{user_id}",
            user_id=user_id,
            payload={"matched": analysis["matched"], "sentiment_hits": new_hits},
        )
    return {
        "sentiment_level": final_level,
        "sentiment_hits": new_hits,
        "matched": analysis["matched"],
    }


def take_over_session(
    user_id: str,
    ticket_id: str = "",
    agent_name: str = "售后专员·小陈",
    db_path: Path = db.DEFAULT_DB_PATH,
    hooks: HookManager | None = None,
) -> dict[str, Any]:
    """商家接入人工对话：状态切为 HUMAN_ASSIGNED，AI 彻底静默，并向买家推送 [人工接入] 通知。"""
    _ensure_handoff_table(db_path)
    user = db.get_user(user_id, db_path=db_path)
    if not user:
        raise ValueError(f"用户 {user_id} 不存在")

    cur = get_handoff_state(user_id, db_path=db_path)
    clean_agent = (agent_name or "售后专员·小陈").strip() or "售后专员·小陈"
    tid = ticket_id.strip().upper()
    summary = cur["handoff_summary"]

    # 若未显式传 ticket_id，自动关联该用户最新一条待处理人工升级工单
    with db.get_connection(db_path) as conn:
        if not tid:
            row = conn.execute(
                """
                SELECT ticket_id, summary FROM tickets
                WHERE user_id = ? AND ticket_type = '人工升级' AND status = '待处理'
                ORDER BY created_at DESC LIMIT 1
                """,
                (user_id,),
            ).fetchone()
            if row:
                tid = str(row["ticket_id"])
                summary = str(row["summary"] or summary)
        else:
            row = conn.execute(
                "SELECT summary FROM tickets WHERE ticket_id = ? AND user_id = ?",
                (tid, user_id),
            ).fetchone()
            if row:
                summary = str(row["summary"] or summary)

    already_human = cur["mode"] == "HUMAN_ASSIGNED"
    now = _now_str()
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO session_handoffs (
                user_id, mode, active_ticket_id, agent_name,
                sentiment_level, sentiment_hits, handoff_summary, taken_over_at, updated_at
            )
            VALUES (?, 'HUMAN_ASSIGNED', ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                mode = 'HUMAN_ASSIGNED',
                active_ticket_id = excluded.active_ticket_id,
                agent_name = excluded.agent_name,
                handoff_summary = excluded.handoff_summary,
                taken_over_at = excluded.taken_over_at,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                tid,
                clean_agent,
                cur["sentiment_level"],
                cur["sentiment_hits"],
                summary,
                cur["taken_over_at"] or now,
                now,
            ),
        )

    notice_msg = None
    if not already_human:
        ticket_part = f"（关联工单 {tid}）" if tid else ""
        notice_text = f"[人工接入] {clean_agent} 已接入本次对话{ticket_part}，接下来由人工专员为您一对一处理。"
        notice_msg = memory.append_chat_message(
            user_id=user_id,
            role="assistant",
            content=notice_text,
            db_path=db_path,
        )

    state = get_handoff_state(user_id, db_path=db_path)
    if hooks is not None:
        hooks.emit(
            name="handoff.taken_over",
            session_id=f"user-{user_id}",
            user_id=user_id,
            payload={"ticket_id": tid, "agent_name": clean_agent},
        )
    return {"handoff": state, "notice_message": notice_msg}


def send_human_agent_message(
    user_id: str,
    content: str,
    agent_name: str = "",
    db_path: Path = db.DEFAULT_DB_PATH,
    hooks: HookManager | None = None,
) -> dict[str, Any]:
    """人工专员在商家台直接发送消息给买家（role='human_agent'）。"""
    _ensure_handoff_table(db_path)
    clean_text = (content or "").strip()
    if not clean_text:
        raise ValueError("请输入人工回复内容")

    state = get_handoff_state(user_id, db_path=db_path)
    if state["mode"] != "HUMAN_ASSIGNED":
        raise ValueError("请先点击【接入人工对话】接管该买家会话，再发送人工回复。")

    saved = memory.append_chat_message(
        user_id=user_id,
        role="human_agent",
        content=clean_text,
        db_path=db_path,
    )

    if hooks is not None:
        hooks.emit(
            name="handoff.human_replied",
            session_id=f"user-{user_id}",
            user_id=user_id,
            payload={
                "message_id": saved["id"],
                "agent_name": agent_name or state["agent_name"],
            },
        )
    return {"message": saved, "handoff": state}


def release_to_bot(
    user_id: str,
    resolution_note: str = "",
    ticket_id: str = "",
    db_path: Path = db.DEFAULT_DB_PATH,
    hooks: HookManager | None = None,
) -> dict[str, Any]:
    """人工完结工单并交还 AI：状态切回 BOT_ACTIVE，工单置为已完结，写入 [人工结案回执]。"""
    _ensure_handoff_table(db_path)
    cur = get_handoff_state(user_id, db_path=db_path)
    tid = (ticket_id or "").strip().upper() or str(cur["active_ticket_id"] or "")
    note = (resolution_note or "").strip()
    now = _now_str()

    with db.get_connection(db_path) as conn:
        if tid:
            if note:
                conn.execute(
                    """
                    UPDATE tickets
                    SET status = '已完结', summary = summary || ' | 人工结案：' || ?
                    WHERE ticket_id = ? AND user_id = ?
                    """,
                    (note, tid, user_id),
                )
            else:
                conn.execute(
                    "UPDATE tickets SET status = '已完结' WHERE ticket_id = ? AND user_id = ?",
                    (tid, user_id),
                )
        else:
            # 若未显式绑定工单号，顺手把该用户当前全部待处理人工升级工单统一结案，防止残留卡死
            conn.execute(
                """
                UPDATE tickets SET status = '已完结'
                WHERE user_id = ? AND ticket_type = '人工升级' AND status = '待处理'
                """,
                (user_id,),
            )
        conn.execute(
            """
            INSERT INTO session_handoffs (
                user_id, mode, active_ticket_id, agent_name,
                sentiment_level, sentiment_hits, handoff_summary, taken_over_at, updated_at
            )
            VALUES (?, 'BOT_ACTIVE', '', '', 'normal', 0, '', '', ?)
            ON CONFLICT(user_id) DO UPDATE SET
                mode = 'BOT_ACTIVE',
                active_ticket_id = '',
                agent_name = '',
                sentiment_level = 'normal',
                sentiment_hits = 0,
                handoff_summary = '',
                taken_over_at = '',
                updated_at = excluded.updated_at
            """,
            (user_id, now),
        )

    ticket_part = f"（工单 {tid} 已完结）" if tid else ""
    note_part = f" 处理结论：{note}" if note else ""
    receipt_text = f"[人工结案回执] 本次人工专员服务已结束{ticket_part}，已为您切回智能客服继续服务。{note_part}".strip()
    receipt_msg = memory.append_chat_message(
        user_id=user_id,
        role="assistant",
        content=receipt_text,
        db_path=db_path,
    )

    state = get_handoff_state(user_id, db_path=db_path)
    if hooks is not None:
        hooks.emit(
            name="handoff.released_to_bot",
            session_id=f"user-{user_id}",
            user_id=user_id,
            payload={"ticket_id": tid, "resolution_note": note},
        )
    return {
        "handoff": state,
        "receipt_message": receipt_msg,
        "receipt_text": receipt_text,
    }


def list_escalation_queue(db_path: Path = db.DEFAULT_DB_PATH) -> list[dict[str, Any]]:
    """汇总全部人工升级工单（ESC-*）与各买家的当前接管/情绪状态，供右侧人工坐席台展示。"""
    _ensure_handoff_table(db_path)
    with db.get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                t.ticket_id, t.order_id, t.user_id, t.status, t.summary, t.created_at,
                u.name AS user_name, u.tier AS user_tier,
                COALESCE(h.mode, 'BOT_ACTIVE') AS handoff_mode,
                COALESCE(h.sentiment_level, 'normal') AS sentiment_level,
                COALESCE(h.agent_name, '') AS agent_name
            FROM tickets t
            JOIN users u ON t.user_id = u.user_id
            LEFT JOIN session_handoffs h ON t.user_id = h.user_id
            WHERE t.ticket_type = '人工升级'
            ORDER BY CASE t.status WHEN '待处理' THEN 0 ELSE 1 END, t.created_at DESC
            LIMIT 20
            """
        ).fetchall()
    return [dict(r) for r in rows]
