"""可选真实 Redis + RQ 子进程集成测试；设置 RQ_INTEGRATION_REDIS_URL 后运行。"""
import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

from redis import Redis
from rq.job import Job
from rq.serializers import JSONSerializer

from auth_helpers import make_auth_service, login_browser
from backend import db, config
from execution.config import QueueConfig
from execution.service import QueueService, QueueUnavailable, job_id
from execution.store import QueueFullError
from web.server import ChatService, create_server

URL = os.getenv('RQ_INTEGRATION_REDIS_URL')


@unittest.skipUnless(URL, '设置 RQ_INTEGRATION_REDIS_URL 以运行真实队列集成测试')
class TestRQIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)/'rq.db'
        db.init_db(self.path)
        self.namespace = 'ecommerce-test-'+uuid.uuid4().hex
        self.cfg = QueueConfig(redis_url=URL, queue_name=self.namespace, capacity=4,
                               queue_wait_seconds=40, retry_intervals=(0,0))
        self.tasks = QueueService(self.path, self.cfg)
        self.workers = []
        with db.get_connection(self.path) as conn:
            conn.execute('CREATE TABLE mock_model_calls(id INTEGER PRIMARY KEY, message TEXT, request_json TEXT, started REAL, finished REAL)')

    def tearDown(self):
        self.tasks.close()
        for process, _ in self.workers:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=5)
        with db.get_connection(self.path) as conn:
            rows = list(conn.execute('SELECT task_id,generation FROM agent_tasks'))
        ids = {f'{task_id}-{i}' for task_id, generation in rows for i in range(generation+1)}
        ids.update(self.tasks.queue.job_ids)
        for reference in ids:
            try:
                Job.fetch(reference, connection=self.tasks.connection, serializer=JSONSerializer).delete()
            except Exception:
                pass
        keys = list(self.tasks.connection.scan_iter(f'*{self.namespace}*'))
        if keys:
            self.tasks.connection.delete(*keys)
        self.tasks.connection.srem('rq:queues', self.tasks.queue.key)
        self.tmp.cleanup()

    def worker(self, *extra):
        name = self.namespace+'-'+str(len(self.workers))
        command = [sys.executable, '-u', str(Path(__file__).with_name('rq_worker_fixture.py')),
                   '--db', str(self.path), '--queue', self.namespace, '--redis', URL, '--name', name, *extra]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        self.workers.append((process, name))
        return process

    def finished(self, process, expected=0):
        output, _ = process.communicate(timeout=25)
        self.assertEqual(process.returncode, expected, output.decode(errors='replace'))

    def calls(self):
        with db.get_connection(self.path) as conn:
            return [dict(r) for r in conn.execute('SELECT * FROM mock_model_calls ORDER BY id')]

    def test_real_worker_result_replay_and_missing_stream_fallback(self):
        first = self.tasks.submit('U001', 'same-request', '第一条咨询')
        self.tasks.submit('U001', 'same-request', '第一条咨询')
        self.assertEqual(self.tasks.queue.count, 1)
        self.finished(self.worker())
        row = self.tasks.store.get(first['task_id'])
        self.assertEqual(row['state'], 'SUCCEEDED')
        self.assertIn('第一条咨询', row['result']['reply'])
        self.tasks.connection.delete(self.tasks.events.key(first['task_id']))
        self.assertEqual(self.tasks.wait(first['task_id'], 'U001'), row['result'])
        self.tasks.submit('U001', 'same-request', '第一条咨询')
        self.assertEqual(len(self.calls()), 1)
        self.assertIsNone(self.tasks.store.get(first['task_id'], 'U002'))

    def test_two_worker_processes_execute_different_buyers_concurrently(self):
        a = self.tasks.submit('U001', 'a', '并发咨询A')
        b = self.tasks.submit('U002', 'b', '并发咨询B')
        one, two = self.worker('--barrier','2'), self.worker('--barrier','2')
        self.finished(one)
        self.finished(two)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertLess(max(c['started'] for c in calls), min(c['finished'] for c in calls))
        self.assertTrue(all(self.tasks.store.get(r['task_id'])['state']=='SUCCEEDED' for r in (a,b)))

    def test_same_buyer_runs_in_order_and_next_task_loads_persisted_context(self):
        a = self.tasks.submit('U001', 'a', '请记住第一件事')
        b = self.tasks.submit('U001', 'b', '再处理第二件事')
        self.assertEqual(self.tasks.queue.count, 1)
        self.tasks.start()
        one, two = self.worker('--linger','3'), self.worker('--linger','3')
        self.finished(one)
        self.finished(two)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertGreaterEqual(calls[1]['started'], calls[0]['finished'])
        self.assertIn('已收到：请记住第一件事', calls[1]['request_json'])
        self.assertEqual(self.tasks.store.get(b['task_id'])['state'], 'SUCCEEDED')

    def test_sql_outbox_rebuilds_missing_redis_job_without_changing_run_id(self):
        first = self.tasks.submit('U001', 'accepted', '已持久接收的咨询')
        Job.fetch(job_id(first), connection=self.tasks.connection, serializer=JSONSerializer).delete()
        restarted = QueueService(self.path, self.cfg)
        restarted.dispatch()
        self.assertEqual(restarted.queue.count, 1)
        self.finished(self.worker())
        self.assertEqual(restarted.store.get(first['task_id'])['run_id'], first['run_id'])
        self.assertEqual(restarted.store.get(first['task_id'])['state'], 'SUCCEEDED')
        restarted.close()

    def test_refund_survives_worker_exit_before_after_tool_checkpoint(self):
        config.update_policy_config(db_path=self.path, auto_refund_limit=100)
        task = self.tasks.submit('U002', 'refund-crash', 'REFUND_TEST 请退 ORD-1006')
        crashed = self.worker('--crash-after-tool')
        self.finished(crashed, expected=73)
        self.tasks.submit('U002', 'after-crash', '先核验刚才的退款', supersede=True)
        with db.get_connection(self.path) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM financial_ledger').fetchone()[0], 1)
            run = conn.execute('SELECT stage FROM agent_runs WHERE run_id=?', (task['run_id'],)).fetchone()
            self.assertEqual(run['stage'], 'BEFORE_TOOL')
            # 推进故障进程持有的租约过期，避免真实等待生产的 30/60 秒 TTL。
            conn.execute('UPDATE agent_runs SET lease_until=0 WHERE run_id=?', (task['run_id'],))
        self.tasks.connection.delete(f'rq:worker:{self.workers[-1][1]}', f'{self.namespace}:user:U002')
        self.tasks.dispatch()
        self.assertEqual(self.tasks.store.get(task['task_id'])['generation'], 1)
        self.finished(self.worker())
        self.assertEqual(self.tasks.store.get(task['task_id'])['state'], 'SUCCEEDED')
        with db.get_connection(self.path) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM financial_ledger').fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT status FROM orders WHERE order_id='ORD-1006'").fetchone()[0], '已退款')

    def test_bounded_capacity_and_redis_outage_do_not_run_inline(self):
        self.tasks.submit('U001','a','a')
        self.tasks.submit('U001','b','b')
        with self.assertRaises(QueueFullError):
            self.tasks.submit('U001','c','c')
        self.tasks.submit('U002','a','a')
        self.tasks.submit('U002','b','b')
        with self.assertRaises(QueueFullError):
            self.tasks.submit('U003','a','a')
        with patch.object(self.tasks, 'ready', return_value=False):
            with self.assertRaises(QueueUnavailable):
                self.tasks.submit('U004','outage','不得直接调用模型')
        self.assertEqual(self.calls(), [])

    def test_authenticated_http_acceptance_status_sse_and_task_ownership(self):
        service = ChatService(None, 'not-used-in-gateway', db_path=self.path)
        server = create_server(service, port=0, auth_service=make_auth_service(self.path), queue_service=self.tasks)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f'http://127.0.0.1:{server.server_port}'
        buyer, other = login_browser(base), login_browser(base,'U002')
        def api(path, body=None, browser=buyer):
            req = Request(base+path, data=json.dumps(body).encode() if body is not None else None,
                headers={'Content-Type':'application/json','X-CSRF-Token':browser.csrf_token})
            try:
                response = browser.open(req, timeout=15)
            except HTTPError as exc:
                response = exc
            with response:
                return response.status, json.load(response)
        try:
            status, accepted = api('/api/chat/tasks', {'message':'HTTP 排队咨询', 'request_id':'http-one', 'user_id':'U002'})
            self.assertEqual(status, 202)
            task_id = accepted['task_id']
            self.assertEqual(api('/api/tasks/'+task_id, browser=other)[0], 404)
            self.finished(self.worker())
            self.assertEqual(api('/api/runs/status?request_id=http-one')[1]['stage'], 'COMPLETED')
            req=Request(base+'/api/chat/stream', data=json.dumps({'message':'HTTP 排队咨询','request_id':'http-one'}).encode(),
                headers={'Content-Type':'application/json','X-CSRF-Token':buyer.csrf_token})
            with buyer.open(req, timeout=15) as response:
                stream=response.read().decode()
            self.assertIn('event: done', stream)
            self.assertIn('HTTP 排队咨询', stream)
            self.assertEqual(len(self.calls()), 1)
        finally:
            self.tasks.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            service.close()

    def test_completed_checkpoint_is_finalized_after_result_write_failure(self):
        task = self.tasks.submit('U001','finalize','只执行一次模型')
        self.finished(self.worker())
        # 模拟检查点和聊天已经提交，但任务结果记录尚未提交的故障窗口。
        self.tasks.store.finish(task['task_id'], 'RETRYING')
        with db.get_connection(self.path) as conn:
            conn.execute('UPDATE agent_tasks SET attempts=3 WHERE task_id=?', (task['task_id'],))
        self.tasks.dispatch()
        self.finished(self.worker('--fail-initialize'))
        self.assertEqual(self.tasks.store.get(task['task_id'])['state'], 'SUCCEEDED')
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.tasks.store.get(task['task_id'])['attempts'], 3)

    def test_lost_user_lease_stops_work_and_reset_requires_no_active_tasks(self):
        from agent.checkpoint import CheckpointError, RunBusyError
        with self.tasks.user_locks('U001') as lease:
            self.tasks.connection.delete(f'{self.namespace}:user:U001')
            with self.assertRaises(CheckpointError):
                lease.check()
        task = self.tasks.submit('U001','active','不允许重置')
        with self.assertRaises(RunBusyError):
            self.tasks.reset_business(lambda: self.fail('不能进入重置回调'))
        self.tasks.store.finish(task['task_id'], 'CANCELLED')
        self.tasks.reset_business(lambda: db.init_db(self.path, reset=True))
        self.assertEqual(self.tasks.store.stats(), {})

    def test_native_scheduled_retries_are_bounded_and_keep_errors_private(self):
        from dataclasses import replace
        self.tasks.config = replace(self.cfg, retry_intervals=(1,1))
        task = self.tasks.submit('U001','bounded-retry','初始化失败也不能无限重试')
        self.finished(self.worker('--scheduler','--linger','5','--fail-initialize'))
        self.tasks.dispatch()
        row = self.tasks.store.get(task['task_id'])
        self.assertEqual(row['attempts'], 3)
        self.assertEqual(row['state'], 'FAILED')
        events = list(self.tasks.watch(task['task_id'], 'U001'))
        self.assertNotIn('PRIVATE_TEST_INIT_FAILURE', json.dumps(events))
        self.assertEqual(self.calls(), [])

    def test_same_request_in_separate_queue_namespaces_does_not_collide(self):
        from dataclasses import replace
        other_path = self.path.with_name('other-app.db')
        db.init_db(other_path)
        other = QueueService(other_path, replace(self.cfg, queue_name=self.namespace+'-other'))
        try:
            first = self.tasks.submit('U001','same-id','同编号咨询')
            second = other.submit('U001','same-id','同编号咨询')
            self.assertNotEqual(first['task_id'], second['task_id'])
            self.assertEqual(self.tasks.queue.count, 1)
            self.assertEqual(other.queue.count, 1)
            job = Job.fetch(job_id(second), connection=other.connection, serializer=JSONSerializer)
            self.assertEqual(job.args[0], str(other_path.resolve()))
            job.delete()
        finally:
            other.close()


if __name__ == '__main__':
    unittest.main()
