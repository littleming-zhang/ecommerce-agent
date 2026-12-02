"""agent/profile_cron.py — 长期用户画像 2 小时定时批处理独立入口（可直接挂 crontab: 0 */2 * * *）。

用法：
  # 立即执行一次全量扫描（无新增历史的用户 0 LLM 跳过）
  D:\\Anaconda3\\python.exe -m agent.profile_cron

  # 常驻后台每 2 小时执行一次
  D:\\Anaconda3\\python.exe -m agent.profile_cron --daemon --interval-seconds 7200
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from agent.context import (
    DEFAULT_PROFILE_CRON_INTERVAL_SECONDS,
    ProfileCronScheduler,
    UserProfileWorker,
)
from agent.llm import create_llm_client
from backend import db


def main() -> None:
    parser = argparse.ArgumentParser(
        description="每 2 小时定时扫描新增归档历史并更新长期用户画像（无新历史自动跳过）"
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=db.DEFAULT_DB_PATH,
        help="SQLite 数据库路径（默认 data/ecommerce.db）",
    )
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="以守护进程模式持续运行（否则执行一次批处理后退出）",
    )
    parser.add_argument(
        "--interval-seconds",
        type=int,
        default=DEFAULT_PROFILE_CRON_INTERVAL_SECONDS,
        help="定时运行间隔秒数（默认 7200 秒 = 2 小时）",
    )
    args = parser.parse_args()

    db.init_db(db_path=args.db)
    client, model = create_llm_client()
    worker = UserProfileWorker(client=client, model=model, db_path=args.db)

    if not args.daemon:
        report = worker.run_cron_batch()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    scheduler = ProfileCronScheduler(worker, interval_seconds=args.interval_seconds)
    scheduler.start()
    print(
        f"长期用户画像 Cron 调度器已启动（间隔 {args.interval_seconds}s / 0 */2 * * *），按 Ctrl+C 停止。"
    )
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n正在停止画像 Cron 调度器...")
    finally:
        scheduler.stop()


if __name__ == "__main__":
    main()
