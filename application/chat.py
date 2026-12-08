"""客服应用服务：组合 Agent、历史与商家操作，不依赖 HTTP 或 RQ。"""

from __future__ import annotations

import copy
import logging
import secrets
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from agent import approval, evolution, handoff, memory, vision
from agent.disclosure import buyer_response, public_payload
from agent.context import (
    ContextConfig,
    ContextManager,
    ProfileCronScheduler,
    UserProfileWorker,
)
from agent.hooks import HookManager
from agent.checkpoint import CheckpointStore, CheckpointError, RunBusyError, RequestConflictError
from agent.llm import create_llm_client
from agent.loop import TurnCancelledError, run_agent_turn, run_agent_turn_stream
from agent.prompts import ConversationContext, build_system_prompt
from agent.telemetry import TrajectoryRecorder, read_trajectories
from agent.tools import ToolContext
from integrations.ports import get_adapter
from backend import actions, config, db, merchant_data

DEMO_USER_IDS = ('U001', 'U002', 'U003', 'U004')
MAX_MESSAGE_LENGTH = 4000
DEFAULT_HISTORY_PAGE_SIZE = 15


def _canonical_session_id(user_id: str) -> str:
    """每个买家拥有唯一连续的客服时间线，彻底解耦于浏览器临时 Cookie。"""
    return f"user-{user_id}"


class ServiceDrainingError(RuntimeError):
    """网关正在优雅停机排空期间拒绝新的写/对话请求（映射 HTTP 503）。"""


class ChatService:
    """客服核心服务：按 user_id 持久化单流历史与模型上下文，支持游标分页、SSE 流式、优雅停机与双视角后台。"""

    def __init__(
        self,
        client: Any,
        model: str,
        db_path: Path = db.DEFAULT_DB_PATH,
        context_config: ContextConfig | None = None,
        start_profile_cron: bool = False,
        enable_graceful_degradation: bool = False,
        online_cases_path: Path = evolution.ONLINE_CASES_PATH,
        vision_client: Any = None,
        vision_model: str = "",
        recover_on_start: bool = False,
        user_lock_factory: Callable[[str], Any] | None = None,
        reload_context: bool = False,
    ) -> None:
        self.client = client
        self.user_lock_factory = user_lock_factory
        self.reload_context = reload_context
        self.model = model
        self.db_path = db_path
        self.online_cases_path = online_cases_path
        self.vision_client = vision_client
        self.vision_model = vision_model
        self.enable_graceful_degradation = enable_graceful_degradation
        self._contexts: dict[str, ConversationContext] = {}
        self._user_locks: dict[str, threading.RLock] = {}
        self._active_cancels: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self._drain_cond = threading.Condition(self._lock)
        self._draining = False
        self._in_flight = 0
        self.hooks = HookManager()
        if hasattr(client, "attach_hooks"):
            client.attach_hooks(self.hooks)
        self._resilience_counts: dict[str, int] = {
            "llm_retries": 0,
            "llm_fallbacks": 0,
            "circuit_opens": 0,
            "degraded_turns": 0,
            "overflow_recoveries": 0,
            "tool_loops_broken": 0,
            "duplicate_calls_blocked": 0,
            "oscillations_stopped": 0,
            "output_sanitized": 0,
        }
        self._attach_resilience_telemetry()
        self.recorder = TrajectoryRecorder(
            trajectory_path=db_path.parent / "trajectories.jsonl",
            write_lock=user_lock_factory("__trajectory__") if user_lock_factory else None
        ).attach(self.hooks)
        self.context_manager = ContextManager(config=context_config)
        self.profile_worker = UserProfileWorker(
            client=client,
            model=model,
            db_path=db_path,
            config=self.context_manager.config,
            hooks=self.hooks,
        )
        self.profile_cron = ProfileCronScheduler(
            worker=self.profile_worker,
            interval_seconds=self.context_manager.config.profile_cron_interval_seconds,
        )
        db.init_db(db_path=db_path)
        self.checkpoints = CheckpointStore(db_path)
        self._recovery_cutoff = time.time()
        self._recovery_stop = threading.Event()
        self._recovery_thread: threading.Thread | None = None
        if recover_on_start:
            self._recovery_thread = threading.Thread(target=self._recover_startup_backlog,
                daemon=True, name="agent-startup-recovery")
            self._recovery_thread.start()
        if start_profile_cron:
            self.profile_cron.start()

    def _attach_resilience_telemetry(self) -> None:
        mapping = {
            "llm.retry": "llm_retries",
            "llm.fallback": "llm_fallbacks",
            "llm.circuit_open": "circuit_opens",
            "turn.degraded": "degraded_turns",
            "context.overflow_recovered": "overflow_recoveries",
            "tool.loop_broken": "tool_loops_broken",
            "tool.duplicate_blocked": "duplicate_calls_blocked",
            "loop.oscillation_detected": "oscillations_stopped",
            "guardrail.output_sanitized": "output_sanitized",
        }
        for ev_name, key in mapping.items():
            def _make_cb(counter_key: str) -> Callable[[Any], None]:
                def _cb(_ev: Any) -> None:
                    with self._lock:
                        self._resilience_counts[counter_key] += 1
                return _cb
            self.hooks.on(ev_name, _make_cb(key))

    @contextmanager
    def track_request(self) -> Iterator[None]:
        """登记活跃请求；若网关已进入 draining 停机排空态则立即拒绝新请求。"""
        with self._drain_cond:
            if self._draining:
                raise ServiceDrainingError("服务正在短暂维护重启，请几秒后重试。")
            self._in_flight += 1
        try:
            yield
        finally:
            with self._drain_cond:
                self._in_flight = max(0, self._in_flight - 1)
                if self._in_flight == 0:
                    self._drain_cond.notify_all()

    def begin_drain(self) -> None:
        """进入优雅停机排空态：拒绝新对话/下单，同时允许已在途请求安全落盘。"""
        with self._drain_cond:
            self._draining = True
        self.hooks.emit("server.draining", session_id="gateway", user_id="SYSTEM")

    def wait_for_drain(self, timeout: float = 10.0) -> bool:
        """等待在途请求全部落盘完成；超时返回 False。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._drain_cond:
            while self._in_flight > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._drain_cond.wait(timeout=remaining)
            return True

    def health_status(self) -> tuple[bool, dict[str, Any]]:
        """网关健康检查（供前端自动重连探测与外部负载均衡探针使用）。"""
        db_ok = True
        try:
            with db.get_connection(self.db_path) as conn:
                conn.execute("SELECT 1").fetchone()
        except Exception:
            db_ok = False
        with self._lock:
            draining = self._draining
            in_flight = self._in_flight
            counts = dict(self._resilience_counts)
        llm_status = self.client.status() if hasattr(self.client, "status") else {
            "primary_model": self.model,
            "fallback_configured": False,
            "circuit": {"state": "CLOSED"},
        }
        healthy = db_ok and not draining
        return healthy, {
            "ok": healthy,
            "draining": draining,
            "db_ok": db_ok,
            "in_flight_requests": in_flight,
            "llm": llm_status,
            "resilience_counts": counts,
        }

    def close(self) -> None:
        self._recovery_stop.set()
        self.begin_drain()
        self.wait_for_drain(timeout=10.0)
        self.profile_cron.stop()
        if self._recovery_thread:
            self._recovery_thread.join(timeout=2)
        if hasattr(self.client, 'close'):
            self.client.close()

    def _recover_startup_backlog(self) -> None:
        # 启动恢复旧任务，随后周期核验新中断；租约保护仍存活的执行器。
        while not self._recovery_stop.is_set():
            try:
                self.recover_pending_runs(include_recent=True)
            except Exception:
                logging.exception("启动恢复暂未完成，将稍后重试")
            self._recovery_stop.wait(5)

    def recover_pending_runs(self, user_id: str | None = None, include_recent: bool = False) -> int:
        recovered = 0
        for row in self.checkpoints.pending(user_id=user_id):
            if row["created_at"] > self._recovery_cutoff and (not include_recent or row["updated_at"] > time.time() - 5):
                continue
            uid, sid = row["user_id"], row["session_id"]
            if sid != _canonical_session_id(uid):
                continue  # CLI / Eval 任务由各自入口恢复。
            with self._user_lock(uid):
                if handoff.get_handoff_state(uid, db_path=self.db_path)["mode"] == "HUMAN_ASSIGNED":
                    continue
                context = copy.deepcopy(self._get_or_load_context(uid))
                try:
                    with self.track_request():
                        run_agent_turn(self.client, self.model, context, ToolContext(uid, sid, self.db_path),
                            row["user_input"], run_id=row["run_id"], resume=True,
                            checkpoint_store=self.checkpoints, hooks=self.hooks,
                            context_manager=self.context_manager,
                            graceful_degradation=self.enable_graceful_degradation)
                        published = memory.publish_run(row["run_id"], uid, sid, context, self.db_path)
                        if published["published"]:
                            self._contexts[uid] = context
                        recovered += 1
                except RunBusyError:
                    continue
        return recovered

    @staticmethod
    def _request_run_id(user_id: str, request_id: str | None) -> str:
        if request_id is None:
            request_id = secrets.token_hex(16)
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 100 or not all(c.isalnum() or c in "-_" for c in request_id):
            raise ValueError("请求编号格式无效")
        return f"web:{user_id}:{request_id}"

    def _user_lock(self, user_id: str) -> threading.RLock:
        with self._lock:
            lock = self._user_locks.get(user_id)
            if lock is None:
                lock = self.user_lock_factory(user_id) if self.user_lock_factory else threading.RLock()
                self._user_locks[user_id] = lock
            return lock

    def _new_context(self, user_id: str) -> ConversationContext:
        user = db.get_user(user_id, db_path=self.db_path)
        if user is None:
            raise ValueError("演示账号不存在")
        return ConversationContext(build_system_prompt(user["name"], user["tier"]))

    def _get_or_load_context(self, user_id: str) -> ConversationContext:
        """按 user_id 获取或从 SQLite 恢复该买家的模型上下文，并同步最新静态系统提示词。"""
        ctx = self._contexts.get(user_id)
        if ctx is not None and not self.reload_context:
            return ctx
        sid = _canonical_session_id(user_id)
        restored = memory.load_session(sid, user_id, db_path=self.db_path)
        if restored is not None:
            ctx = restored[0]
            user = db.get_user(user_id, db_path=self.db_path)
            if user is not None and ctx.to_messages() and ctx.to_messages()[0].get("role") == "system":
                ctx.to_messages()[0]["content"] = build_system_prompt(user["name"], user["tier"])
        else:
            ctx = self._new_context(user_id)
        self._contexts[user_id] = ctx
        return ctx

    def _save_user_context(self, user_id: str, ctx: ConversationContext) -> None:
        self._contexts[user_id] = ctx
        memory.save_session(
            _canonical_session_id(user_id),
            user_id,
            ctx,
            ui_messages=[],
            db_path=self.db_path,
        )

    @buyer_response
    def sync_events(self, user_id: str) -> list[dict[str, Any]]:
        with self._user_lock(user_id):
            ctx = self._get_or_load_context(user_id)
            return memory.sync_session_events(_canonical_session_id(user_id), user_id, ctx, self.db_path)

    @buyer_response
    def get_history_page(
        self,
        user_id: str,
        before_id: int | None = None,
        limit: int = DEFAULT_HISTORY_PAGE_SIZE,
    ) -> dict[str, Any]:
        """游标分页拉取历史消息（首次拉最新一页，上滑传 before_id 拉更早记录）。"""
        with self._user_lock(user_id):
            if before_id is None:
                self.sync_events(user_id)
            return memory.get_chat_history(
                user_id=user_id,
                before_id=before_id,
                limit=limit,
                db_path=self.db_path,
            )

    @buyer_response
    def public_state(self, user_id: str) -> dict[str, Any]:
        with self._user_lock(user_id):
            page = self.get_history_page(user_id, before_id=None, limit=DEFAULT_HISTORY_PAGE_SIZE)
            user = db.get_user(user_id, db_path=self.db_path)
            assert user is not None
            return {
                "user": {"id": user_id, "name": user["name"], "tier": user["tier"]},
                "messages": page["messages"],
                "has_more": page["has_more"],
                "next_before_id": page["next_before_id"],
                "handoff": handoff.get_handoff_state(user_id, db_path=self.db_path),
                "orders": db.list_user_orders(user_id, db_path=self.db_path),
            }

    @buyer_response
    def chat(self, user_id: str, message: str, request_id: str | None = None) -> dict[str, Any]:
        """同步聊天接口（兼容已有调用与测试）。"""
        message = message.strip()
        if not message:
            raise ValueError("请输入消息")
        if len(message) > MAX_MESSAGE_LENGTH:
            raise ValueError(f"消息不能超过 {MAX_MESSAGE_LENGTH} 个字符")

        run_id = self._request_run_id(user_id, request_id)
        with self.track_request():
            with self._user_lock(user_id):
                self.recover_pending_runs(user_id)
                self.sync_events(user_id)
                handoff.record_buyer_sentiment(
                    user_id, message, db_path=self.db_path, hooks=self.hooks
                )
                h_state = handoff.get_handoff_state(user_id, db_path=self.db_path)
                if h_state["mode"] == "HUMAN_ASSIGNED":
                    # 人工专员接管中：AI 彻底静默（0 LLM），仅记录买家消息同步给坐席台
                    ctx = self._get_or_load_context(user_id)
                    ctx.add_user_message(message)
                    self._save_user_context(user_id, ctx)
                    memory.append_chat_message(user_id, "user", message, db_path=self.db_path)
                    page = memory.get_chat_history(user_id, limit=DEFAULT_HISTORY_PAGE_SIZE, db_path=self.db_path)
                    return {
                        "reply": "",
                        "human_assigned": True,
                        "handoff": h_state,
                        "messages": page["messages"],
                        "has_more": page["has_more"],
                        "next_before_id": page["next_before_id"],
                    }

                ctx = self._get_or_load_context(user_id)
                next_context = copy.deepcopy(ctx)
                if any(r["created_at"] <= self._recovery_cutoff for r in self.checkpoints.pending(user_id=user_id, session_id=_canonical_session_id(user_id))):
                    raise RunBusyError("上一轮请求正在恢复或等待核验，请稍后查看处理结果。")
                tool_ctx = ToolContext(
                    user_id=user_id,
                    session_id=_canonical_session_id(user_id),
                    db_path=self.db_path,
                )
                reply = run_agent_turn(
                    client=self.client,
                    model=self.model,
                    context=next_context,
                    tool_ctx=tool_ctx,
                    user_input=message,
                    hooks=self.hooks,
                    context_manager=self.context_manager,
                    graceful_degradation=self.enable_graceful_degradation,
                    run_id=run_id, checkpoint_store=self.checkpoints,
                )
                published = memory.publish_run(run_id, user_id, _canonical_session_id(user_id), next_context, self.db_path)
                if published["published"]:
                    self._contexts[user_id] = next_context
                page = memory.get_chat_history(user_id, limit=DEFAULT_HISTORY_PAGE_SIZE, db_path=self.db_path)
                return {
                    "reply": reply,
                    "messages": page["messages"],
                    "has_more": page["has_more"],
                    "next_before_id": page["next_before_id"],
                }

    def cancel_active_turn(self, user_id: str) -> bool:
        """向该用户当前正在执行的旧流式轮次发送抢占取消信号（无需拿用户锁，立刻唤醒旧流退出）。"""
        with self._lock:
            evt = self._active_cancels.get(user_id)
        if evt is not None:
            evt.set()
            return True
        return False

    @buyer_response
    def chat_stream(
        self,
        user_id: str,
        message: str,
        emit_event: Callable[[str, dict[str, Any]], None],
        supersede: bool = False,
        request_id: str | None = None,
        cancel_signal: Any = None,
    ) -> dict[str, Any]:
        """原生 SSE 流式聊天：实时推送工具进度、逐字 delta、下单卡片，支持时机 1/2a 抢占取消不留幽灵消息。"""
        message = message.strip()
        if not message:
            raise ValueError("请输入消息")
        if len(message) > MAX_MESSAGE_LENGTH:
            raise ValueError(f"消息不能超过 {MAX_MESSAGE_LENGTH} 个字符")

        run_id = self._request_run_id(user_id, request_id)
        if supersede:
            self.cancel_active_turn(user_id)

        with self.track_request():
            with self._user_lock(user_id):
                my_cancel = cancel_signal if cancel_signal is not None else threading.Event()
                with self._lock:
                    self._active_cancels[user_id] = my_cancel
                try:
                    self.recover_pending_runs(user_id)
                    self.sync_events(user_id)
                    handoff.record_buyer_sentiment(
                        user_id, message, db_path=self.db_path, hooks=self.hooks
                    )
                    h_state = handoff.get_handoff_state(user_id, db_path=self.db_path)
                    if h_state["mode"] == "HUMAN_ASSIGNED":
                        # 人工专员接管中：AI 彻底静默（0 LLM），消息直接送达商家坐席台
                        ctx = self._get_or_load_context(user_id)
                        ctx.add_user_message(message)
                        self._save_user_context(user_id, ctx)
                        u_msg = memory.append_chat_message(user_id, "user", message, db_path=self.db_path)
                        return {
                            "reply": "",
                            "human_assigned": True,
                            "handoff": h_state,
                            "user_message": u_msg,
                            "assistant_message": None,
                        }

                    ctx = self._get_or_load_context(user_id)
                    next_context = copy.deepcopy(ctx)
                    if any(r["created_at"] <= self._recovery_cutoff for r in self.checkpoints.pending(user_id=user_id, session_id=_canonical_session_id(user_id))):
                        raise RunBusyError("上一轮请求正在恢复或等待核验，请稍后查看处理结果。")
                    tool_ctx = ToolContext(
                        user_id=user_id,
                        session_id=_canonical_session_id(user_id),
                        db_path=self.db_path,
                    )
                    reply, card = run_agent_turn_stream(
                        client=self.client,
                        model=self.model,
                        context=next_context,
                        tool_ctx=tool_ctx,
                        user_input=message,
                        on_text_delta=lambda text: emit_event("delta", {"text": text}),
                        on_status=lambda text: emit_event("status", {"text": text}),
                        on_card=lambda c: emit_event("card", {"card": c}),
                        hooks=self.hooks,
                        context_manager=self.context_manager,
                        graceful_degradation=self.enable_graceful_degradation,
                        cancel_event=my_cancel,
                        run_id=run_id, checkpoint_store=self.checkpoints,
                    )
                    published = memory.publish_run(run_id, user_id, _canonical_session_id(user_id), next_context, self.db_path)
                    if published["published"]:
                        self._contexts[user_id] = next_context
                    u_msg, a_msg = published["user_message"], published["assistant_message"]
                    return {
                        "reply": reply,
                        "user_message": u_msg,
                        "assistant_message": a_msg,
                    }
                finally:
                    with self._lock:
                        if self._active_cancels.get(user_id) is my_cancel:
                            self._active_cancels.pop(user_id, None)

    @buyer_response
    def confirm_order(
        self,
        user_id: str,
        draft_id: str,
        approve: bool,
        shipping_address: str = "",
    ) -> dict[str, Any]:
        """买家点击聊天气泡内下单确认卡片的【确认下单】或【取消】。"""
        with self.track_request():
            with self._user_lock(user_id):
                res = get_adapter(self.db_path).commerce.confirm_draft(
                    draft_id=draft_id,
                    user_id=user_id,
                    approve=approve,
                    shipping_address=shipping_address,
                    request_key=f"confirm:{user_id}:{draft_id.strip().upper()}",
                )
                if not res.get("ok"):
                    raise ValueError(str(res.get("message", "订单确认失败")))

                if approve:
                    # 确认下单后立即同步硬事实（已购设备 + 常用收货地址），0 LLM
                    memory.sync_user_hard_facts(user_id, db_path=self.db_path)

                updated_card = res["order_card"]
                memory.update_chat_message_card_by_draft(
                    user_id=user_id,
                    draft_id=draft_id.strip().upper(),
                    updated_card=updated_card,
                    db_path=self.db_path,
                )
                receipt_text = res["message"]
                ctx = self._get_or_load_context(user_id)
                ctx.add_system_event(receipt_text)
                self._save_user_context(user_id, ctx)
                receipt_msg = memory.append_chat_message(
                    user_id=user_id,
                    role="assistant",
                    content=receipt_text,
                    db_path=self.db_path,
                )
                return {
                    "order": res,
                    "receipt_message": receipt_msg,
                    "merchant": self.merchant_state(user_id=user_id),
                }

    @buyer_response
    def upload_evidence(
        self,
        user_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """买家上传图片凭证：魔数校验留档 + VLM 结构化提取 + 仅将精简事实注入主模型上下文。"""
        data_url = payload.get("data_url")
        if not isinstance(data_url, str) or not data_url.strip():
            raise ValueError("请选择要上传的图片凭证")
        note = str(payload.get("note", "")).strip()
        if len(note) > 500:
            raise ValueError("图片附言不能超过 500 个字符")
        order_id = str(payload.get("order_id", "")).strip()
        run_id = self._request_run_id(user_id, payload.get("request_id")).replace("web:", "evidence:", 1)

        with self.track_request():
            with self._user_lock(user_id):
                self.sync_events(user_id)
                record = vision.save_and_analyze_evidence(
                    user_id=user_id,
                    data_url=data_url,
                    note=note,
                    order_id=order_id,
                    db_path=self.db_path,
                    vision_client=self.vision_client,
                    vision_model=self.vision_model,
                    hooks=self.hooks,
                    run_id=run_id,
                )
                if note and not record.get("replayed"):
                    handoff.record_buyer_sentiment(
                        user_id, note, db_path=self.db_path, hooks=self.hooks
                    )
                evidence_card = {
                    "type": "evidence_image",
                    "evidence_id": record["evidence_id"],
                    "image_url": record["image_url"],
                    "order_id": record["order_id"],
                    "analysis": record["analysis"],
                    "vision_mode": record["vision_mode"],
                }
                context_text = vision.format_evidence_for_context(record, note=note)
                h_state = handoff.get_handoff_state(user_id, db_path=self.db_path)

                if h_state["mode"] == "HUMAN_ASSIGNED":
                    # 人工专员接管中：AI 保持静默（0 LLM），仅记录图片与精简事实供坐席查验
                    ctx = self._get_or_load_context(user_id)
                    if not record.get("replayed"):
                        ctx.add_user_message(context_text)
                        self._save_user_context(user_id, ctx)
                    u_msg = memory.append_chat_message(
                        user_id=user_id,
                        role="user",
                        content=note or "[上传图片凭证]",
                        card=evidence_card,
                        db_path=self.db_path,
                        source_key=f"evidence:{record['evidence_id']}:user",
                    )
                    return {
                        "evidence": record,
                        "user_message": u_msg,
                        "assistant_message": None,
                        "human_assigned": True,
                        "handoff": h_state,
                        "merchant": self.merchant_state(user_id=user_id),
                    }

                ctx = self._get_or_load_context(user_id)
                next_context = copy.deepcopy(ctx)
                tool_ctx = ToolContext(
                    user_id=user_id,
                    session_id=_canonical_session_id(user_id),
                    db_path=self.db_path,
                )
                try:
                    self.checkpoints.load(run_id, user_id, _canonical_session_id(user_id))
                    resume_evidence_run = True
                except CheckpointError:
                    resume_evidence_run = False
                reply = run_agent_turn(
                    client=self.client,
                    model=self.model,
                    context=next_context,
                    tool_ctx=tool_ctx,
                    user_input=context_text,
                    hooks=self.hooks,
                    context_manager=self.context_manager,
                    graceful_degradation=self.enable_graceful_degradation,
                    run_id=run_id,
                    resume=resume_evidence_run,
                    checkpoint_store=self.checkpoints,
                )
                published = memory.publish_run(run_id, user_id, _canonical_session_id(user_id), next_context, self.db_path)
                if published["published"]:
                    self._contexts[user_id] = next_context
                u_msg, a_msg = published["user_message"], published["assistant_message"]
                return {
                    "evidence": record,
                    "user_message": u_msg,
                    "assistant_message": a_msg,
                    "human_assigned": False,
                    "handoff": h_state,
                    "merchant": self.merchant_state(user_id=user_id),
                }

    # ---------- 商家后台运营与风控接口（F-008 双视角） ----------

    def merchant_state(self, user_id: str = "U001") -> dict[str, Any]:
        """返回商家后台实时视图：动态策略配置、审批队列、工单、轨迹成本与当前买家记忆画像。"""
        cfg = config.get_policy_config(db_path=self.db_path).to_dict()
        approvals_list = get_adapter(self.db_path).finance.list_approvals()

        with db.get_connection(self.db_path) as conn:
            tickets = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM tickets ORDER BY created_at DESC LIMIT 20"
                ).fetchall()
            ]

        trajectory_lock = self.user_lock_factory('__trajectory__') if self.user_lock_factory else threading.RLock()
        with trajectory_lock:
            trajs = read_trajectories(trajectory_path=self.recorder.trajectory_path, limit=20)
        total_turns = len(trajs)
        total_prompt = sum(int(t.get("prompt_tokens", 0)) for t in trajs)
        total_cache = sum(int(t.get("cache_hit_tokens", 0)) for t in trajs)
        total_cost = round(sum(float(t.get("cost_cny", 0.0)) for t in trajs), 6)
        guardrail_hits = sum(len(t.get("guardrail_events") or []) for t in trajs)
        avg_cache_rate = round(total_cache / total_prompt, 4) if total_prompt > 0 else 0.0

        active_uid = user_id if user_id in DEMO_USER_IDS else "U001"
        profile = memory.get_user_profile(
            active_uid, db_path=self.db_path, auto_sync_hard_facts=True
        )
        unprofiled = memory.collect_unprofiled_user_history(
            active_uid, db_path=self.db_path
        )
        session_mem = memory.get_session_memory_state(
            _canonical_session_id(active_uid), active_uid, db_path=self.db_path
        )
        loaded_ctx = self._contexts.get(active_uid)
        ctx_stats = dict(loaded_ctx.last_context_stats) if loaded_ctx else {}

        _, health_payload = self.health_status()

        escalation_queue = handoff.list_escalation_queue(db_path=self.db_path)
        current_handoff = handoff.get_handoff_state(active_uid, db_path=self.db_path)
        recent_for_agent = memory.get_chat_history(
            active_uid, limit=12, db_path=self.db_path
        )["messages"]
        open_esc_cnt = sum(1 for t in escalation_queue if t["status"] == "待处理")
        if current_handoff["mode"] == "HUMAN_ASSIGNED" and open_esc_cnt == 0:
            open_esc_cnt = 1

        return {
            "users": [{"id": uid, "name": db.get_user(uid, self.db_path)["name"]} for uid in DEMO_USER_IDS],
            "config": cfg,
            "approvals": approvals_list,
            "pending_count": sum(1 for a in approvals_list if a["status"] == "PENDING"),
            "tickets": tickets,
            "trajectories": list(reversed(trajs)),
            "telemetry_summary": {
                "total_turns": total_turns,
                "total_cost_cny": total_cost,
                "avg_cache_hit_rate": avg_cache_rate,
                "guardrail_hits": guardrail_hits,
            },
            "resilience_status": health_payload,
            "handoff_overview": {
                "current_user_id": active_uid,
                "current_handoff": current_handoff,
                "escalation_queue": escalation_queue,
                "open_escalations_count": open_esc_cnt,
                "recent_chat": recent_for_agent,
            },
            "evidence_uploads": vision.list_evidence_uploads(
                db_path=self.db_path, limit=12
            ),
            "evolution": evolution.get_evolution_summary(
                db_path=self.db_path, online_cases_path=self.online_cases_path
            ),
            "memory_overview": {
                "user_id": active_uid,
                "profile": profile,
                "unprofiled_count": int(unprofiled["new_count"]) if unprofiled["has_new"] else 0,
                "profile_cron": self.profile_cron.status(),
                "session_memory": session_mem,
                "context_stats": ctx_stats,
                "high_watermark_tokens": self.context_manager.config.high_watermark_tokens,
            },
        }

    def run_profile_cron_now(self, user_id: str = "U001") -> dict[str, Any]:
        """手动立即触发一次 2 小时画像 Cron 批处理（便于演示与验收，无新历史的用户 0 LLM 跳过）。"""
        report = self.profile_cron.trigger_now()
        return {"report": report, "merchant": self.merchant_state(user_id=user_id)}

    # ---------- 线上反馈捕错 + 受控自进化飞轮接口 ----------

    @buyer_response
    def submit_feedback(
        self,
        user_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        rating = str(payload.get("rating", "")).strip().lower()
        reason = str(payload.get("reason", "")).strip()
        raw_mid = payload.get("message_id")
        message_id = int(raw_mid) if raw_mid is not None and str(raw_mid).strip() else None
        target_uid = user_id

        rec = evolution.submit_feedback(
            user_id=target_uid,
            rating=rating,
            reason=reason,
            message_id=message_id,
            user_input=str(payload.get("user_input", "")),
            assistant_reply=str(payload.get("assistant_reply", "")),
            tool_trace=payload.get("tool_trace") if isinstance(payload.get("tool_trace"), list) else None,
            db_path=self.db_path,
            hooks=self.hooks,
        )
        return {"feedback": rec, "merchant": self.merchant_state(user_id=user_id)}

    def draft_evolution_lesson(
        self,
        user_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        case_id = str(payload.get("case_id", "")).strip()
        if not case_id:
            raise ValueError("缺少有效的 case_id")
        expected = str(payload.get("expected_behavior", "")).strip()
        lesson = evolution.draft_lesson_from_feedback(
            case_id=case_id,
            expected_behavior=expected,
            client=self.client,
            model=self.model,
            db_path=self.db_path,
            hooks=self.hooks,
        )
        return {"lesson": lesson, "merchant": self.merchant_state(user_id=user_id)}

    def create_evolution_lesson(
        self,
        user_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        lesson = evolution.create_manual_lesson(
            title=str(payload.get("title", "")),
            trigger_keywords=str(payload.get("trigger_keywords", "")),
            correct_guidance=str(payload.get("correct_guidance", "")),
            avoid_pattern=str(payload.get("avoid_pattern", "")),
            publish_immediately=bool(payload.get("publish", False)),
            db_path=self.db_path,
            hooks=self.hooks,
        )
        return {"lesson": lesson, "merchant": self.merchant_state(user_id=user_id)}

    def publish_evolution_lesson(
        self,
        user_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        lesson_id = str(payload.get("lesson_id", "")).strip()
        if not lesson_id:
            raise ValueError("缺少有效的 lesson_id")
        lesson = evolution.publish_lesson(
            lesson_id=lesson_id,
            title=payload.get("title") if "title" in payload else None,
            trigger_keywords=payload.get("trigger_keywords") if "trigger_keywords" in payload else None,
            correct_guidance=payload.get("correct_guidance") if "correct_guidance" in payload else None,
            avoid_pattern=payload.get("avoid_pattern") if "avoid_pattern" in payload else None,
            db_path=self.db_path,
            hooks=self.hooks,
        )
        return {"lesson": lesson, "merchant": self.merchant_state(user_id=user_id)}

    def set_evolution_lesson_status(
        self,
        user_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        lesson_id = str(payload.get("lesson_id", "")).strip()
        status = str(payload.get("status", "")).strip()
        if not lesson_id or not status:
            raise ValueError("缺少有效的 lesson_id 或 status")
        lesson = evolution.set_lesson_status(
            lesson_id=lesson_id,
            status=status,
            db_path=self.db_path,
            hooks=self.hooks,
        )
        return {"lesson": lesson, "merchant": self.merchant_state(user_id=user_id)}

    def export_evolution_eval(
        self,
        user_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        case_id = str(payload.get("case_id", "")).strip()
        if not case_id:
            raise ValueError("缺少有效的 case_id")
        category = str(payload.get("category", "aftersales")).strip()
        inc = payload.get("must_contain_any")
        exc = payload.get("must_not_contain")
        exported = evolution.export_feedback_to_eval_case(
            case_id=case_id,
            category=category,
            must_contain_any=inc if isinstance(inc, list) else None,
            must_not_contain=exc if isinstance(exc, list) else None,
            db_path=self.db_path,
            online_cases_path=self.online_cases_path,
            hooks=self.hooks,
        )
        return {"exported": exported, "merchant": self.merchant_state(user_id=user_id)}

    # ---------- 人工坐席接管接口（BOT_ACTIVE <-> HUMAN_ASSIGNED） ----------

    def takeover_handoff(
        self, user_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        target_uid = str(payload.get("user_id", "")).strip() or user_id
        if target_uid not in DEMO_USER_IDS:
            raise ValueError("请选择有效的演示账号")
        ticket_id = str(payload.get("ticket_id", "")).strip()
        agent_name = str(payload.get("agent_name", "售后专员·小陈")).strip() or "售后专员·小陈"
        with self._user_lock(target_uid):
            res = handoff.take_over_session(
                user_id=target_uid,
                ticket_id=ticket_id,
                agent_name=agent_name,
                db_path=self.db_path,
                hooks=self.hooks,
            )
            if res.get("notice_message"):
                ctx = self._get_or_load_context(target_uid)
                ctx.add_system_event(res["notice_message"]["content"])
                self._save_user_context(target_uid, ctx)
        return {"handoff": res["handoff"], "merchant": self.merchant_state(user_id=user_id)}

    def reply_as_human_agent(
        self, user_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        target_uid = str(payload.get("user_id", "")).strip() or user_id
        if target_uid not in DEMO_USER_IDS:
            raise ValueError("请选择有效的演示账号")
        msg_text = str(payload.get("message", "")).strip()
        agent_name = str(payload.get("agent_name", "")).strip()
        with self._user_lock(target_uid):
            res = handoff.send_human_agent_message(
                user_id=target_uid,
                content=msg_text,
                agent_name=agent_name,
                db_path=self.db_path,
                hooks=self.hooks,
            )
            ctx = self._get_or_load_context(target_uid)
            ctx.add_system_event(f"[人工专员回复] {res['message']['content']}")
            self._save_user_context(target_uid, ctx)
        return {
            "message": res["message"],
            "handoff": res["handoff"],
            "merchant": self.merchant_state(user_id=user_id),
        }

    def release_handoff(
        self, user_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        target_uid = str(payload.get("user_id", "")).strip() or user_id
        if target_uid not in DEMO_USER_IDS:
            raise ValueError("请选择有效的演示账号")
        ticket_id = str(payload.get("ticket_id", "")).strip()
        note = str(payload.get("resolution_note", "")).strip()
        with self._user_lock(target_uid):
            res = handoff.release_to_bot(
                user_id=target_uid,
                resolution_note=note,
                ticket_id=ticket_id,
                db_path=self.db_path,
                hooks=self.hooks,
                internal_note=str(payload.get("internal_note", "")).strip(),
            )
            ctx = self._get_or_load_context(target_uid)
            ctx.add_system_event(res["receipt_text"])
            self._save_user_context(target_uid, ctx)
        return {"handoff": res["handoff"], "merchant": self.merchant_state(user_id=user_id)}

    def update_merchant_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        for key in ("auto_refund_limit", "auto_price_protection_limit", "auto_coupon_limit", "promo_threshold", "promo_discount"):
            if key in payload:
                try:
                    updates[key] = float(payload[key])
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"策略额度 {key} 必须是有效数字") from exc
        if "return_window_days" in payload:
            updates["return_window_days"] = payload["return_window_days"]
        if "high_risk_always_manual" in payload:
            updates["high_risk_always_manual"] = bool(payload["high_risk_always_manual"])
        if not updates:
            raise ValueError("请至少提供一个策略配置项")
        updated = config.update_policy_config(db_path=self.db_path, **updates)
        return {"config": updated.to_dict(), "merchant": self.merchant_state()}

    def import_catalog_csv(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = merchant_data.import_products(str(payload.get("data_url") or ""), self.db_path,
                                               preview=payload.get("preview") is True)
        return result

    def import_policy_pdf(self, payload: dict[str, Any]) -> dict[str, Any]:
        return merchant_data.import_pdf(str(payload.get("data_url") or ""),
            str(payload.get("title") or ""), str(payload.get("category") or ""), self.db_path,
            preview=payload.get("preview") is True)

    def resolve_merchant_approval(
        self, approval_id: str, approve: bool, decision_note: str = "", internal_note: str = ""
    ) -> dict[str, Any]:
        adapter = get_adapter(self.db_path)
        result = adapter.finance.resolve_approval(
            approval_id, approve, decision_note, internal_note)
        if not result.get("ok"):
            raise ValueError(str(result.get("message", "审批处理失败")))
        if not adapter.replay_missing_safe and result.get("user_id") and result.get("receipt_message"):
            # 远端资金与本地会话无法共享事务；以审批号作为回执去重来源，断线后可补投。
            with db.get_connection(self.db_path) as conn:
                db.ensure_columns(conn, "session_events", {"source_key": "TEXT"})
                conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_session_event_source ON session_events(source_key) WHERE source_key IS NOT NULL")
                conn.execute("""INSERT OR IGNORE INTO session_events
                    (event_id,session_id,user_id,event_type,message,consumed,created_at,source_key)
                    VALUES (?,?,?,?,?,0,datetime('now'),?)""",
                    (f"MCP-{approval_id}", _canonical_session_id(result["user_id"]), result["user_id"],
                     "APPROVAL_RESOLVED", result["receipt_message"], f"mcp:approval:{approval_id}:resolved"))
        return {"resolution": result, "merchant": self.merchant_state()}

    def reset_demo(self) -> dict[str, Any]:
        """一键重置演示数据库、全部历史消息与模型上下文。"""
        with self._lock:
            db.init_db(db_path=self.db_path, reset=True)
            if self.recorder.trajectory_path.exists():
                self.recorder.trajectory_path.unlink()
            self._contexts.clear()
        return {"ok": True, "merchant": self.merchant_state()}
