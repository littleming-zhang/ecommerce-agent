"""人工坐席接管状态机与负向情绪预警；出站过滤委托 output_guard。"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from agent import memory
from agent.disclosure import public_note
from agent.hooks import HookManager
# 保留既有导入路径；输出规则的实现统一归 output_guard 管理。
from agent.output_guard import sanitize_outbound_reply
from backend import db

# ---------- 负向情绪识别与预警 ----------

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
    "我不管",
    "我要钱",
    "赶紧退",
    "差评",
)
# 仅匹配明确不满拒绝的“不行”（如“不行，我要退/我要钱”），避免误伤“行不行/用着行不行”等中性疑问
_NEUTRAL_BUXING_RE = re.compile(r"行不行|可不行|不行吗|不行呀|不行呢|不行啊")
_FRUSTRATED_BUXING_RE = re.compile(r"(?:^|[，,。！!?\s])不行(?:[，,。！!?\s]|$|(?:我要|必须|赶紧|直接|退|赔|换))")


def analyze_buyer_sentiment(text: str) -> dict[str, Any]:
    """轻量确定性情绪识别：返回 level (normal / elevated / high) 及命中词，排除中性疑问误报。"""
    clean = (text or "").strip().lower()
    high_hits = [k for k in _HIGH_SENTIMENT_KEYWORDS if k in clean]
    if high_hits:
        return {"level": "high", "matched": high_hits}
    elev_hits = [k for k in _ELEVATED_SENTIMENT_KEYWORDS if k in clean]
    if not _NEUTRAL_BUXING_RE.search(clean) and _FRUSTRATED_BUXING_RE.search(clean):
        elev_hits.append("不行")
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
        new_hits = min(prev_hits + 1, 5)
        final_level = "high"
    elif level == "elevated":
        new_hits = min(prev_hits + 1, 5)
        final_level = "high" if new_hits >= 2 else "elevated"
    else:
        # 正常平和消息逐步降温衰减，避免一次不满后永久卡死在高情绪状态
        new_hits = max(0, prev_hits - 1)
        if prev_level == "elevated":
            final_level = "normal" if new_hits == 0 else "elevated"
        elif prev_level == "high" and cur["mode"] != "HUMAN_ASSIGNED":
            final_level = "elevated" if new_hits == 0 else "high"
        else:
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
    internal_note: str = "",
) -> dict[str, Any]:
    """人工完结工单并交还 AI：状态切回 BOT_ACTIVE，工单置为已完结，写入 [人工结案回执]。"""
    _ensure_handoff_table(db_path)
    cur = get_handoff_state(user_id, db_path=db_path)
    tid = (ticket_id or "").strip().upper() or str(cur["active_ticket_id"] or "")
    note = (resolution_note or "").strip()
    buyer_note = public_note(note)
    now = _now_str()

    with db.get_connection(db_path) as conn:
        db.ensure_note_columns(conn)
        if tid:
            conn.execute("UPDATE tickets SET public_note=?,internal_note=? WHERE ticket_id=? AND user_id=?",
                         (buyer_note, internal_note, tid, user_id))
        else:
            conn.execute("""UPDATE tickets SET public_note=?,internal_note=? WHERE user_id=?
                         AND ticket_type='人工升级' AND status='待处理'""", (buyer_note, internal_note, user_id))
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
    note_part = f" 处理结论：{buyer_note}" if buyer_note else ""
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
