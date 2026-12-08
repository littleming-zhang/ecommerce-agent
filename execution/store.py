"""持久任务与待投递记录。SQLite 是接收事实，RQ 是可重建的执行队列。"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from agent.checkpoint import RequestConflictError
from backend import db
from execution.config import QueueConfig

TERMINAL = frozenset({'SUCCEEDED', 'FAILED', 'CANCELLED', 'EXPIRED'})


class QueueFullError(RuntimeError):
    def __init__(self, message='当前咨询较多，请稍后重试', *, per_user=False):
        self.per_user = per_user
        super().__init__(message)


class TaskStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        with db.get_connection(self.path) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS agent_tasks (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL UNIQUE,
                    user_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    run_id TEXT NOT NULL UNIQUE,
                    message TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'QUEUED',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    start_before REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    dispatched_at REAL,
                    generation INTEGER NOT NULL DEFAULT 0,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    result_json TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    UNIQUE(user_id,request_id)
                );
                CREATE INDEX IF NOT EXISTS idx_task_user_state ON agent_tasks(user_id,state,sequence);
            """)
            db.ensure_columns(conn, 'agent_tasks', {'cancel_requested': 'INTEGER NOT NULL DEFAULT 0', 'generation': 'INTEGER NOT NULL DEFAULT 0'})

    @staticmethod
    def _decode(row):
        if row is None:
            return None
        result = dict(row)
        result['result'] = json.loads(result.pop('result_json') or 'null')
        return result

    def get(self, task_id: str, user_id: str | None = None):
        with db.get_connection(self.path) as conn:
            row = conn.execute('SELECT * FROM agent_tasks WHERE task_id=?'+(' AND user_id=?' if user_id else ''),
                               (task_id, user_id) if user_id else (task_id,)).fetchone()
            return self._decode(row)

    def by_request(self, user_id: str, request_id: str):
        with db.get_connection(self.path) as conn:
            return self._decode(conn.execute('SELECT * FROM agent_tasks WHERE user_id=? AND request_id=?',
                                            (user_id, request_id)).fetchone())

    def submit(self, user_id: str, request_id: str, message: str, cfg: QueueConfig, supersede=False):
        now = time.time()
        run_id = f'web:{user_id}:{request_id}'
        task_id = hashlib.sha256(f'{cfg.queue_name}:{run_id}'.encode()).hexdigest()
        with db.get_connection(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            existing = conn.execute('SELECT * FROM agent_tasks WHERE user_id=? AND request_id=?', (user_id, request_id)).fetchone()
            if existing:
                if existing['message'] != message:
                    raise RequestConflictError('同一请求编号不能用于不同消息')
                return self._decode(existing), False, []
            # 等待超时不影响已经运行过的恢复任务。
            conn.execute("UPDATE agent_tasks SET state='EXPIRED',updated_at=?,error='排队等待超时，请重新提交' "
                         "WHERE state='QUEUED' AND attempts=0 AND start_before<=?", (now, now))
            running = []
            if supersede:
                conn.execute("UPDATE agent_tasks SET state='CANCELLED',updated_at=? WHERE user_id=? AND state='QUEUED' AND attempts=0", (now, user_id))
                running = [r[0] for r in conn.execute("SELECT task_id FROM agent_tasks WHERE user_id=? AND state IN ('RUNNING','RETRYING')", (user_id,))]
                conn.execute("UPDATE agent_tasks SET cancel_requested=1 WHERE user_id=? AND state IN ('RUNNING','RETRYING')", (user_id,))
            active = "state IN ('QUEUED','RUNNING','RETRYING')"
            count = conn.execute(f'SELECT COUNT(*) FROM agent_tasks WHERE {active}').fetchone()[0]
            mine = conn.execute(f'SELECT COUNT(*) FROM agent_tasks WHERE {active} AND user_id=?', (user_id,)).fetchone()[0]
            if mine >= cfg.per_user_capacity:
                raise QueueFullError('您的上一条咨询仍在处理，请稍后再试', per_user=True)
            if count >= cfg.capacity:
                raise QueueFullError()
            conn.execute('''INSERT INTO agent_tasks
                (task_id,user_id,request_id,run_id,message,created_at,start_before,updated_at)
                VALUES (?,?,?,?,?,?,?,?)''', (task_id, user_id, request_id, run_id, message, now, now+cfg.queue_wait_seconds, now))
            return self._decode(conn.execute('SELECT * FROM agent_tasks WHERE task_id=?', (task_id,)).fetchone()), True, running

    def heads(self):
        """每位买家只投递最早未完成任务，后续任务不占 Worker 等锁。"""
        with db.get_connection(self.path) as conn:
            rows = conn.execute("""SELECT t.* FROM agent_tasks t
                WHERE t.state IN ('QUEUED','RUNNING','RETRYING') AND NOT EXISTS (
                    SELECT 1 FROM agent_tasks p WHERE p.user_id=t.user_id AND p.sequence<t.sequence
                    AND p.state IN ('QUEUED','RUNNING','RETRYING')) ORDER BY t.sequence""").fetchall()
            return [self._decode(r) for r in rows]

    def dispatched(self, task_id):
        with db.get_connection(self.path) as conn:
            conn.execute('UPDATE agent_tasks SET dispatched_at=? WHERE task_id=?', (time.time(), task_id))

    def redispatch(self, task_id):
        with db.get_connection(self.path) as conn:
            conn.execute("UPDATE agent_tasks SET generation=generation+1,dispatched_at=NULL,state='RETRYING',updated_at=? WHERE task_id=?",
                         (time.time(), task_id))
        return self.get(task_id)

    def start(self, task_id, *, count_attempt=True):
        with db.get_connection(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM agent_tasks WHERE task_id=?', (task_id,)).fetchone()
            if row is None or row['state'] in TERMINAL:
                return None
            if row['attempts'] == 0 and row['start_before'] <= time.time():
                conn.execute("UPDATE agent_tasks SET state='EXPIRED',error='排队等待超时，请重新提交' WHERE task_id=?", (task_id,))
                return None
            earlier = conn.execute("SELECT 1 FROM agent_tasks WHERE user_id=? AND sequence<? AND state IN ('QUEUED','RUNNING','RETRYING')",
                                   (row['user_id'], row['sequence'])).fetchone()
            if earlier:
                raise RuntimeError('前一条会话任务尚未完成')
            conn.execute("UPDATE agent_tasks SET state='RUNNING',attempts=attempts+?,updated_at=? WHERE task_id=?", (int(count_attempt), time.time(), task_id))
        return self.get(task_id)

    def finish(self, task_id, state, *, result=None, error=''):
        with db.get_connection(self.path) as conn:
            conn.execute('UPDATE agent_tasks SET state=?,result_json=?,error=?,updated_at=? WHERE task_id=?',
                         (state, json.dumps(result, ensure_ascii=False) if result is not None else '', error, time.time(), task_id))

    def stats(self):
        with db.get_connection(self.path) as conn:
            return {r['state']: r['n'] for r in conn.execute('SELECT state,COUNT(*) n FROM agent_tasks GROUP BY state')}

    def cancellation_requested(self, task_id):
        with db.get_connection(self.path) as conn:
            row = conn.execute('SELECT cancel_requested FROM agent_tasks WHERE task_id=?', (task_id,)).fetchone()
            return bool(row and row['cancel_requested'])
