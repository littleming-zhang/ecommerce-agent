"""单轮执行的检查点生命周期。快照失败向上抛出；租约与模型/工具调用解耦。"""

from __future__ import annotations

import copy
import logging
import threading
import uuid
from dataclasses import replace
from typing import Any

from agent.checkpoint import CheckpointError, CheckpointStore
from agent.prompts import ConversationContext
from agent.tools import ToolContext
from agent.disclosure import POLICY_VERSION


class TurnCancelledError(RuntimeError):
    """本轮流式生成在未执行实质写库前被买家新消息抢占合并（正常取消，非故障）。"""


def check_cancelled(
    cancel_event: threading.Event | None,
    executed_highlights: list[str],
) -> None:
    """若收到抢占取消信号且本轮尚未产生真实写库/审批/卡片副作用，则立刻中止生成。"""
    if cancel_event is not None and cancel_event.is_set() and not executed_highlights:
        raise TurnCancelledError("本轮已被买家新消息抢占合并")


def snapshot_context(context: ConversationContext) -> dict[str, Any]:
    return {"messages": copy.deepcopy(context.to_messages()), **{
        key: copy.deepcopy(getattr(context, key, 0)) for key in
        ("summary", "compacted_before_idx", "compaction_count", "last_prompt_tokens", "last_context_stats", "disclosure_version")}}


def restore_context(context: ConversationContext, saved: dict[str, Any]) -> None:
    context.to_messages()[:] = copy.deepcopy(saved["messages"])
    for key in ("summary", "compacted_before_idx", "compaction_count", "last_prompt_tokens", "last_context_stats"):
        if key in saved:
            setattr(context, key, copy.deepcopy(saved[key]))
    if saved.get("disclosure_version", 0) < POLICY_VERSION:
        # 旧自由文本摘要不可可靠逐字段过滤，从完整历史的公开副本重新压缩。
        context.summary, context.compacted_before_idx = "", 0
    context.disclosure_version = POLICY_VERSION


class RunRuntime:
    def __init__(self, context: ConversationContext, tool_ctx: ToolContext, model: str,
                 user_input: str, max_steps: int, run_id: str | None = None,
                 resume: bool = False, store: CheckpointStore | None = None,
                 lease_seconds: float = 60) -> None:
        self.context = context
        self.tool_ctx = tool_ctx
        self.store = store or CheckpointStore(tool_ctx.db_path)
        self.run = self.store.open(user_id=tool_ctx.user_id, session_id=tool_ctx.session_id,
                                  model=model, user_input=user_input, max_steps=max_steps,
                                  run_id=run_id, resume=resume,
                                  payload={"context": snapshot_context(context), "disclosure_version": POLICY_VERSION})
        self.initial = copy.deepcopy(self.run)
        self.base_context = copy.deepcopy(self.run["payload"].get("base_context", self.run["payload"]["context"]))
        self._seen_live = copy.deepcopy(self.run["payload"].get("seen_live", []))
        self._live_tail = copy.deepcopy(self.run["payload"].get("live_tail", []))
        self.dialogue_advanced = False
        self.input_advanced = False
        self.owner = uuid.uuid4().hex
        self.lease_seconds = lease_seconds
        self._stop = threading.Event()
        self._lost = threading.Event()
        self._heartbeat: threading.Thread | None = None

    def __enter__(self) -> RunRuntime:
        self.store.claim(self.run, self.owner, self.lease_seconds)
        if self.run["stage"] != "CREATED":
            # 用户锁只能保护当前进程。进程中断期间的人工作业/新消息也必须保留。
            live = copy.deepcopy(self.context.to_messages()[1:])
            base = self.base_context["messages"][1:]
            if not self.run["delivered"]:
                saved_messages = self.run["payload"]["context"]["messages"][1:]
                if saved_messages and live[:len(saved_messages)] == saved_messages:
                    base = saved_messages  # 调用者复用中断时的同一 context，不是新对话。
                shared = 0
                while shared < min(len(base), len(live)) and base[shared] == live[shared]:
                    shared += 1
                tail = live[shared:]
                if tail[:len(self._seen_live)] == self._seen_live:
                    self._live_tail = tail[len(self._seen_live):]
            self.dialogue_advanced = any(m.get("role") in ("user", "assistant") for m in self._live_tail)
            self.input_advanced = bool(self._live_tail)
            restore_context(self.context, self.run["payload"]["context"])
        def heartbeat() -> None:
            while not self._stop.wait(self.lease_seconds / 3):
                try:
                    if not self.store.renew(self.run["run_id"], self.owner, self.lease_seconds):
                        self._lost.set()
                        return
                except Exception:
                    self._lost.set()
                    return
        self._heartbeat = threading.Thread(target=heartbeat, daemon=True, name="agent-run-lease")
        self._heartbeat.start()
        return self

    def __exit__(self, *_args: Any) -> None:
        self._stop.set()
        if self._heartbeat:
            self._heartbeat.join(timeout=2)
        try:
            self.store.release(self.run["run_id"], self.owner)
        except Exception:
            logging.exception("执行租约释放失败，将等待租约自然过期")

    @property
    def is_new(self) -> bool:
        return self.initial["stage"] == "CREATED"

    @property
    def start_step(self) -> int:
        stage = self.initial["stage"]
        if stage == "AFTER_TOOL" and not self.pending_calls:
            return int(self.initial["step"]) + 1
        return max(1, int(self.initial["step"]))

    @property
    def pending_calls(self) -> list[dict[str, Any]]:
        saved = self.initial["payload"]
        if self.initial["stage"] in ("BEFORE_TOOL", "AFTER_TOOL"):
            return saved.get("calls", [])[saved.get("next_call_index", 0):]
        return []

    def tool_context(self, step: int, call_index: int) -> ToolContext:
        # 使用已保存的运行/步骤位置作为稳定引用，不依赖模型重新生成 ID。
        return replace(self.tool_ctx, request_key=f"{self.run['run_id']}:{step}:{call_index}")

    def merge_live_messages(self) -> None:
        if self._live_tail:
            self.context.to_messages().extend(copy.deepcopy(self._live_tail))
            self._seen_live.extend(self._live_tail)
            self._live_tail = []

    def save(self, stage: str, step: int, **state: Any) -> None:
        if self._lost.is_set():
            raise CheckpointError("执行租约已丢失，当前执行暂停")
        self.run = self.store.save(self.run, self.owner, stage, step,
                                   {"context": snapshot_context(self.context), "disclosure_version": POLICY_VERSION, "base_context": self.base_context,
                                    "live_tail": self._live_tail, "seen_live": self._seen_live, **state})
