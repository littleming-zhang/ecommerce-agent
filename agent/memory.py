"""agent/memory.py — 按 (session_id, user_id) 严格隔离的会话持久化存储（F-006）。

安全与隔离设计：
- SQLite 主键为 (session_id, user_id)：即使同一浏览器切换买家账号，不同用户的上下文与界面记录也物理隔离；
- 服务进程重启后，只要 session_id + user_id 一致即可完整恢复多轮对话上下文。
"""

from __future__ import annotations

import json
import copy
from datetime import datetime
from pathlib import Path
import sqlite3
from typing import Any

from agent.prompts import ConversationContext
from agent.disclosure import POLICY_VERSION, public_card, public_messages, public_payload, sanitize_text
from backend import db


def _ensure_sessions_table(db_path: Path) -> None:
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                messages_json TEXT NOT NULL,
                ui_messages_json TEXT NOT NULL DEFAULT '[]',
                summary TEXT NOT NULL DEFAULT '',
                compacted_before_idx INTEGER NOT NULL DEFAULT 0,
                compaction_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (session_id, user_id)
            )
            """
        )
        db.ensure_columns(conn, 'sessions', {
            'disclosure_version': 'INTEGER NOT NULL DEFAULT 0',
            'summary': "TEXT NOT NULL DEFAULT ''",
            'compacted_before_idx': 'INTEGER NOT NULL DEFAULT 0',
            'compaction_count': 'INTEGER NOT NULL DEFAULT 0',
        })


def save_session(
    session_id: str,
    user_id: str,
    context: ConversationContext,
    ui_messages: list[dict[str, str]] | None = None,
    db_path: Path = db.DEFAULT_DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> None:
    """持久化保存该买家会话的模型上下文、滚动摘要游标与展示消息。"""
    if connection is None:
        _ensure_sessions_table(db_path)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    messages_json = json.dumps(context.to_messages(), ensure_ascii=False)
    ui_json = json.dumps(ui_messages or [], ensure_ascii=False)
    summary = str(getattr(context, "summary", "") or "")
    compacted_before_idx = max(0, int(getattr(context, "compacted_before_idx", 0) or 0))
    compaction_count = max(0, int(getattr(context, "compaction_count", 0) or 0))

    with db.get_connection(db_path, connection) as conn:
        conn.execute(
            """
            INSERT INTO sessions (
                session_id, user_id, messages_json, ui_messages_json,
                summary, compacted_before_idx, compaction_count, updated_at, disclosure_version
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id, user_id) DO UPDATE SET
                messages_json = excluded.messages_json,
                ui_messages_json = excluded.ui_messages_json,
                summary = excluded.summary,
                compacted_before_idx = excluded.compacted_before_idx,
                compaction_count = excluded.compaction_count,
                updated_at = excluded.updated_at,
                disclosure_version = excluded.disclosure_version
            """,
            (
                session_id,
                user_id,
                messages_json,
                ui_json,
                summary,
                compacted_before_idx,
                compaction_count,
                now,
                POLICY_VERSION,
            ),
        )


def load_session(
    session_id: str,
    user_id: str,
    db_path: Path = db.DEFAULT_DB_PATH,
) -> tuple[ConversationContext, list[dict[str, str]]] | None:
    """加载指定 (session_id, user_id) 的持久化会话与滚动压缩状态；不存在返回 None。"""
    _ensure_sessions_table(db_path)
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT messages_json, ui_messages_json, summary, compacted_before_idx, compaction_count, disclosure_version
            FROM sessions
            WHERE session_id = ? AND user_id = ?
            """,
            (session_id, user_id),
        ).fetchone()
    if not row:
        return None

    messages = json.loads(row["messages_json"] or "[]")
    ui_messages = json.loads(row["ui_messages_json"] or "[]")
    if not messages:
        return None
    ctx = ConversationContext.from_messages(
        messages,
        summary=str(row["summary"] or ""),
        compacted_before_idx=int(row["compacted_before_idx"] or 0),
        compaction_count=int(row["compaction_count"] or 0),
    )
    if row["disclosure_version"] < POLICY_VERSION:
        ctx.summary, ctx.compacted_before_idx = "", 0
    return ctx, public_payload(ui_messages)


def get_session_memory_state(
    session_id: str,
    user_id: str,
    db_path: Path = db.DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """返回指定会话的滚动摘要与游标观测状态（供商家后台或测试 inspect）。"""
    _ensure_sessions_table(db_path)
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT messages_json, summary, compacted_before_idx, compaction_count, updated_at
            FROM sessions
            WHERE session_id = ? AND user_id = ?
            """,
            (session_id, user_id),
        ).fetchone()
    if not row:
        return {
            "exists": False,
            "summary": "",
            "compacted_before_idx": 0,
            "compaction_count": 0,
            "total_messages": 0,
            "active_messages": 0,
            "updated_at": "",
        }
    msgs = json.loads(row["messages_json"] or "[]")
    dialogue_count = max(0, len(msgs) - 1) if msgs and msgs[0].get("role") == "system" else len(msgs)
    idx = max(0, int(row["compacted_before_idx"] or 0))
    return {
        "exists": True,
        "summary": str(row["summary"] or ""),
        "compacted_before_idx": idx,
        "compaction_count": int(row["compaction_count"] or 0),
        "total_messages": dialogue_count,
        "active_messages": max(0, dialogue_count - idx),
        "updated_at": str(row["updated_at"] or ""),
    }


def clear_session(
    session_id: str,
    user_id: str,
    db_path: Path = db.DEFAULT_DB_PATH,
) -> None:
    """清空指定 (session_id, user_id) 的持久化会话。"""
    _ensure_sessions_table(db_path)
    with db.get_connection(db_path) as conn:
        conn.execute(
            "DELETE FROM sessions WHERE session_id = ? AND user_id = ?",
            (session_id, user_id),
        )


# ---------- 客服单流持久化聊天记录 + 游标上滑分页（按 user_id 隔离，不依赖 Cookie） ----------

def _ensure_chat_messages_table(db_path: Path) -> None:
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                card_json TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        db.ensure_columns(conn, 'chat_messages', {'internal_content': "TEXT NOT NULL DEFAULT ''", 'source_key': 'TEXT'})
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_source ON chat_messages(user_id,source_key) WHERE source_key IS NOT NULL")


def _row_to_ui_message(row: Any) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "id": int(row["id"]),
        "role": str(row["role"]),
        "content": str(row["content"]),
        "created_at": str(row["created_at"]),
    }
    raw_card = str(row["card_json"] or "")
    if raw_card:
        msg["card"] = json.loads(raw_card)
    return public_payload(msg)


def append_chat_message(
    user_id: str,
    role: str,
    content: str,
    card: dict[str, Any] | None = None,
    db_path: Path = db.DEFAULT_DB_PATH,
    source_key: str | None = None,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """向该买家的唯一客服聊天时间线追加一条持久化消息（可附带结构化下单卡片）。"""
    if connection is None:
        _ensure_chat_messages_table(db_path)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    internal_content = content if role != "user" else ""
    if role != "user":
        content = sanitize_text(content)[0]
    card = public_card(card)
    card_json = json.dumps(card, ensure_ascii=False) if card else ""
    with db.get_connection(db_path, connection) as conn:
        if source_key:
            previous = conn.execute("SELECT * FROM chat_messages WHERE user_id=? AND source_key=?", (user_id, source_key)).fetchone()
            if previous is not None:
                return _row_to_ui_message(previous)
        cur = conn.execute(
            """
            INSERT INTO chat_messages (user_id, role, content, card_json, created_at, source_key, internal_content)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, role, content, card_json, now, source_key, internal_content),
        )
        msg_id = int(cur.lastrowid)

    out: dict[str, Any] = {
        "id": msg_id,
        "role": role,
        "content": content,
        "created_at": now,
    }
    if card:
        out["card"] = card
    return out


def publish_run(run_id: str, user_id: str, session_id: str,
                context: ConversationContext, db_path: Path = db.DEFAULT_DB_PATH) -> dict[str, Any]:
    """最终快照、会话和聊天回执原子发布；重试发布复用同一消息 ID。"""
    _ensure_sessions_table(db_path)
    _ensure_chat_messages_table(db_path)
    with db.get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM agent_runs WHERE run_id=? AND user_id=? AND session_id=? AND stage='COMPLETED'",
                           (run_id, user_id, session_id)).fetchone()
        if row is None:
            raise ValueError("当前执行尚未完成或不属于该会话")
        payload = json.loads(row["payload_json"])
        reply, card = sanitize_text(payload["final_reply"])[0], public_card(payload.get("card"))
        user_content = row["user_input"]
        user_card = None
        evidence_table = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='evidence_uploads'").fetchone()
        if evidence_table and "run_id" in {c["name"] for c in conn.execute("PRAGMA table_info(evidence_uploads)")}:
            evidence = conn.execute("SELECT * FROM evidence_uploads WHERE run_id=? AND user_id=?", (run_id, user_id)).fetchone()
            if evidence:
                analysis = json.loads(evidence["analysis_json"] or "{}")
                user_content = evidence["note"] or "[上传图片凭证]"
                user_card = {"type": "evidence_image", "evidence_id": evidence["evidence_id"],
                             "image_url": f"/api/uploads/{evidence['filename']}", "order_id": evidence["order_id"],
                             "analysis": analysis, "vision_mode": evidence["vision_mode"]}
        # 已发布的旧请求只回放消息，不覆盖后续轮次的会话上下文。
        if not row["delivered"]:
            save_session(session_id, user_id, context, db_path=db_path, connection=conn)
        u_msg = append_chat_message(user_id, "user", user_content, card=user_card, db_path=db_path,
                                   source_key=f"run:{run_id}:user", connection=conn)
        a_msg = append_chat_message(user_id, "assistant", reply, card=card, db_path=db_path,
                                   source_key=f"run:{run_id}:assistant", connection=conn)
        conn.execute("UPDATE agent_runs SET delivered=1 WHERE run_id=? AND user_id=?", (run_id, user_id))
        return {"reply": reply, "user_message": u_msg, "assistant_message": a_msg,
                "published": not bool(row["delivered"])}


def sync_session_events(session_id: str, user_id: str, context: ConversationContext,
                        db_path: Path = db.DEFAULT_DB_PATH) -> list[dict[str, Any]]:
    """回执写入聊天、更新会话与标记消费共同提交，避免先消费后宕机丢通知。"""
    _ensure_sessions_table(db_path)
    _ensure_chat_messages_table(db_path)
    updated = copy.deepcopy(context)
    with db.get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("""SELECT * FROM session_events
            WHERE session_id=? AND user_id=? AND consumed=0 ORDER BY created_at,event_id""",
            (session_id, user_id)).fetchall()
        if not rows:
            return []
        messages = []
        for row in rows:
            updated.add_system_event(sanitize_text(row["message"])[0])
            messages.append(append_chat_message(user_id, "assistant", row["message"], db_path=db_path,
                            source_key=f"event:{row['event_id']}", connection=conn))
            conn.execute("UPDATE session_events SET consumed=1 WHERE event_id=? AND user_id=?",
                         (row["event_id"], user_id))
        save_session(session_id, user_id, updated, db_path=db_path, connection=conn)
    context.__dict__.update(updated.__dict__)
    return messages


def update_chat_message_card_by_draft(
    user_id: str,
    draft_id: str,
    updated_card: dict[str, Any],
    db_path: Path = db.DEFAULT_DB_PATH,
) -> None:
    """买家点击确认/取消下单后，同步更新历史消息中对应卡片的状态（刷新后依然显示已下单/已取消）。"""
    updated_card = public_card(updated_card) or {}
    _ensure_chat_messages_table(db_path)
    like_pat = f'%"{draft_id}"%'
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT id FROM chat_messages
            WHERE user_id = ? AND card_json LIKE ?
            ORDER BY id DESC LIMIT 1
            """,
            (user_id, like_pat),
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE chat_messages SET card_json = ? WHERE id = ?",
                (json.dumps(updated_card, ensure_ascii=False), int(row["id"])),
            )


def get_chat_history(
    user_id: str,
    before_id: int | None = None,
    limit: int = 15,
    db_path: Path = db.DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """按游标分页拉取某买家的客服历史记录（默认返回最新 limit 条；传入 before_id 向上翻更早的记录）。"""
    _ensure_chat_messages_table(db_path)
    safe_limit = max(1, min(int(limit), 50))
    fetch_n = safe_limit + 1

    with db.get_connection(db_path) as conn:
        if before_id is not None:
            rows = conn.execute(
                """
                SELECT id, role, content, card_json, created_at
                FROM chat_messages
                WHERE user_id = ? AND id < ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (user_id, int(before_id), fetch_n),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, role, content, card_json, created_at
                FROM chat_messages
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (user_id, fetch_n),
            ).fetchall()

    has_more = len(rows) > safe_limit
    page_rows = list(reversed(rows[:safe_limit]))
    messages = [_row_to_ui_message(r) for r in page_rows]
    next_before_id = messages[0]["id"] if (has_more and messages) else None
    return {
        "messages": messages,
        "has_more": has_more,
        "next_before_id": next_before_id,
    }


def clear_chat_messages(user_id: str, db_path: Path = db.DEFAULT_DB_PATH) -> None:
    _ensure_chat_messages_table(db_path)
    with db.get_connection(db_path) as conn:
        conn.execute("DELETE FROM chat_messages WHERE user_id = ?", (user_id,))


def get_chat_messages_after(
    user_id: str,
    after_id: int,
    limit: int = 30,
    db_path: Path = db.DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    """拉取指定消息 ID 之后的新增消息（供买家端实时接收人工专员回复、接入/结案通知）。"""
    _ensure_chat_messages_table(db_path)
    safe_limit = max(1, min(int(limit), 100))
    with db.get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, role, content, card_json, created_at
            FROM chat_messages
            WHERE user_id = ? AND id > ?
            ORDER BY id ASC
            LIMIT ?
            """,
            (user_id, int(after_id), safe_limit),
        ).fetchall()
    return [_row_to_ui_message(r) for r in rows]


# ---------- 长期用户画像表（user_profiles）：硬事实走 SQL 0 LLM，软偏好由 2 小时 Cron 批处理维护 ----------

def _ensure_user_profiles_table(db_path: Path) -> None:
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_profiles (
                user_id TEXT PRIMARY KEY,
                hard_facts_json TEXT NOT NULL DEFAULT '{}',
                soft_preferences_json TEXT NOT NULL DEFAULT '[]',
                last_profiled_msg_id INTEGER NOT NULL DEFAULT 0,
                last_profiled_session_idx INTEGER NOT NULL DEFAULT 0,
                last_extracted_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        db.ensure_columns(conn, 'user_profiles', {
            'last_profiled_msg_id': 'INTEGER NOT NULL DEFAULT 0',
            'last_profiled_session_idx': 'INTEGER NOT NULL DEFAULT 0',
        })


def compute_user_hard_facts(
    user_id: str, db_path: Path = db.DEFAULT_DB_PATH
) -> dict[str, Any]:
    """确定性从 SQLite 汇总买家硬事实（0 LLM / 0 幻觉）。

    安全红线：严禁包含 is_high_risk / return_rate 等任何内部风控敏感字段！
    """
    user = db.get_user(user_id, db_path=db_path)
    if not user:
        return {}

    with db.get_connection(db_path) as conn:
        order_rows = conn.execute(
            """
            SELECT o.shipping_address, o.status, p.name AS product_name, p.category
            FROM orders o
            JOIN products p ON o.product_id = p.product_id
            WHERE o.user_id = ?
            ORDER BY o.created_at DESC
            LIMIT 20
            """,
            (user_id,),
        ).fetchall()

    default_address = str(order_rows[0]["shipping_address"]) if order_rows else ""
    owned_products: list[str] = []
    recent_categories: list[str] = []

    for row in order_rows:
        if row["status"] != "已退款":
            pname = str(row["product_name"])
            if pname not in owned_products and len(owned_products) < 5:
                owned_products.append(pname)
        cat = str(row["category"])
        if cat not in recent_categories and len(recent_categories) < 4:
            recent_categories.append(cat)

    return {
        "vip_level": str(user["tier"]),
        "default_address": default_address,
        "owned_products": owned_products,
        "recent_categories": recent_categories,
    }


def sync_user_hard_facts(
    user_id: str, db_path: Path = db.DEFAULT_DB_PATH
) -> dict[str, Any]:
    """同步刷新 user_profiles.hard_facts_json（下单确认、改地址或首次读取时调用，0 LLM）。"""
    _ensure_user_profiles_table(db_path)
    hard_facts = compute_user_hard_facts(user_id, db_path=db_path)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO user_profiles (
                user_id, hard_facts_json, soft_preferences_json,
                last_profiled_msg_id, last_profiled_session_idx, last_extracted_at, updated_at
            )
            VALUES (?, ?, '[]', 0, 0, '', ?)
            ON CONFLICT(user_id) DO UPDATE SET
                hard_facts_json = excluded.hard_facts_json,
                updated_at = excluded.updated_at
            """,
            (user_id, json.dumps(hard_facts, ensure_ascii=False), now),
        )
    return hard_facts


def get_user_profile(
    user_id: str,
    db_path: Path = db.DEFAULT_DB_PATH,
    auto_sync_hard_facts: bool = True,
) -> dict[str, Any]:
    """读取买家的完整长期画像（hard_facts + soft_preferences + Cron 批处理游标）。"""
    _ensure_user_profiles_table(db_path)
    if auto_sync_hard_facts:
        sync_user_hard_facts(user_id, db_path=db_path)

    with db.get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT user_id, hard_facts_json, soft_preferences_json,
                   last_profiled_msg_id, last_profiled_session_idx,
                   last_extracted_at, updated_at
            FROM user_profiles
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()

    if not row:
        return {
            "user_id": user_id,
            "hard_facts": {},
            "soft_preferences": [],
            "last_profiled_msg_id": 0,
            "last_profiled_session_idx": 0,
            "last_extracted_at": "",
            "updated_at": "",
        }
    return {
        "user_id": str(row["user_id"]),
        "hard_facts": json.loads(row["hard_facts_json"] or "{}"),
        "soft_preferences": json.loads(row["soft_preferences_json"] or "[]"),
        "last_profiled_msg_id": int(row["last_profiled_msg_id"] or 0),
        "last_profiled_session_idx": int(row["last_profiled_session_idx"] or 0),
        "last_extracted_at": str(row["last_extracted_at"] or ""),
        "updated_at": str(row["updated_at"] or ""),
    }


def collect_unprofiled_user_history(
    user_id: str,
    db_path: Path = db.DEFAULT_DB_PATH,
    max_utterances: int = 20,
) -> dict[str, Any]:
    """扫描某买家自上次 Cron 批处理以来尚未归档分析的新增历史（仅提取买家原话 + 游标快照）。

    支持双来源：
    1) WebUI 持久化聊天流 chat_messages（id > last_profiled_msg_id 且 role='user'）
    2) 会话表 sessions（dialogue 下标 >= last_profiled_session_idx 的 role='user' 原话，以及最新压缩摘要）
    若均无任何新增内容，返回 has_new=False，Cron 任务直接跳过，0 LLM 调用。
    """
    _ensure_user_profiles_table(db_path)
    _ensure_chat_messages_table(db_path)
    _ensure_sessions_table(db_path)

    profile = get_user_profile(user_id, db_path=db_path, auto_sync_hard_facts=False)
    last_msg_id = int(profile["last_profiled_msg_id"])
    last_sess_idx = int(profile["last_profiled_session_idx"])

    with db.get_connection(db_path) as conn:
        chat_rows = conn.execute(
            """
            SELECT id, content FROM chat_messages
            WHERE user_id = ? AND role = 'user' AND id > ?
            ORDER BY id ASC
            """,
            (user_id, last_msg_id),
        ).fetchall()

        sess_rows = conn.execute(
            """
            SELECT messages_json, summary, compacted_before_idx
            FROM sessions
            WHERE user_id = ?
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (user_id,),
        ).fetchall()

    new_max_msg_id = int(chat_rows[-1]["id"]) if chat_rows else last_msg_id
    utterances: list[str] = [
        str(r["content"]).strip()
        for r in chat_rows
        if str(r["content"]).strip()
    ]

    new_sess_idx = last_sess_idx
    archived_summary = ""
    if sess_rows:
        srow = sess_rows[0]
        msgs = json.loads(srow["messages_json"] or "[]")
        dialogue = msgs[1:] if msgs and msgs[0].get("role") == "system" else msgs
        if len(dialogue) > last_sess_idx:
            new_sess_idx = len(dialogue)
            # 若 WebUI chat_messages 为空（如 CLI/Eval 场景），从 sessions 增量补齐买家原话
            if not utterances:
                for m in dialogue[last_sess_idx:]:
                    if m.get("role") == "user":
                        text = str(m.get("content", "")).strip()
                        if text:
                            utterances.append(text)
            archived_summary = str(srow["summary"] or "").strip()

    has_new = (new_max_msg_id > last_msg_id) or (new_sess_idx > last_sess_idx)
    return {
        "has_new": bool(has_new and utterances),
        "new_utterances": utterances[-max_utterances:] if max_utterances > 0 else utterances,
        "new_count": len(utterances),
        "next_msg_id": new_max_msg_id,
        "next_session_idx": new_sess_idx,
        "archived_summary": archived_summary,
    }


def list_all_user_ids_for_profile_cron(db_path: Path = db.DEFAULT_DB_PATH) -> list[str]:
    """列出全部可能存在新增对话历史的 user_id 供 2 小时 Cron 扫描。"""
    _ensure_chat_messages_table(db_path)
    _ensure_sessions_table(db_path)
    with db.get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT user_id FROM chat_messages
            UNION
            SELECT DISTINCT user_id FROM sessions
            ORDER BY user_id ASC
            """
        ).fetchall()
    return [str(r["user_id"]) for r in rows]


def save_user_soft_preferences(
    user_id: str,
    soft_preferences: list[str] | None,
    db_path: Path = db.DEFAULT_DB_PATH,
    changed: bool = True,
    next_msg_id: int | None = None,
    next_session_idx: int | None = None,
) -> None:
    """Cron 批处理成功后原子落盘：更新软偏好（仅当 changed=True）并推进已归档游标。"""
    _ensure_user_profiles_table(db_path)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    existing = get_user_profile(user_id, db_path=db_path, auto_sync_hard_facts=False)
    target_msg_id = (
        max(int(existing["last_profiled_msg_id"]), int(next_msg_id))
        if next_msg_id is not None
        else int(existing["last_profiled_msg_id"])
    )
    target_sess_idx = (
        max(int(existing["last_profiled_session_idx"]), int(next_session_idx))
        if next_session_idx is not None
        else int(existing["last_profiled_session_idx"])
    )
    final_prefs = (
        soft_preferences
        if (changed and soft_preferences is not None)
        else list(existing["soft_preferences"])
    )

    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO user_profiles (
                user_id, hard_facts_json, soft_preferences_json,
                last_profiled_msg_id, last_profiled_session_idx, last_extracted_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                soft_preferences_json = excluded.soft_preferences_json,
                last_profiled_msg_id = excluded.last_profiled_msg_id,
                last_profiled_session_idx = excluded.last_profiled_session_idx,
                last_extracted_at = excluded.last_extracted_at,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                json.dumps(existing["hard_facts"] or {}, ensure_ascii=False),
                json.dumps(final_prefs, ensure_ascii=False),
                target_msg_id,
                target_sess_idx,
                now,
                now,
            ),
        )
