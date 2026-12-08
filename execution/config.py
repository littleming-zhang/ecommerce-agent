"""队列配置与 Redis 连接。配置由服务端加载，不接受买家请求覆盖。"""
from dataclasses import dataclass
import os

from redis import Redis


@dataclass(frozen=True)
class QueueConfig:
    redis_url: str = 'redis://127.0.0.1:6379/0'
    queue_name: str = 'ecommerce-agent'
    capacity: int = 32
    per_user_capacity: int = 2
    queue_wait_seconds: float = 60
    job_timeout: int = 180
    max_attempts: int = 3
    retry_intervals: tuple[int, ...] = (65, 120)
    event_ttl: int = 3600

    def __post_init__(self):
        if min(self.capacity, self.per_user_capacity, self.job_timeout, self.max_attempts, self.event_ttl) < 1:
            raise ValueError('队列容量、任务时限和重试次数必须为正数')
        if self.queue_wait_seconds <= 0 or not self.queue_name:
            raise ValueError('队列名称和等待时限无效')

    @classmethod
    def from_env(cls):
        return cls(redis_url=os.getenv('REDIS_URL', cls.redis_url),
                   queue_name=os.getenv('RQ_QUEUE_NAME', cls.queue_name),
                   capacity=int(os.getenv('RQ_TASK_CAPACITY', '32')),
                   per_user_capacity=int(os.getenv('RQ_USER_CAPACITY', '2')),
                   queue_wait_seconds=float(os.getenv('RQ_QUEUE_WAIT_SECONDS', '60')),
                   job_timeout=int(os.getenv('RQ_JOB_TIMEOUT', '180')))

    def connection(self):
        return Redis.from_url(self.redis_url, socket_connect_timeout=2, socket_timeout=3,
                              health_check_interval=30)
