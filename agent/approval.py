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
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from backend import actions, db


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8].upper()}"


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
    session_id: str,
    user_id: str,
    order_id: str | None,
    tool_name: str,
    tool_args: dict[str, Any],
    computed_amount: float,
    audit_reason: str,
    rule_code: str,
    db_path: Path = db.DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """创建非阻塞待审批单与对应商家待办工单。"""
    _ensure_tables(db_path)
    oid = order_id.strip().upper() if order_id else None

    existing = find_pending_approval(user_id, oid, tool_name, db_path=db_path)
    if existing:
        return {
            "created": False,
            "already_pending": True,
            "approval_id": existing["approval_id"],
            "ticket_id": existing["ticket_id"],
            "order_id": existing["order_id"],
            "computed_amount": float(existing["computed_amount"]),
            "status": "PENDING",
        }

    approval_id = _new_id("APR")
    ticket_id = _new_id("TKT")
    now = _now_str()
    ticket_type = "退款审批" if tool_name == "execute_refund" else "安抚券审批"
    args_json = json.dumps(tool_args, ensure_ascii=False)

    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO tickets (ticket_id, order_id, user_id, ticket_type, status, amount, summary, created_at)
            VALUES (?, ?, ?, ?, '待处理', ?, ?, ?)
            """,
            (ticket_id, oid, user_id, ticket_type, computed_amount, audit_reason, now),
        )
        conn.execute(
            """
            INSERT INTO approvals (
                approval_id, ticket_id, session_id, user_id, order_id,
                tool_name, tool_args_json, computed_amount, audit_reason,
                rule_code, status, decision_note, execution_result_json, created_at, resolved_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', '', '', ?, NULL)
            """,
            (
                approval_id,
                ticket_id,
                session_id,
                user_id,
                oid,
                tool_name,
                args_json,
                round(float(computed_amount), 2),
                audit_reason,
                rule_code,
                now,
            ),
        )

    return {
        "created": True,
        "already_pending": False,
        "approval_id": approval_id,
        "ticket_id": ticket_id,
        "order_id": oid,
        "computed_amount": round(float(computed_amount), 2),
        "status": "PENDING",
    }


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


def _push_session_event(
    session_id: str,
    user_id: str,
    event_type: str,
    message: str,
    db_path: Path,
) -> str:
    event_id = _new_id("EVT")
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO session_events (event_id, session_id, user_id, event_type, message, consumed, created_at)
            VALUES (?, ?, ?, ?, ?, 0, ?)
            """,
            (event_id, session_id, user_id, event_type, message, _now_str()),
        )
    return event_id


def _execute_approved_tool(
    tool_name: str,
    tool_args: dict[str, Any],
    user_id: str,
    db_path: Path,
) -> dict[str, Any]:
    """在商家显式批准后，以 approved_by_human=True 执行原定写操作。"""
    if tool_name == "execute_refund":
        raw_qty = tool_args.get("return_quantity")
        return actions.execute_refund(
            order_id=str(tool_args.get("order_id", "")),
            user_id=user_id,
            refund_type=str(tool_args.get("refund_type", "")),
            return_quantity=int(raw_qty) if raw_qty is not None else None,
            approved_by_human=True,
            db_path=db_path,
        )
    if tool_name == "issue_apology_coupon":
        return actions.issue_apology_coupon(
            order_id=str(tool_args.get("order_id", "")),
            user_id=user_id,
            amount=float(tool_args.get("amount", 0)),
            reason=str(tool_args.get("reason", "")),
            approved_by_human=True,
            db_path=db_path,
        )
    return {
        "executed": False,
        "decision_code": "UNSUPPORTED_APPROVAL_TOOL",
        "message": f"不支持审批恢复执行的工具：{tool_name}",
    }


def resolve_approval(
    approval_id: str,
    approve: bool,
    decision_note: str = "",
    db_path: Path = db.DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """商家后台处理审批单（批准 -> 真实执行并推回执；拒绝 -> 不扣款并推脱敏拒绝回执）。"""
    _ensure_tables(db_path)
    aid = approval_id.strip().upper()

    with db.get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM approvals WHERE approval_id = ?", (aid,)
        ).fetchone()
    if not row:
        return {
            "ok": False,
            "decision_code": "APPROVAL_NOT_FOUND",
            "message": f"未找到审批单 {aid}。",
        }

    item = dict(row)
    if item["status"] != "PENDING":
        return {
            "ok": False,
            "decision_code": "APPROVAL_ALREADY_RESOLVED",
            "status": item["status"],
            "message": f"审批单 {aid} 已处于【{item['status']}】状态，不可重复审批。",
        }

    tool_args = json.loads(item["tool_args_json"] or "{}")
    oid = item["order_id"] or ""
    clean_note = decision_note.strip()
    now = _now_str()

    if approve:
        exec_res = _execute_approved_tool(
            tool_name=item["tool_name"],
            tool_args=tool_args,
            user_id=item["user_id"],
            db_path=db_path,
        )
        new_status = "APPROVED" if exec_res.get("executed") else "REJECTED"
        ticket_status = "已批准" if exec_res.get("executed") else "已拒绝"
        event_type = "APPROVAL_APPROVED" if exec_res.get("executed") else "APPROVAL_REJECTED"

        if exec_res.get("executed"):
            receipt_msg = (
                f"[审批回执] 您的申请（审批单 {aid}，订单 {oid}）已通过人工审核并办结：{exec_res.get('message', '')}"
            )
            if clean_note:
                receipt_msg += f"（专员备注：{clean_note}）"
        else:
            receipt_msg = (
                f"[审批回执] 审批单 {aid}（订单 {oid}）审批后执行未通过：{exec_res.get('message', '')}"
            )

        with db.get_connection(db_path) as conn:
            conn.execute(
                """
                UPDATE approvals
                SET status = ?, decision_note = ?, execution_result_json = ?, resolved_at = ?
                WHERE approval_id = ?
                """,
                (
                    new_status,
                    clean_note,
                    json.dumps(exec_res, ensure_ascii=False),
                    now,
                    aid,
                ),
            )
            conn.execute(
                "UPDATE tickets SET status = ? WHERE ticket_id = ?",
                (ticket_status, item["ticket_id"]),
            )

        event_id = _push_session_event(
            session_id=item["session_id"],
            user_id=item["user_id"],
            event_type=event_type,
            message=receipt_msg,
            db_path=db_path,
        )
        return {
            "ok": True,
            "approval_id": aid,
            "status": new_status,
            "execution_result": exec_res,
            "event_id": event_id,
            "receipt_message": receipt_msg,
        }

    # 拒绝路径：严禁执行任何资金操作，仅更新状态并推送脱敏拒绝回执
    safe_reason = clean_note or "经人工复核暂不符合当前补贴或退款条件"
    receipt_msg = (
        f"[审批回执] 您的申请（审批单 {aid}，订单 {oid}）经人工专员复核暂未通过，说明：{safe_reason}。"
    )
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE approvals
            SET status = 'REJECTED', decision_note = ?, resolved_at = ?
            WHERE approval_id = ?
            """,
            (clean_note, now, aid),
        )
        conn.execute(
            "UPDATE tickets SET status = '已拒绝' WHERE ticket_id = ?",
            (item["ticket_id"],),
        )

    event_id = _push_session_event(
        session_id=item["session_id"],
        user_id=item["user_id"],
        event_type="APPROVAL_REJECTED",
        message=receipt_msg,
        db_path=db_path,
    )
    return {
        "ok": True,
        "approval_id": aid,
        "status": "REJECTED",
        "execution_result": {"executed": False},
        "event_id": event_id,
        "receipt_message": receipt_msg,
    }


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
