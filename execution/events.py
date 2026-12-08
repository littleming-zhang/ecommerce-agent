"""买家可见的任务进度流。最终结果另存 SQLite，Redis 断线不会抹掉已执行事实。"""
import json
import logging
from agent.disclosure import public_payload
from redis.exceptions import RedisError


class TaskEvents:
    def __init__(self, connection, namespace, ttl=3600):
        self.connection, self.namespace, self.ttl = connection, namespace, ttl

    def key(self, task_id):
        return f'{self.namespace}:events:{task_id}'

    def emit(self, task_id, name, data):
        # 仅进度旁路允许失败；检查点和业务结果的提交不通过此模块。
        try:
            pipe = self.connection.pipeline(transaction=True)
            pipe.xadd(self.key(task_id), {'event': name, 'data': json.dumps(public_payload(data), ensure_ascii=False)}, maxlen=512)
            pipe.expire(self.key(task_id), self.ttl)
            pipe.execute()
        except RedisError:
            logging.warning('任务进度暂未送达；最终状态可从持久任务记录查询')

    def read(self, task_id, after='0-0', block=500):
        result = self.connection.xread({self.key(task_id): after}, count=100, block=block)
        for _, entries in result:
            for event_id, fields in entries:
                yield event_id.decode(), fields[b'event'].decode(), json.loads(fields[b'data'])
