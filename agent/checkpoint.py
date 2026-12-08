"""运行检查点仓储。只管理执行快照、所有权和版本，不解释工具的业务含义。"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from backend import db


class CheckpointError(RuntimeError):
    """检查点失败必须阻断主流程，不能被观测 Hook 或降级回复吞掉。"""


class RunBusyError(CheckpointError):
    """另一个执行器仍持有该轮次。"""


class RequestConflictError(CheckpointError):
    """客户端重复使用同一请求号提交不同内容。"""


class CheckpointStore:
    def __init__(self, db_path: Path = db.DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        try:
            with db.get_connection(db_path) as conn:
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS agent_runs (
                        run_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        model TEXT NOT NULL,
                        user_input TEXT NOT NULL,
                        max_steps INTEGER NOT NULL,
                        stage TEXT NOT NULL,
                        step INTEGER NOT NULL DEFAULT 0,
                        revision INTEGER NOT NULL DEFAULT 0,
                        payload_json TEXT NOT NULL,
                        lease_owner TEXT,
                        lease_until REAL NOT NULL DEFAULT 0,
                        delivered INTEGER NOT NULL DEFAULT 0,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_agent_runs_pending
                    ON agent_runs (delivered, created_at);
                """)
        except Exception as exc:
            raise CheckpointError("无法初始化执行检查点") from exc

    def open(self, *, user_id: str, session_id: str, model: str,
             user_input: str, max_steps: int, payload: dict[str, Any],
             run_id: str | None = None, resume: bool = False) -> dict[str, Any]:
        rid = run_id or uuid.uuid4().hex
        try:
            with db.get_connection(self.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM agent_runs WHERE run_id = ?", (rid,)).fetchone()
                if row is not None:
                    if row["user_id"] != user_id or row["session_id"] != session_id:
                        raise CheckpointError("执行不存在或不属于当前会话")
                    if not resume and row["user_input"] != user_input:
                        raise RequestConflictError("同一请求编号不能用于不同消息")
                    return self._decode(row)
                if resume:
                    raise CheckpointError("未找到待恢复执行")
                now = time.time()
                conn.execute("""INSERT INTO agent_runs
                    (run_id,user_id,session_id,model,user_input,max_steps,stage,payload_json,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,'CREATED',?,?,?)""",
                    (rid, user_id, session_id, model, user_input, max_steps,
                     json.dumps({"schema_version": 1, **payload}, ensure_ascii=False), now, now))
                return self._decode(conn.execute("SELECT * FROM agent_runs WHERE run_id=?", (rid,)).fetchone())
        except CheckpointError:
            raise
        except Exception as exc:
            raise CheckpointError("无法创建或加载执行检查点") from exc

    @staticmethod
    def _decode(row: Any) -> dict[str, Any]:
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        if result["payload"].get("schema_version") != 1:
            raise CheckpointError("不支持的检查点版本")
        return result

    def load(self, run_id: str, user_id: str, session_id: str) -> dict[str, Any]:
        with db.get_connection(self.db_path) as conn:
            row = conn.execute("SELECT * FROM agent_runs WHERE run_id=? AND user_id=? AND session_id=?",
                               (run_id, user_id, session_id)).fetchone()
        if row is None:
            raise CheckpointError("执行不存在或不属于当前会话")
        return self._decode(row)

    def claim(self, run: dict[str, Any], owner: str, lease_seconds: float) -> None:
        with db.get_connection(self.db_path) as conn:
            now = time.time()
            updated = conn.execute("""UPDATE agent_runs SET lease_owner=?,lease_until=?
                WHERE run_id=? AND user_id=? AND revision=?
                AND (lease_owner IS NULL OR lease_until < ? OR lease_owner=?)""",
                (owner, now + lease_seconds, run["run_id"], run["user_id"], run["revision"], now, owner)).rowcount
        if updated != 1:
            raise RunBusyError("该轮执行正在处理中，请稍后查询")

    def renew(self, run_id: str, owner: str, lease_seconds: float) -> bool:
        with db.get_connection(self.db_path) as conn:
            return conn.execute("UPDATE agent_runs SET lease_until=? WHERE run_id=? AND lease_owner=?",
                                (time.time() + lease_seconds, run_id, owner)).rowcount == 1

    def save(self, run: dict[str, Any], owner: str, stage: str, step: int,
             payload: dict[str, Any]) -> dict[str, Any]:
        try:
            encoded = json.dumps({"schema_version": 1, **payload}, ensure_ascii=False, allow_nan=False)
            with db.get_connection(self.db_path) as conn:
                changed = conn.execute("""UPDATE agent_runs
                    SET stage=?,step=?,payload_json=?,revision=revision+1,updated_at=?
                    WHERE run_id=? AND user_id=? AND lease_owner=? AND revision=?""",
                    (stage, step, encoded, time.time(), run["run_id"], run["user_id"], owner, run["revision"])).rowcount
                if changed != 1:
                    raise CheckpointError("执行检查点已被其他执行器更新，当前执行暂停")
            return {**run, "stage": stage, "step": step, "payload": json.loads(encoded),
                    "revision": run["revision"] + 1}
        except CheckpointError:
            raise
        except Exception as exc:
            raise CheckpointError("检查点保存失败，执行已暂停") from exc

    def release(self, run_id: str, owner: str) -> None:
        with db.get_connection(self.db_path) as conn:
            conn.execute("UPDATE agent_runs SET lease_owner=NULL,lease_until=0 WHERE run_id=? AND lease_owner=?",
                         (run_id, owner))

    def pending(self, user_id: str | None = None, session_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM agent_runs WHERE delivered=0 AND stage != 'CANCELLED'"
        args: list[Any] = []
        if user_id is not None:
            sql += " AND user_id=?"
            args.append(user_id)
        if session_id is not None:
            sql += " AND session_id=?"
            args.append(session_id)
        with db.get_connection(self.db_path) as conn:
            return [self._decode(r) for r in conn.execute(sql + " ORDER BY created_at", args)]
