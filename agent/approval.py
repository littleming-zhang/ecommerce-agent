"""agent/approval.py — 非阻塞 HITL 审批单服务与异步回执投递（F-005）。

核心设计（严格对齐 DESIGN.md v1.1 双环状态机）：
- 审批生命周期与买家对话生命周期彻底解耦：
  1. 触发需人工审批的写操作时，create_pending_approval() 写入 approvals + tickets 表并立即返回单号，
     绝不锁死买家会话，买家可以边等审批边聊其他商品或其他订单。
  2. 商家在后台调用 resolve_approval(approval_id, approve=True/False) 时：
     - 批准：以 approved_by_human=True 真实落库执行原定写操作，并投递 APPROVAL_APPROVED 异步回执；
     - 拒绝：绝不执行任何资金操作，投递脱敏的 APPROVAL_REJECTED 异步回执。
  3. 买家下一次发言前，agent/loop.py 调用 consume_session_events() 自动把未读回执注入对话上下文。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from backend import db


def _ensure_tables(db_path: Path) -> None:
    with db.get_connection(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS approvals (
                approval_id TEXT PRIMARY KEY,
                ticket_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                order_id TEXT,
                tool_name TEXT NOT NULL,
                tool_args_json TEXT NOT NULL,
                computed_amount REAL NOT NULL DEFAULT 0.0,
                audit_reason TEXT NOT NULL,
                rule_code TEXT NOT NULL,
                status TEXT NOT NULL,
                decision_note TEXT NOT NULL DEFAULT '',
                execution_result_json TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                resolved_at TEXT
            );

            CREATE TABLE IF NOT EXISTS session_events (
                event_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                message TEXT NOT NULL,
                consumed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            """
        )


def find_pending_approval(
    user_id: str,
    order_id: str | None,
    tool_name: str,
    db_path: Path = db.DEFAULT_DB_PATH,
) -> dict[str, Any] | None:
    """查询同一订单是否已有待审批的同类写操作（防止重复提交与并发双退）。"""
    if not order_id:
        return None
    _ensure_tables(db_path)
    oid = order_id.strip().upper()
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT * FROM approvals
            WHERE user_id = ? AND order_id = ? AND tool_name = ? AND status = 'PENDING'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (user_id, oid, tool_name),
        ).fetchone()
        return dict(row) if row else None


def create_pending_approval(
    session_id: str, user_id: str, order_id: str | None, tool_name: str,
    tool_args: dict[str, Any], computed_amount: float, audit_reason: str, rule_code: str,
    db_path: Path = db.DEFAULT_DB_PATH, request_key: str | None = None,
) -> dict[str, Any]:
    """会话适配层；审批业务记录与资金结果归后端服务管理。"""
    from backend import finance
    return finance.create_pending(session_id=session_id, user_id=user_id, order_id=order_id,
        tool_name=tool_name, tool_args=tool_args, computed_amount=computed_amount,
        audit_reason=audit_reason, rule_code=rule_code, db_path=db_path, request_key=request_key)


def list_approvals(
    status: str | None = None,
    user_id: str | None = None,
    db_path: Path = db.DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    """商家后台查询审批队列（可按 PENDING / APPROVED / REJECTED 过滤）。"""
    _ensure_tables(db_path)
    query = "SELECT * FROM approvals WHERE 1=1"
    params: list[Any] = []
    if status:
        query += " AND status = ?"
        params.append(status.strip().upper())
    if user_id:
        query += " AND user_id = ?"
        params.append(user_id.strip())
    query += " ORDER BY created_at DESC"

    with db.get_connection(db_path) as conn:
        rows = conn.execute(query, params).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["tool_args"] = json.loads(item["tool_args_json"] or "{}")
            results.append(item)
        return results


def resolve_approval(
    approval_id: str, approve: bool, decision_note: str = "",
    db_path: Path = db.DEFAULT_DB_PATH, internal_note: str = "",
) -> dict[str, Any]:
    from backend import finance
    from agent.disclosure import public_note
    return finance.resolve_approval(approval_id, approve, decision_note, db_path,
                                    public_note=public_note(decision_note), internal_note=internal_note)


def consume_session_events(
    session_id: str,
    user_id: str,
    db_path: Path = db.DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    """读取并消费该买家会话下尚未同步的异步审批回执（按 session_id + user_id 严格隔离）。"""
    _ensure_tables(db_path)
    with db.get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM session_events
            WHERE session_id = ? AND user_id = ? AND consumed = 0
            ORDER BY created_at ASC
            """,
            (session_id, user_id),
        ).fetchall()
        if not rows:
            return []
        ids = [r["event_id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        conn.execute(
            f"UPDATE session_events SET consumed = 1 WHERE event_id IN ({placeholders})",
            ids,
        )
        return [dict(r) for r in rows]
