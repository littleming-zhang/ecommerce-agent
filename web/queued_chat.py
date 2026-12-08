"""HTTP 聊天与持久任务的薄适配，不包含模型执行和调度规则。"""
from application.chat import ChatService, MAX_MESSAGE_LENGTH
from agent.checkpoint import CheckpointError


class QueuedChat:
    def __init__(self, tasks):
        self.tasks = tasks

    def submit(self, user_id, payload):
        message = payload.get('message')
        if not isinstance(message, str) or not message.strip() or len(message.strip()) > MAX_MESSAGE_LENGTH:
            raise ValueError('请输入 1～4000 字的咨询内容')
        run_id = ChatService._request_run_id(user_id, payload.get('request_id'))
        request_id = run_id.rsplit(':', 1)[-1]
        return self.tasks.submit(user_id, request_id, message.strip(), bool(payload.get('supersede', False)))

    def status(self, task):
        state = task['state']
        reply = (task['result'] or {}).get('reply', '')
        stage = {'SUCCEEDED': 'COMPLETED'}.get(state, state)
        delivered = state == 'SUCCEEDED'
        # 原任务被后续恢复完成时，以已提交检查点为准核验原结果。
        if state in ('FAILED', 'RETRYING'):
            try:
                run = self.tasks.checkpoints.load(task['run_id'], task['user_id'], f"user-{task['user_id']}")
                if run['stage'] == 'COMPLETED' and run['delivered']:
                    stage, delivered, reply = 'COMPLETED', True, run['payload'].get('final_reply', '')
            except CheckpointError:
                pass
        return {'task_id': task['task_id'], 'state': state, 'stage': stage, 'delivered': delivered,
                'reply': reply, 'error': task['error']}
