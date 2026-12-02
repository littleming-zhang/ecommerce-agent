"""本地双视角客服网页服务：单流持久化游标分页 + 原生 SSE 流式输出 + 下单确认卡片 + 商家风控后台。"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import secrets
import signal
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import parse_qs, urlsplit

from agent import approval, evolution, handoff, memory, vision
from agent.context import (
    ContextConfig,
    ContextManager,
    ProfileCronScheduler,
    UserProfileWorker,
)
from agent.hooks import HookManager
from agent.llm import create_llm_client
from agent.loop import TurnCancelledError, run_agent_turn, run_agent_turn_stream
from agent.prompts import ConversationContext, build_system_prompt
from agent.telemetry import TrajectoryRecorder, read_trajectories
from agent.tools import ToolContext
from backend import actions, config, db

STATIC_DIR = Path(__file__).resolve().parent / "static"
DEMO_USER_IDS = ("U001", "U002", "U003", "U004")
MAX_MESSAGE_LENGTH = 4000
MAX_BODY_BYTES = 16 * 1024
MAX_UPLOAD_BODY_BYTES = 6 * 1024 * 1024
DEFAULT_HISTORY_PAGE_SIZE = 15


def _canonical_session_id(user_id: str) -> str:
    """每个买家拥有唯一连续的客服时间线，彻底解耦于浏览器临时 Cookie。"""
    return f"user-{user_id}"


@dataclass
class BrowserSession:
    """Cookie 仅记录当前浏览器正在查看哪个演示买家账号，不存聊天历史。"""

    browser_id: str
    user_id: str = "U001"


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
    ) -> None:
        self.client = client
        self.model = model
        self.db_path = db_path
        self.online_cases_path = online_cases_path
        self.vision_client = vision_client
        self.vision_model = vision_model
        self.enable_graceful_degradation = enable_graceful_degradation
        self._browsers: dict[str, BrowserSession] = {}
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
            "output_sanitized": 0,
        }
        self._attach_resilience_telemetry()
        self.recorder = TrajectoryRecorder(
            trajectory_path=db_path.parent / "trajectories.jsonl"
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
        self.begin_drain()
        self.wait_for_drain(timeout=10.0)
        self.profile_cron.stop()

    def _user_lock(self, user_id: str) -> threading.RLock:
        with self._lock:
            lock = self._user_locks.get(user_id)
            if lock is None:
                lock = threading.RLock()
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
        if ctx is not None:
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

    def get_or_create_browser(self, browser_id: str | None) -> tuple[str, BrowserSession]:
        with self._lock:
            if browser_id and browser_id in self._browsers:
                return browser_id, self._browsers[browser_id]
            new_id = secrets.token_urlsafe(32)
            bs = BrowserSession(browser_id=new_id, user_id="U001")
            self._browsers[new_id] = bs
            return new_id, bs

    def sync_events(self, user_id: str) -> list[dict[str, Any]]:
        """消费该买家未读异步审批回执：同时持久化进 chat_messages 聊天流并同步写入模型上下文。"""
        with self._user_lock(user_id):
            sid = _canonical_session_id(user_id)
            events = approval.consume_session_events(
                session_id=sid,
                user_id=user_id,
                db_path=self.db_path,
            )
            if not events:
                return []
            ctx = self._get_or_load_context(user_id)
            pushed: list[dict[str, Any]] = []
            for evt in events:
                msg_text = evt["message"]
                ctx.add_system_event(msg_text)
                saved = memory.append_chat_message(
                    user_id=user_id,
                    role="assistant",
                    content=msg_text,
                    db_path=self.db_path,
                )
                pushed.append(saved)
            self._save_user_context(user_id, ctx)
            return pushed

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

    def public_state(self, browser: BrowserSession) -> dict[str, Any]:
        user_id = browser.user_id
        with self._user_lock(user_id):
            page = self.get_history_page(user_id, before_id=None, limit=DEFAULT_HISTORY_PAGE_SIZE)
            user = db.get_user(user_id, db_path=self.db_path)
            assert user is not None
            users = []
            for uid in DEMO_USER_IDS:
                item = db.get_user(uid, db_path=self.db_path)
                assert item is not None
                # 只允许公开字段进入浏览器，内部风控字段绝不泄露
                users.append({"id": uid, "name": item["name"], "tier": item["tier"]})
            return {
                "user": {"id": user_id, "name": user["name"], "tier": user["tier"]},
                "users": users,
                "messages": page["messages"],
                "has_more": page["has_more"],
                "next_before_id": page["next_before_id"],
                "handoff": handoff.get_handoff_state(user_id, db_path=self.db_path),
            }

    def switch_user(self, browser: BrowserSession, user_id: str) -> dict[str, Any]:
        """切换当前查看的买家账号：保留每个买家自己的持久化聊天历史，绝不清空！"""
        if user_id not in DEMO_USER_IDS:
            raise ValueError("请选择有效的演示账号")
        browser.user_id = user_id
        return self.public_state(browser)

    def chat(self, browser: BrowserSession, message: str) -> dict[str, Any]:
        """同步聊天接口（兼容已有调用与测试）。"""
        message = message.strip()
        if not message:
            raise ValueError("请输入消息")
        if len(message) > MAX_MESSAGE_LENGTH:
            raise ValueError(f"消息不能超过 {MAX_MESSAGE_LENGTH} 个字符")

        user_id = browser.user_id
        with self.track_request():
            with self._user_lock(user_id):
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
                )
                self._save_user_context(user_id, next_context)
                memory.append_chat_message(user_id, "user", message, db_path=self.db_path)
                memory.append_chat_message(user_id, "assistant", reply, db_path=self.db_path)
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

    def chat_stream(
        self,
        browser: BrowserSession,
        message: str,
        emit_event: Callable[[str, dict[str, Any]], None],
        supersede: bool = False,
    ) -> dict[str, Any]:
        """原生 SSE 流式聊天：实时推送工具进度、逐字 delta、下单卡片，支持时机 1/2a 抢占取消不留幽灵消息。"""
        message = message.strip()
        if not message:
            raise ValueError("请输入消息")
        if len(message) > MAX_MESSAGE_LENGTH:
            raise ValueError(f"消息不能超过 {MAX_MESSAGE_LENGTH} 个字符")

        user_id = browser.user_id
        if supersede:
            self.cancel_active_turn(user_id)

        with self.track_request():
            with self._user_lock(user_id):
                my_cancel = threading.Event()
                with self._lock:
                    self._active_cancels[user_id] = my_cancel
                try:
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
                    )
                    self._save_user_context(user_id, next_context)
                    u_msg = memory.append_chat_message(user_id, "user", message, db_path=self.db_path)
                    a_msg = memory.append_chat_message(
                        user_id, "assistant", reply, card=card, db_path=self.db_path
                    )
                    return {
                        "reply": reply,
                        "user_message": u_msg,
                        "assistant_message": a_msg,
                    }
                finally:
                    with self._lock:
                        if self._active_cancels.get(user_id) is my_cancel:
                            self._active_cancels.pop(user_id, None)

    def confirm_order(
        self,
        browser: BrowserSession,
        draft_id: str,
        approve: bool,
        shipping_address: str = "",
    ) -> dict[str, Any]:
        """买家点击聊天气泡内下单确认卡片的【确认下单】或【取消】。"""
        user_id = browser.user_id
        with self.track_request():
            with self._user_lock(user_id):
                res = actions.confirm_order_draft(
                    draft_id=draft_id,
                    user_id=user_id,
                    approve=approve,
                    shipping_address=shipping_address,
                    db_path=self.db_path,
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

    def upload_evidence(
        self,
        browser: BrowserSession,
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

        user_id = browser.user_id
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
                )
                if note:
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
                    ctx.add_user_message(context_text)
                    self._save_user_context(user_id, ctx)
                    u_msg = memory.append_chat_message(
                        user_id=user_id,
                        role="user",
                        content=note or "[上传图片凭证]",
                        card=evidence_card,
                        db_path=self.db_path,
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
                reply = run_agent_turn(
                    client=self.client,
                    model=self.model,
                    context=next_context,
                    tool_ctx=tool_ctx,
                    user_input=context_text,
                    hooks=self.hooks,
                    context_manager=self.context_manager,
                    graceful_degradation=self.enable_graceful_degradation,
                )
                self._save_user_context(user_id, next_context)
                u_msg = memory.append_chat_message(
                    user_id=user_id,
                    role="user",
                    content=note or "[上传图片凭证]",
                    card=evidence_card,
                    db_path=self.db_path,
                )
                a_msg = memory.append_chat_message(
                    user_id=user_id,
                    role="assistant",
                    content=reply,
                    db_path=self.db_path,
                )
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
        approvals_list = approval.list_approvals(db_path=self.db_path)

        with db.get_connection(self.db_path) as conn:
            tickets = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM tickets ORDER BY created_at DESC LIMIT 20"
                ).fetchall()
            ]

        trajs = read_trajectories(
            trajectory_path=self.recorder.trajectory_path, limit=20
        )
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

    def submit_feedback(
        self,
        browser: BrowserSession,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        rating = str(payload.get("rating", "")).strip().lower()
        reason = str(payload.get("reason", "")).strip()
        raw_mid = payload.get("message_id")
        message_id = int(raw_mid) if raw_mid is not None and str(raw_mid).strip() else None
        target_uid = str(payload.get("user_id", "")).strip() or browser.user_id
        if target_uid not in DEMO_USER_IDS:
            target_uid = browser.user_id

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
        return {"feedback": rec, "merchant": self.merchant_state(user_id=browser.user_id)}

    def draft_evolution_lesson(
        self,
        browser: BrowserSession,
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
        return {"lesson": lesson, "merchant": self.merchant_state(user_id=browser.user_id)}

    def create_evolution_lesson(
        self,
        browser: BrowserSession,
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
        return {"lesson": lesson, "merchant": self.merchant_state(user_id=browser.user_id)}

    def publish_evolution_lesson(
        self,
        browser: BrowserSession,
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
        return {"lesson": lesson, "merchant": self.merchant_state(user_id=browser.user_id)}

    def set_evolution_lesson_status(
        self,
        browser: BrowserSession,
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
        return {"lesson": lesson, "merchant": self.merchant_state(user_id=browser.user_id)}

    def export_evolution_eval(
        self,
        browser: BrowserSession,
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
        return {"exported": exported, "merchant": self.merchant_state(user_id=browser.user_id)}

    # ---------- 人工坐席接管接口（BOT_ACTIVE <-> HUMAN_ASSIGNED） ----------

    def takeover_handoff(
        self, browser: BrowserSession, payload: dict[str, Any]
    ) -> dict[str, Any]:
        target_uid = str(payload.get("user_id", "")).strip() or browser.user_id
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
        return {"handoff": res["handoff"], "merchant": self.merchant_state(user_id=browser.user_id)}

    def reply_as_human_agent(
        self, browser: BrowserSession, payload: dict[str, Any]
    ) -> dict[str, Any]:
        target_uid = str(payload.get("user_id", "")).strip() or browser.user_id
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
            ctx.add_system_event(f"[人工专员回复] {msg_text}")
            self._save_user_context(target_uid, ctx)
        return {
            "message": res["message"],
            "handoff": res["handoff"],
            "merchant": self.merchant_state(user_id=browser.user_id),
        }

    def release_handoff(
        self, browser: BrowserSession, payload: dict[str, Any]
    ) -> dict[str, Any]:
        target_uid = str(payload.get("user_id", "")).strip() or browser.user_id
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
            )
            ctx = self._get_or_load_context(target_uid)
            ctx.add_system_event(res["receipt_text"])
            self._save_user_context(target_uid, ctx)
        return {"handoff": res["handoff"], "merchant": self.merchant_state(user_id=browser.user_id)}

    def update_merchant_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        for key in ("auto_refund_limit", "auto_price_protection_limit", "auto_coupon_limit"):
            if key in payload:
                try:
                    updates[key] = float(payload[key])
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"策略额度 {key} 必须是有效数字") from exc
        if "high_risk_always_manual" in payload:
            updates["high_risk_always_manual"] = bool(payload["high_risk_always_manual"])
        if not updates:
            raise ValueError("请至少提供一个策略配置项")
        updated = config.update_policy_config(db_path=self.db_path, **updates)
        return {"config": updated.to_dict(), "merchant": self.merchant_state()}

    def resolve_merchant_approval(
        self, approval_id: str, approve: bool, decision_note: str = ""
    ) -> dict[str, Any]:
        result = approval.resolve_approval(
            approval_id=approval_id,
            approve=approve,
            decision_note=decision_note,
            db_path=self.db_path,
        )
        if not result.get("ok"):
            raise ValueError(str(result.get("message", "审批处理失败")))
        return {"resolution": result, "merchant": self.merchant_state()}

    def reset_demo(self) -> dict[str, Any]:
        """一键重置演示数据库、全部历史消息与模型上下文。"""
        with self._lock:
            db.init_db(db_path=self.db_path, reset=True)
            if self.recorder.trajectory_path.exists():
                self.recorder.trajectory_path.unlink()
            self._contexts.clear()
        return {"ok": True, "merchant": self.merchant_state()}


class _ExclusiveHTTPServer(ThreadingHTTPServer):
    """禁用 Windows 下允许双进程同绑同一端口的 SO_REUSEADDR 静默劫持行为。"""

    allow_reuse_address = False


def create_server(service: ChatService, host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _browser(self) -> tuple[str, BrowserSession]:
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get("Cookie", ""))
                bid = cookie["chat_session"].value if "chat_session" in cookie else None
            except Exception:
                bid = None
            return service.get_or_create_browser(bid)

        def _send(self, status: HTTPStatus, body: bytes, content_type: str, browser_id: str | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'",
            )
            if browser_id:
                self.send_header("Set-Cookie", f"chat_session={browser_id}; HttpOnly; SameSite=Strict; Path=/")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: HTTPStatus, payload: dict[str, Any], browser_id: str | None = None) -> None:
            self._send(
                status,
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
                browser_id,
            )

        def _read_json(self, max_bytes: int = MAX_BODY_BYTES) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError as exc:
                raise ValueError("请求长度无效") from exc
            if length <= 0 or length > max_bytes:
                raise ValueError("请求内容为空或过长")
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                raise ValueError("请使用 JSON 格式提交")
            try:
                payload = json.loads(self.rfile.read(length))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("JSON 格式无效") from exc
            if not isinstance(payload, dict):
                raise ValueError("请求内容必须是 JSON 对象")
            return payload

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path

            if path == "/api/session":
                browser_id, browser = self._browser()
                self._json(HTTPStatus.OK, service.public_state(browser), browser_id)
                return

            if path == "/api/history":
                browser_id, browser = self._browser()
                qs = parse_qs(parsed.query)
                before_id: int | None = None
                limit = DEFAULT_HISTORY_PAGE_SIZE
                try:
                    if "before_id" in qs and qs["before_id"][0].strip():
                        before_id = int(qs["before_id"][0])
                    if "limit" in qs and qs["limit"][0].strip():
                        limit = int(qs["limit"][0])
                except ValueError:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "分页参数无效"}, browser_id)
                    return
                page = service.get_history_page(browser.user_id, before_id=before_id, limit=limit)
                self._json(HTTPStatus.OK, page, browser_id)
                return

            if path == "/api/events":
                browser_id, browser = self._browser()
                qs = parse_qs(parsed.query)
                after_id: int | None = None
                try:
                    if "after_id" in qs and qs["after_id"][0].strip():
                        after_id = int(qs["after_id"][0])
                except ValueError:
                    after_id = None
                pushed = service.sync_events(browser.user_id)
                page = memory.get_chat_history(
                    browser.user_id, limit=DEFAULT_HISTORY_PAGE_SIZE, db_path=service.db_path
                )
                new_msgs = (
                    memory.get_chat_messages_after(
                        browser.user_id, after_id=after_id, db_path=service.db_path
                    )
                    if after_id is not None
                    else []
                )
                self._json(
                    HTTPStatus.OK,
                    {
                        "events": pushed,
                        "new_messages": new_msgs,
                        "messages": page["messages"],
                        "handoff": handoff.get_handoff_state(browser.user_id, db_path=service.db_path),
                    },
                    browser_id,
                )
                return

            if path == "/api/health":
                healthy, health_data = service.health_status()
                self._json(
                    HTTPStatus.OK if healthy else HTTPStatus.SERVICE_UNAVAILABLE,
                    health_data,
                )
                return

            if path == "/api/merchant/state":
                browser_id, browser = self._browser()
                self._json(HTTPStatus.OK, service.merchant_state(user_id=browser.user_id), browser_id)
                return

            if path.startswith("/api/uploads/"):
                fname = path[len("/api/uploads/") :]
                if not vision.SAFE_UPLOAD_FILENAME_RE.match(fname):
                    self._json(HTTPStatus.NOT_FOUND, {"error": "图片凭证不存在"})
                    return
                fpath = service.db_path.parent / "uploads" / fname
                if not fpath.is_file():
                    self._json(HTTPStatus.NOT_FOUND, {"error": "图片凭证不存在"})
                    return
                ext = fname.rsplit(".", 1)[-1].lower()
                mime_map = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
                self._send(HTTPStatus.OK, fpath.read_bytes(), mime_map.get(ext, "application/octet-stream"))
                return

            assets = {
                "/": ("index.html", "text/html; charset=utf-8"),
                "/styles.css": ("styles.css", "text/css; charset=utf-8"),
                "/app.js": ("app.js", "text/javascript; charset=utf-8"),
            }
            if path not in assets:
                self._json(HTTPStatus.NOT_FOUND, {"error": "页面不存在"})
                return
            filename, content_type = assets[path]
            self._send(HTTPStatus.OK, (STATIC_DIR / filename).read_bytes(), content_type)

        def _handle_chat_stream(self, browser_id: str, browser: BrowserSession) -> None:
            healthy, _ = service.health_status()
            if not healthy:
                self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "服务正在短暂维护重启，请几秒后重试。"},
                    browser_id,
                )
                return

            try:
                payload = self._read_json()
                message = payload.get("message")
                supersede = bool(payload.get("supersede", False))
                if not isinstance(message, str) or not message.strip():
                    raise ValueError("请输入消息")
                if len(message.strip()) > MAX_MESSAGE_LENGTH:
                    raise ValueError(f"消息不能超过 {MAX_MESSAGE_LENGTH} 个字符")
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, browser_id)
                return

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Set-Cookie", f"chat_session={browser_id}; HttpOnly; SameSite=Strict; Path=/")
            self.end_headers()

            def _send_sse(event_name: str, data: dict[str, Any]) -> None:
                frame = f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                self.wfile.write(frame.encode("utf-8"))
                self.wfile.flush()

            try:
                done_payload = service.chat_stream(
                    browser, message, _send_sse, supersede=supersede
                )
                _send_sse("done", done_payload)
            except TurnCancelledError:
                try:
                    _send_sse("cancelled", {"reason": "superseded"})
                except Exception:
                    pass
            except ServiceDrainingError as exc:
                try:
                    _send_sse("error", {"error": str(exc), "draining": True})
                except Exception:
                    pass
            except Exception:
                logging.exception("流式聊天处理失败")
                try:
                    _send_sse("error", {"error": "模型服务暂时不可用，请稍后重试。"})
                except Exception:
                    pass

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            if path == "/api/chat/stream":
                browser_id, browser = self._browser()
                self._handle_chat_stream(browser_id, browser)
                return

            allowed_post = (
                "/api/session",
                "/api/chat",
                "/api/upload/evidence",
                "/api/orders/confirm",
                "/api/feedback",
                "/api/merchant/config",
                "/api/merchant/approvals/resolve",
                "/api/merchant/profile-cron/run",
                "/api/merchant/evolution/draft",
                "/api/merchant/evolution/create",
                "/api/merchant/evolution/publish",
                "/api/merchant/evolution/status",
                "/api/merchant/evolution/export-eval",
                "/api/merchant/handoff/takeover",
                "/api/merchant/handoff/reply",
                "/api/merchant/handoff/release",
                "/api/merchant/reset",
            )
            if path not in allowed_post:
                self._json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
                return

            browser_id, browser = self._browser()
            try:
                if path == "/api/merchant/reset":
                    result = service.reset_demo()
                elif path == "/api/merchant/profile-cron/run":
                    result = service.run_profile_cron_now(user_id=browser.user_id)
                else:
                    payload = self._read_json(
                        max_bytes=MAX_UPLOAD_BODY_BYTES
                        if path == "/api/upload/evidence"
                        else MAX_BODY_BYTES
                    )
                    if path == "/api/session":
                        user_id = payload.get("user_id")
                        if not isinstance(user_id, str):
                            raise ValueError("请选择有效的演示账号")
                        result = service.switch_user(browser, user_id)
                    elif path == "/api/chat":
                        message = payload.get("message")
                        if not isinstance(message, str):
                            raise ValueError("请输入消息")
                        result = service.chat(browser, message)
                    elif path == "/api/upload/evidence":
                        result = service.upload_evidence(browser, payload)
                    elif path == "/api/orders/confirm":
                        draft_id = payload.get("draft_id")
                        approve_flag = payload.get("approve", True)
                        addr = str(payload.get("shipping_address", ""))
                        if not isinstance(draft_id, str) or not isinstance(approve_flag, bool):
                            raise ValueError("缺少有效的 draft_id 或 approve 参数")
                        result = service.confirm_order(browser, draft_id, approve_flag, addr)
                    elif path == "/api/feedback":
                        result = service.submit_feedback(browser, payload)
                    elif path == "/api/merchant/config":
                        result = service.update_merchant_config(payload)
                    elif path == "/api/merchant/evolution/draft":
                        result = service.draft_evolution_lesson(browser, payload)
                    elif path == "/api/merchant/evolution/create":
                        result = service.create_evolution_lesson(browser, payload)
                    elif path == "/api/merchant/evolution/publish":
                        result = service.publish_evolution_lesson(browser, payload)
                    elif path == "/api/merchant/evolution/status":
                        result = service.set_evolution_lesson_status(browser, payload)
                    elif path == "/api/merchant/evolution/export-eval":
                        result = service.export_evolution_eval(browser, payload)
                    elif path == "/api/merchant/handoff/takeover":
                        result = service.takeover_handoff(browser, payload)
                    elif path == "/api/merchant/handoff/reply":
                        result = service.reply_as_human_agent(browser, payload)
                    elif path == "/api/merchant/handoff/release":
                        result = service.release_handoff(browser, payload)
                    else:
                        approval_id = payload.get("approval_id")
                        approve_flag = payload.get("approve")
                        note = str(payload.get("decision_note", ""))
                        if not isinstance(approval_id, str) or not isinstance(approve_flag, bool):
                            raise ValueError("缺少有效的 approval_id 或 approve 参数")
                        result = service.resolve_merchant_approval(approval_id, approve_flag, note)
            except ServiceDrainingError as exc:
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)}, browser_id)
                return
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, browser_id)
                return
            except Exception:
                logging.exception("接口请求处理失败: %s", path)
                self._json(HTTPStatus.BAD_GATEWAY, {"error": "服务暂时不可用，请稍后重试。"}, browser_id)
                return
            self._json(HTTPStatus.OK, result, browser_id)

        def log_message(self, format: str, *args: Any) -> None:
            logging.info("%s %s", self.address_string(), format % args)

    return _ExclusiveHTTPServer((host, port), Handler)


def main() -> None:
    parser = argparse.ArgumentParser(description="启动极客数码双视角客服控制台")
    parser.add_argument("--port", type=int, default=8000, help="本地端口，默认 8000")
    args = parser.parse_args()
    client, model = create_llm_client()
    service = ChatService(
        client,
        model,
        start_profile_cron=True,
        enable_graceful_degradation=True,
    )
    server = create_server(service, port=args.port)

    shutdown_started = threading.Event()

    def _graceful_shutdown(_signum: int, _frame: Any) -> None:
        if shutdown_started.is_set():
            return
        shutdown_started.set()
        print("\n收到停机信号：进入优雅排空模式，等待在途请求落盘后安全关闭...")
        service.begin_drain()

        def _stopper() -> None:
            service.wait_for_drain(timeout=10.0)
            server.shutdown()

        threading.Thread(target=_stopper, daemon=True, name="graceful-shutdown").start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _graceful_shutdown)
            except Exception:
                pass

    print(f"极客数码双视角客服控制台已启动：http://127.0.0.1:{server.server_port}")
    print("生产容灾兜底已激活：SQLite WAL + LLM 重试/熔断热备 + L3 自动转人工 + 优雅停机 + 2h 画像 Cron")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止")
    finally:
        service.close()
        server.server_close()


if __name__ == "__main__":
    main()
