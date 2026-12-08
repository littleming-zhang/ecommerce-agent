"""运行独立 RQ Worker。Windows 本地使用无 fork Worker 与线程计时器。"""
import argparse
import os
import subprocess
import sys
import threading
import time

from dotenv import load_dotenv
from rq import SimpleWorker, Worker
from rq.serializers import JSONSerializer
from rq.timeouts import TimerDeathPenalty
from rq.command import send_shutdown_command
from redis.exceptions import RedisError

from execution.config import QueueConfig


class WindowsWorker(SimpleWorker):
    death_penalty_class = TimerDeathPenalty

    def execute_job(self, job, queue):
        stop = threading.Event()
        def keep_alive():
            while not stop.wait(8):
                try:
                    if self.execution is not None:
                        self.maintain_heartbeats(job)
                except RedisError:
                    # 任务本身会在取消/租约检查处暂停；恢复后由持久记录核验。
                    pass
        heartbeat = threading.Thread(target=keep_alive, daemon=True)
        heartbeat.start()
        try:
            super().execute_job(job, queue)
        finally:
            stop.set()
            heartbeat.join(timeout=1)


def run_worker(*, burst=False, name=None):
    load_dotenv()
    config = QueueConfig.from_env()
    worker_class = WindowsWorker if os.name == 'nt' else Worker
    worker = worker_class([config.queue_name], connection=config.connection(), serializer=JSONSerializer, name=name)
    return worker.work(burst=burst, with_scheduler=True)


def main():
    parser = argparse.ArgumentParser(description='客服 RQ Worker；每个进程同时处理一条任务')
    parser.add_argument('--workers', type=int, default=1)
    parser.add_argument('--burst', action='store_true')
    parser.add_argument('--name')
    args = parser.parse_args()
    if not 1 <= args.workers <= 32:
        parser.error('--workers 必须为 1～32')
    if args.workers == 1:
        run_worker(burst=args.burst, name=args.name)
        return
    children = []
    names = []
    try:
        for index in range(args.workers):
            name = f'ecommerce-{os.getpid()}-{index}'
            names.append(name)
            children.append(subprocess.Popen([sys.executable, '-m', 'execution.worker', '--name', name]+(['--burst'] if args.burst else [])))
        for child in children:
            child.wait()
    except KeyboardInterrupt:
        config = QueueConfig.from_env()
        for name in names:
            try:
                send_shutdown_command(config.connection(), name)
            except RedisError:
                pass
        deadline = time.monotonic()+config.job_timeout+30
        try:
            for child in children:
                child.wait(timeout=max(.1, deadline-time.monotonic()))
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            pass
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            child.wait()


if __name__ == '__main__':
    main()
