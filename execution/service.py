"""接收、投递、核验和读取任务。每位买家只向 RQ 投递队首任务。"""
from __future__ import annotations

import logging
import threading
import time
from backend import db

from redis.exceptions import RedisError
from rq import Queue, Retry
from rq.exceptions import DuplicateJobError, NoSuchJobError
from rq.job import Job, JobStatus
from rq.serializers import JSONSerializer

from agent.checkpoint import CheckpointStore
from execution.config import QueueConfig
from execution.events import TaskEvents
from execution.locks import UserLocks
from execution.store import TaskStore, TERMINAL


class QueueUnavailable(RuntimeError):
    pass


def job_id(task):
    return f"{task['task_id']}-{task['generation']}"


class QueueService:
    def __init__(self, path, config: QueueConfig | None = None, *, connection=None):
        self.config = config or QueueConfig.from_env()
        self.connection = connection or self.config.connection()
        self.store = TaskStore(path)
        self.checkpoints = CheckpointStore(path)
        self.queue = Queue(self.config.queue_name, connection=self.connection, serializer=JSONSerializer)
        self.events = TaskEvents(self.connection, self.config.queue_name, self.config.event_ttl)
        self.user_locks = UserLocks(self.connection, self.config.queue_name)
        self._stop = threading.Event()
        self._dispatch_lock = threading.Lock()
        self._thread = None

    def ready(self):
        try:
            return bool(self.connection.ping())
        except RedisError:
            return False

    def submit(self, user_id, request_id, message, supersede=False):
        # 完成请求可离线回放；Redis 失联时不将新请求静默降级为进程内执行。
        previous = self.store.by_request(user_id, request_id)
        if previous is None and not self.ready():
            raise QueueUnavailable('任务服务暂时不可用，请稍后重试')
        if previous is not None:
            task, created, cancel_ids = self.store.submit(user_id, request_id, message, self.config, supersede)
        else:
            with self.connection.lock(f'{self.config.queue_name}:admission', timeout=15, blocking_timeout=2):
                task, created, cancel_ids = self.store.submit(user_id, request_id, message, self.config, supersede)
        if created:
            for task_id in cancel_ids:
                self.connection.set(f'{self.config.queue_name}:cancel:{task_id}', '1', ex=self.config.event_ttl)
            self.events.emit(task['task_id'], 'status', {'text': '咨询已接收，正在等待客服处理…', 'task_id': task['task_id']})
        try:
            self.dispatch()
        except RedisError:
            # 接收记录已提交；下次投递继续使用同一个稳定引用。
            logging.warning('任务已持久接收，等待恢复队列连接后投递')
        return self.store.get(task['task_id'])

    def _enqueue(self, task):
        remaining = max(0, self.config.max_attempts-task['attempts']-1)
        try:
            self.queue.enqueue('execution.jobs.execute_task', str(self.store.path.resolve()), task['task_id'],
                job_id=job_id(task), unique=True, job_timeout=self.config.job_timeout,
                result_ttl=self.config.event_ttl, failure_ttl=86400,
                retry=Retry(max=remaining, interval=list(self.config.retry_intervals)) if remaining else None,
                description=f"客服任务 {task['task_id'][:12]}")
        except DuplicateJobError:
            pass
        self.store.dispatched(task['task_id'])

    def _lease_active(self, task):
        with db.get_connection(self.store.path) as conn:
            run = conn.execute('SELECT lease_owner,lease_until FROM agent_runs WHERE run_id=?', (task['run_id'],)).fetchone()
            return bool(run and run['lease_owner'] and run['lease_until'] > time.time())

    def _completed(self, task):
        with db.get_connection(self.store.path) as conn:
            row = conn.execute('SELECT stage FROM agent_runs WHERE run_id=?', (task['run_id'],)).fetchone()
            return bool(row and row['stage'] == 'COMPLETED')

    def _dispatch_one(self, task):
        if task['attempts'] == 0 and task['start_before'] <= time.time():
            self.store.finish(task['task_id'], 'EXPIRED', error='排队等待超时，请重新提交')
            return
        try:
            current = Job.fetch(job_id(task), connection=self.connection, serializer=JSONSerializer)
        except NoSuchJobError:
            if task['attempts'] >= self.config.max_attempts and not self._completed(task):
                self.store.finish(task['task_id'], 'FAILED', error='处理暂未完成，请稍后查询原请求或联系人工专员')
                return
            if not self._lease_active(task):
                self._enqueue(task)
            return
        status = current.get_status(refresh=True)
        orphan = status == JobStatus.STARTED and current.worker_name and not self.connection.exists(f'rq:worker:{current.worker_name}')
        if status in (JobStatus.FAILED, JobStatus.STOPPED, JobStatus.CANCELED, JobStatus.FINISHED) or orphan:
            fresh = self.store.get(task['task_id'])
            if fresh['state'] in TERMINAL or self._lease_active(task):
                return
            if max(fresh['attempts'], fresh['generation']+1) >= self.config.max_attempts and not self._completed(task):
                self.store.finish(task['task_id'], 'FAILED', error='处理暂未完成，请稍后查询原请求或联系人工专员')
                return
            # 新 RQ 投递编号只代表一次运输尝试；业务 run_id 始终不变。
            self._enqueue(self.store.redispatch(task['task_id']))

    def dispatch(self):
        if not self._dispatch_lock.acquire(blocking=False):
            return
        lease = self.connection.lock(f'{self.config.queue_name}:dispatch', timeout=15, blocking_timeout=0)
        acquired = False
        try:
            acquired = lease.acquire(blocking=False)
            if not acquired:
                return
            for task in self.store.heads():
                self._dispatch_one(task)
                lease.extend(15, replace_ttl=True)
        finally:
            if acquired:
                try:
                    lease.release()
                except RedisError:
                    pass
            self._dispatch_lock.release()

    def start(self):
        if self._thread is not None:
            return
        def run():
            while not self._stop.is_set():
                try:
                    self.dispatch()
                except Exception:
                    logging.exception('任务投递暂未完成，将继续核验持久记录')
                self._stop.wait(1)
        self._thread = threading.Thread(target=run, daemon=True, name='task-outbox')
        self._thread.start()

    def close(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=4)

    def reset_business(self, callback):
        from agent.checkpoint import RunBusyError
        with self.connection.lock(f'{self.config.queue_name}:admission', timeout=15, blocking_timeout=2):
            states = self.store.stats()
            if any(states.get(state, 0) for state in ('QUEUED', 'RUNNING', 'RETRYING')):
                raise RunBusyError('仍有客服任务处理中，请等待完成后再重置业务数据')
            result = callback()
            self.store = TaskStore(self.store.path)
            self.checkpoints = CheckpointStore(self.store.path)
            return result

    def watch(self, task_id, user_id):
        after = '0-0'
        while True:
            task = self.store.get(task_id, user_id)
            if task is None:
                raise ValueError('未找到当前账号下的任务')
            try:
                for after, name, data in self.events.read(task_id, after):
                    yield name, data
            except RedisError:
                # 结果事实不依赖进度流可用；等待恢复时仍可查 SQLite。
                time.sleep(.5)
            task = self.store.get(task_id, user_id)
            if task['state'] == 'SUCCEEDED':
                yield 'done', task['result']
                return
            if task['state'] == 'CANCELLED':
                yield 'cancelled', {'reason': 'superseded'}
                return
            if task['state'] in ('FAILED', 'EXPIRED'):
                yield 'error', {'error': task['error'], 'terminal': True,
                                'request_reusable': task['attempts'] > 0, 'task_id': task_id}
                return
            if self._stop.is_set():
                yield 'error', {'error': '网关维护中，任务仍会继续处理，请重连查询'}
                return
            yield 'ping', {}

    def wait(self, task_id, user_id):
        for name, data in self.watch(task_id, user_id):
            if name == 'done':
                return data
            if name in ('error', 'cancelled'):
                raise QueueUnavailable(data.get('error', '任务已取消'))
