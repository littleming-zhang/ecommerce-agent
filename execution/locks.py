"""跨进程用户锁；进程内可重入，Redis 租约由后台续期。"""
import threading
from redis.exceptions import LockError, RedisError
from agent.checkpoint import CheckpointError, RunBusyError


class UserLock:
    def __init__(self, connection, key):
        self.local = threading.RLock()
        self.depth = threading.local()
        self.remote = connection.lock(key, timeout=30, blocking_timeout=2, thread_local=False)
        self.stop = threading.Event()
        self.lost = threading.Event()

    def check(self):
        if self.lost.is_set() or not self.remote.owned():
            raise CheckpointError('会话执行租约已丢失，任务已暂停')

    def __enter__(self):
        self.local.acquire()
        try:
            depth = getattr(self.depth, 'value', 0)
            if depth == 0:
                if not self.remote.acquire():
                    raise RunBusyError('当前会话正在处理中，请稍后重试')
                self.stop.clear()
                self.lost.clear()
                def renew():
                    while not self.stop.wait(8):
                        try:
                            self.remote.extend(30, replace_ttl=True)
                        except (LockError, RedisError):
                            self.lost.set()
                            return
                self.thread = threading.Thread(target=renew, daemon=True)
                self.thread.start()
            self.check()
            self.depth.value = depth+1
            return self
        except BaseException:
            self.local.release()
            raise

    def __exit__(self, *_):
        self.depth.value -= 1
        try:
            if self.depth.value == 0:
                self.stop.set()
                self.thread.join(timeout=1)
                try:
                    self.remote.release()
                except (LockError, RedisError):
                    pass
        finally:
            self.local.release()


class UserLocks:
    def __init__(self, connection, namespace):
        self.connection, self.namespace = connection, namespace
        self.items = {}
        self.guard = threading.Lock()

    def __call__(self, user_id):
        with self.guard:
            if user_id not in self.items:
                self.items[user_id] = UserLock(self.connection, f'{self.namespace}:user:{user_id}')
            return self.items[user_id]


class CancelSignal:
    def __init__(self, connection, key, lease, store, task_id):
        self.connection, self.key, self.lease = connection, key, lease
        self.store, self.task_id = store, task_id

    def is_set(self):
        self.lease.check()
        return self.store.cancellation_requested(self.task_id) or bool(self.connection.get(self.key))
