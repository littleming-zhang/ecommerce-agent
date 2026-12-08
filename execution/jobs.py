"""RQ 的可导入任务入口。入参仅为持久任务引用，模型客户端在 Worker 内创建。"""
from pathlib import Path

from rq import get_current_job
from agent.checkpoint import CheckpointStore, CheckpointError
from agent.llm import create_llm_client
from agent.loop import TurnCancelledError
from agent.disclosure import public_payload
from application.chat import ChatService
from execution.events import TaskEvents
from execution.locks import UserLocks, CancelSignal
from execution.store import TaskStore, TERMINAL


def execute_task(db_path: str, task_id: str):
    store = TaskStore(Path(db_path))
    row = store.get(task_id)
    job = get_current_job()
    if row is None or row['state'] in TERMINAL or job.id != f"{task_id}-{row['generation']}":
        return
    connection = job.connection
    locks = UserLocks(connection, job.origin)
    events = TaskEvents(connection, job.origin)
    service = None
    with locks(row['user_id']) as lease:
        try:
            saved = CheckpointStore(Path(db_path)).load(row['run_id'], row['user_id'], f"user-{row['user_id']}")
        except CheckpointError:
            saved = None
        completed = bool(saved and saved['stage'] == 'COMPLETED')
        task = store.start(task_id, count_attempt=not completed)
        if task is None:
            return
        try:
            # 已完成结果的补发不依赖模型凭据或模型服务可用。
            client, model = (None, saved['model']) if completed else create_llm_client()
            service = ChatService(client, model, db_path=Path(db_path), enable_graceful_degradation=True,
                                  user_lock_factory=locks, reload_context=True)
            cancel = CancelSignal(connection, f'{job.origin}:cancel:{task_id}', lease, store, task_id)
            events.emit(task_id, 'status', {'text': '客服正在处理您的咨询…'})
            result = service.chat_stream(task['user_id'], task['message'],
                lambda name, data: events.emit(task_id, name, data), request_id=task['request_id'], cancel_signal=cancel)
            # 最终公开回执在结束 RQ job 前提交；发送失败可从持久结果恢复。
            store.finish(task_id, 'SUCCEEDED', result=public_payload(result))
        except TurnCancelledError:
            store.finish(task_id, 'CANCELLED')
        except BaseException:
            store.finish(task_id, 'RETRYING', error='处理已中断，正在核验原请求结果')
            raise
        finally:
            if service is not None:
                service.close()
