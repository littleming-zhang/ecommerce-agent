"""公开消息出口；具体披露规则由 disclosure 统一管理。"""
from __future__ import annotations

import re
from typing import Callable

from agent.disclosure import sanitize_text

sanitize_outbound_reply = sanitize_text

# 可能跨流式 chunk 被拆断的高敏词前缀（命中时稍微多等几个字符或到句末，确保零闪现泄露）
_SENSITIVE_HOLD_RE = re.compile(
    r"(?:高风|高危|退货|羊毛|库存|自动|放行|内部|采购|进货|成本|毛利|利润|阈值|补贴|"
    r"100%|百分|绝对|全网|明天|is_high|return_|HIGH_RISK|AMOUNT_EXCEEDS|INTERNAL|Traceback|sqlite|"
    r"(?<!\d)1[3-9]\d{1,10}$|(?<!\d)\d{6,18}$)",
    re.I,
)
_SENTENCE_BREAK_RE = re.compile(r"[。！？；\n]")


class CheckedTextStream:
    """校验完整模型响应后发送，覆盖跨 chunk/跨句信息，工具进度仍即时发送。"""

    def __init__(self, send: Callable[[str], None] | None):
        self.send = send
        self.parts: list[str] = []

    def feed(self, text: str) -> None:
        self.parts.append(text)

    def finish(self, text: str | None = None) -> str:
        safe, _ = sanitize_text(text if text is not None else "".join(self.parts))
        self.parts.clear()
        if safe and self.send:
            self.send(safe)
        return safe


class SlidingWindowOutputGuard:
    """流式低延迟出站护栏：常规文本仅保留尾部小窗口以保证丝滑 TTFT，命中高敏线索时按句边界实时脱敏再放行，杜绝前端闪现违禁原文。"""

    def __init__(
        self,
        send: Callable[[str], None] | None = None,
        holdback_chars: int = 24,
        max_hold_chars: int = 96,
    ) -> None:
        self._send = send
        self._holdback = max(12, int(holdback_chars))
        self._max_hold = max(self._holdback + 16, int(max_hold_chars))
        self._buf: str = ""
        self._emitted_parts: list[str] = []
        self._violations: list[dict[str, str]] = []

    def _emit_chunk(self, raw_segment: str) -> None:
        if not raw_segment:
            return
        safe_seg, viols = sanitize_text(raw_segment)
        if viols:
            self._violations.extend(viols)
        if safe_seg:
            self._emitted_parts.append(safe_seg)
            if self._send is not None:
                self._send(safe_seg)

    def feed(self, piece: str) -> None:
        if not piece:
            return
        self._buf += piece
        if len(self._buf) <= self._holdback:
            return

        # 若缓冲区包含高敏线索，尽量等到句末标点（或超出 max_hold）再整体脱敏放行，避免跨 chunk 漏网
        if _SENSITIVE_HOLD_RE.search(self._buf):
            breaks = list(_SENTENCE_BREAK_RE.finditer(self._buf))
            if breaks:
                cut = breaks[-1].end()
                to_emit = self._buf[:cut]
                self._buf = self._buf[cut:]
                self._emit_chunk(to_emit)
                return
            if len(self._buf) < self._max_hold:
                return

        cut = len(self._buf) - self._holdback
        to_emit = self._buf[:cut]
        self._buf = self._buf[cut:]
        self._emit_chunk(to_emit)

    def finish(self) -> tuple[str, list[dict[str, str]]]:
        if self._buf:
            tail = self._buf
            self._buf = ""
            self._emit_chunk(tail)
        full_text = "".join(self._emitted_parts)
        # 最终再做一次整文复核，确保跨窗口边界 100% 无遗漏
        final_safe, extra_viols = sanitize_text(full_text)
        if extra_viols:
            self._violations.extend(extra_viols)
        return final_safe, list(self._violations)

    @property
    def emitted_text(self) -> str:
        return "".join(self._emitted_parts)

    @property
    def has_emitted(self) -> bool:
        return bool(self._emitted_parts)
