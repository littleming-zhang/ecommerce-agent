"""agent/hooks.py — 轻量旁路事件总线（EventBus HookManager，F-006）。

架构职责划分：
- 同步拦截/风控裁决走 agent/guardrail.py（Fail-Closed，宁可拦下绝不放错）；
- 观测/埋点/落盘/告警走本模块 HookManager（Fail-Safe，任何观测插件报错绝不中断买家正常对话）。

扩展性设计：
- 统一按 "域.动作" 命名事件（如 turn.start / llm.before / llm.after / tool.before / tool.after / loop.error / turn.end）；
- 支持多播（同一事件挂多个独立插件）与通配符 "*" 订阅（自动捕获未来新增的任何事件）；
- 未来新加任意事件点只需调用 hooks.emit("new.event", ...)，本文件零改动。
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable


@dataclass(frozen=True)
class HookEvent:
    name: str
    session_id: str
    user_id: str
    timestamp: str
    payload: dict[str, Any] = field(default_factory=dict)


HookHandler = Callable[[HookEvent], None]


class HookManager:
    """极简事件总线：支持精确订阅、通配符 '*' 订阅与监听者故障隔离。"""

    def __init__(self) -> None:
        self._listeners: dict[str, list[HookHandler]] = defaultdict(list)

    def on(self, event_name: str, handler: HookHandler) -> None:
        """订阅指定事件名，或传入 '*' 订阅全生命周期全部事件。"""
        if handler not in self._listeners[event_name]:
            self._listeners[event_name].append(handler)

    def off(self, event_name: str, handler: HookHandler) -> None:
        """取消订阅。"""
        handlers = self._listeners.get(event_name)
        if handlers and handler in handlers:
            handlers.remove(handler)

    def emit(
        self,
        name: str,
        session_id: str,
        user_id: str,
        payload: dict[str, Any] | None = None,
    ) -> HookEvent:
        """发布事件并安全通知所有匹配的监听者（单个监听者异常绝不影响主流程或其他监听者）。"""
        event = HookEvent(
            name=name,
            session_id=session_id,
            user_id=user_id,
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            payload=dict(payload or {}),
        )

        # 精确监听者 + 通配符监听者（避免重复调用）
        targets: list[HookHandler] = list(self._listeners.get(name, ()))
        if name != "*":
            for wildcard_handler in self._listeners.get("*", ()):
                if wildcard_handler not in targets:
                    targets.append(wildcard_handler)

        for handler in targets:
            try:
                handler(event)
            except Exception:
                logging.warning("Hook 插件执行异常已隔离: event=%s handler=%r", name, handler, exc_info=True)

        return event
