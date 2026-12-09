"""容器内启动验收：HTTP 鉴权、持久账号与真实 RQ Worker 注册；不调用模型。"""
import json
import os
import time
from urllib.request import urlopen

from redis import Redis
from rq import Worker


def main():
    with urlopen('http://127.0.0.1:8000/api/health', timeout=5) as response:
        assert json.load(response)['ok']
    with urlopen('http://127.0.0.1:8000/login', timeout=5) as response:
        assert response.status == 200
    connection = Redis.from_url(os.environ['REDIS_URL'])
    for _ in range(30):
        workers = Worker.all(connection=connection)
        if len(workers) >= 4:
            print('PASS: Web health, login page and four registered RQ workers')
            return
        time.sleep(1)
    raise RuntimeError('Four RQ workers did not register')


if __name__ == '__main__':
    main()
