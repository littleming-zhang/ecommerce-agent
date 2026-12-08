"""无需 Redis 的持久接收、容量和顺序测试。"""
import concurrent.futures
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.checkpoint import RequestConflictError
from backend import db
from execution.config import QueueConfig
from execution.store import TaskStore, QueueFullError


class TestTaskStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)/'tasks.db'
        db.init_db(self.path)
        self.store = TaskStore(self.path)
        self.cfg = QueueConfig(capacity=4, per_user_capacity=2)

    def tearDown(self):
        self.tmp.cleanup()

    def submit(self, user='U001', request='one', message='咨询', **kw):
        return self.store.submit(user, request, message, self.cfg, **kw)

    def test_request_replay_conflict_and_actor_scope(self):
        first, created, _ = self.submit()
        self.assertTrue(created)
        same, created, _ = self.submit()
        self.assertFalse(created)
        self.assertEqual(first['task_id'], same['task_id'])
        with self.assertRaises(RequestConflictError):
            self.submit(message='改成另一条消息')
        self.assertIsNone(self.store.get(first['task_id'], 'U002'))
        other, _, _ = self.submit(user='U002')
        self.assertNotEqual(first['run_id'], other['run_id'])

    def test_concurrent_duplicate_admission_creates_one_task(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.submit(), range(8)))
        self.assertEqual(sum(r[1] for r in results), 1)
        self.assertEqual(self.store.stats(), {'QUEUED': 1})

    def test_capacity_check_and_insert_are_atomic(self):
        def send(i):
            try:
                self.submit(user=f'USER{i}')
                return True
            except QueueFullError:
                return False
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            accepted = list(pool.map(send, range(12)))
        self.assertEqual(sum(accepted), 4)
        self.assertEqual(self.store.stats(), {'QUEUED': 4})

    def test_per_user_waiting_does_not_hide_other_users_heads(self):
        a, _, _ = self.submit(request='a')
        b, _, _ = self.submit(request='b')
        c, _, _ = self.submit(user='U002', request='c')
        with self.assertRaises(QueueFullError) as error:
            self.submit(request='third')
        self.assertTrue(error.exception.per_user)
        self.assertEqual([r['task_id'] for r in self.store.heads()], [a['task_id'], c['task_id']])
        with self.assertRaises(RuntimeError):
            self.store.start(b['task_id'])
        self.store.finish(a['task_id'], 'SUCCEEDED', result={'reply': '完成'})
        self.assertEqual(self.store.heads()[0]['task_id'], b['task_id'])

    def test_supersede_cancels_only_unstarted_tasks(self):
        a, _, _ = self.submit(request='a')
        self.store.start(a['task_id'])
        b, _, _ = self.submit(request='b')
        c, _, cancel = self.submit(request='c', supersede=True)
        self.assertEqual(cancel, [a['task_id']])
        self.assertEqual(self.store.get(b['task_id'])['state'], 'CANCELLED')
        self.assertEqual(self.store.get(a['task_id'])['state'], 'RUNNING')
        self.assertTrue(TaskStore(self.path).cancellation_requested(a['task_id']))
        _, created, cancel = self.submit(request='c', supersede=True)
        self.assertFalse(created)
        self.assertEqual(cancel, [])
        self.assertEqual(self.store.get(c['task_id'])['state'], 'QUEUED')

    def test_queue_expiry_does_not_expire_recovery(self):
        with patch('execution.store.time.time', return_value=100):
            a, _, _ = self.submit(request='a')
            b, _, _ = self.submit(user='U002', request='b')
            self.store.start(a['task_id'])
            self.store.finish(a['task_id'], 'RETRYING')
        with patch('execution.store.time.time', return_value=200):
            self.submit(user='U003')
        self.assertEqual(self.store.get(a['task_id'])['state'], 'RETRYING')
        self.assertEqual(self.store.get(b['task_id'])['state'], 'EXPIRED')

    def test_received_record_and_final_result_survive_reopening_store(self):
        a, _, _ = self.submit()
        reopened = TaskStore(self.path)
        self.assertEqual(reopened.heads()[0]['task_id'], a['task_id'])
        self.store.finish(a['task_id'], 'SUCCEEDED', result={'reply': '原结果'})
        self.assertEqual(TaskStore(self.path).get(a['task_id'])['result']['reply'], '原结果')

    def test_concurrent_lazy_migrations_recheck_under_write_transaction(self):
        from agent import memory
        barrier = threading.Barrier(8)
        seen = set()
        guard = threading.Lock()
        original = db._table_columns
        def columns(conn, table):
            result = original(conn, table)
            if table == 'sessions' and 'disclosure_version' not in result:
                with guard:
                    first = threading.get_ident() not in seen
                    seen.add(threading.get_ident())
                if first:
                    barrier.wait(timeout=5)
            return result
        with patch('backend.db._table_columns', side_effect=columns):
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(lambda _: memory._ensure_sessions_table(self.path), range(8)))
        with db.get_connection(self.path) as conn:
            names = [r['name'] for r in conn.execute('PRAGMA table_info(sessions)')]
            self.assertEqual(names.count('disclosure_version'), 1)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM users').fetchone()[0], 4)

    def test_protocol_identifiers_keep_exact_value_while_text_is_sanitized(self):
        from agent.disclosure import public_payload, public_tool_result
        value = 'abc13812345678def'+'a'*47
        result = public_payload({'task_id': value, 'csrf_token': value, 'text': '库存120件', 'stock': 120})
        self.assertEqual(result['task_id'], value)
        self.assertEqual(result['csrf_token'], value)
        self.assertNotIn('stock', result)
        self.assertNotIn('120', result['text'])
        tool = public_tool_result('execute_refund', {'ok':True,'data':{'request_key':value,'executed':True}})
        self.assertEqual(tool['data']['request_key'], value)


if __name__ == '__main__':
    unittest.main()
