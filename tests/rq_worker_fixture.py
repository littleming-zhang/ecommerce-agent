"""真实 RQ 子进程测试入口；模型替身和故障注入仅存在于 tests 包。"""
import argparse
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import db
from rq import Queue
from rq.serializers import JSONSerializer
from redis import Redis
from execution.worker import WindowsWorker


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', required=True)
    parser.add_argument('--queue', required=True)
    parser.add_argument('--redis', required=True)
    parser.add_argument('--name', required=True)
    parser.add_argument('--delay', type=float, default=.25)
    parser.add_argument('--crash-after-tool', action='store_true')
    parser.add_argument('--barrier', type=int, default=0)
    parser.add_argument('--linger', type=int, default=0)
    parser.add_argument('--scheduler', action='store_true')
    parser.add_argument('--fail-initialize', action='store_true')
    args = parser.parse_args()
    path = Path(args.db)

    def create(**kwargs):
        messages = kwargs['messages']
        last_user = next(m['content'] for m in reversed(messages) if m['role']=='user')
        with db.get_connection(path) as conn:
            cursor = conn.execute('INSERT INTO mock_model_calls(message,request_json,started,finished) VALUES (?,?,?,NULL)',
                                  (last_user, json.dumps(messages, ensure_ascii=False), time.time()))
            call_id = cursor.lastrowid
        time.sleep(args.delay)
        if args.barrier:
            until = time.monotonic()+8
            while time.monotonic() < until:
                with db.get_connection(path) as conn:
                    calls = conn.execute('SELECT COUNT(*) FROM mock_model_calls').fetchone()[0]
                if calls >= args.barrier:
                    break
                time.sleep(.05)
        tool = 'REFUND_TEST' in last_user and messages[-1]['role'] != 'tool'
        text = '退款结果已确认，已为您处理。' if 'REFUND_TEST' in last_user else f'已收到：{last_user}'
        with db.get_connection(path) as conn:
            conn.execute('UPDATE mock_model_calls SET finished=? WHERE id=?', (time.time(), call_id))
        if kwargs.get('stream'):
            calls = [NS(index=0, id='refund-call', function=NS(name='execute_refund',
                arguments='{"order_id":"ORD-1006","refund_type":"return_refund","return_quantity":1}'))] if tool else None
            return iter([NS(choices=[NS(delta=NS(content='' if tool else text, tool_calls=calls))], usage=None)])
        return NS(choices=[NS(message=NS(content=text, tool_calls=[]))])

    from agent.checkpoint import CheckpointStore
    original = CheckpointStore.save
    def save(*positional, **kwargs):
        if args.crash_after_tool and len(positional)>3 and positional[3]=='AFTER_TOOL':
            os._exit(73)
        return original(*positional, **kwargs)

    connection = Redis.from_url(args.redis, socket_timeout=3)
    queue = Queue(args.queue, connection=connection, serializer=JSONSerializer)
    worker = WindowsWorker([queue], connection=connection, serializer=JSONSerializer, name=args.name)
    client = NS(chat=NS(completions=NS(create=create)))
    def factory():
        if args.fail_initialize:
            raise RuntimeError('PRIVATE_TEST_INIT_FAILURE')
        return client, 'offline'
    with patch('execution.jobs.create_llm_client', side_effect=factory), patch.object(CheckpointStore, 'save', save):
        worker.work(burst=not bool(args.linger), max_idle_time=args.linger or None,
                    with_scheduler=args.scheduler, logging_level='WARNING')


if __name__ == '__main__':
    main()
