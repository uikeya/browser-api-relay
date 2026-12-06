"""群聊停顿攒段：同 session 缓冲多条请求，窗口结束后合并发一次 Gemini。

Disabled by default. Enable batching for configured session prefixes.
仅当 session_key 以 prefixes 开头时生效。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .config import DebounceConfig


@dataclass
class PendingRequest:
    id: str
    session_key: str
    text: str
    images_count: int = 0
    event: asyncio.Event = field(default_factory=asyncio.Event)
    # flush 后写入
    combined_text: str = ""
    is_last: bool = False
    skipped: bool = False


class Debouncer:
    def __init__(self, cfg: DebounceConfig) -> None:
        self.cfg = cfg
        self._buffers: dict[str, list[PendingRequest]] = {}
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._first_at: dict[str, float] = {}
        self._lock = asyncio.Lock()

    def applies(self, session_key: str) -> bool:
        if not self.cfg.enabled:
            return False
        return any(session_key.startswith(p) for p in self.cfg.prefixes)

    async def submit(self, session_key: str, text: str, images_count: int = 0) -> PendingRequest:
        """把一条请求放进缓冲，返回会在 flush 后被唤醒的句柄。"""
        req = PendingRequest(
            id=uuid.uuid4().hex,
            session_key=session_key,
            text=text,
            images_count=images_count,
        )
        async with self._lock:
            buf = self._buffers.setdefault(session_key, [])
            buf.append(req)
            now = time.monotonic()
            first = self._first_at.setdefault(session_key, now)
            # 重置计时器
            old = self._timers.get(session_key)
            if old:
                old.cancel()
            wait = max(0.1, self.cfg.wait_sec)
            max_left = max(0.1, self.cfg.max_sec - (now - first))
            delay = min(wait, max_left)
            loop = asyncio.get_running_loop()
            self._timers[session_key] = loop.call_later(delay, self._flush, session_key)
        return req

    def _flush(self, session_key: str) -> None:
        # 在事件循环线程里被 call_later 调用
        asyncio.get_running_loop().create_task(self.flush(session_key))

    async def flush(self, session_key: str) -> None:
        async with self._lock:
            buf = self._buffers.pop(session_key, None)
            timer = self._timers.pop(session_key, None)
            self._first_at.pop(session_key, None)
        if timer:
            timer.cancel()
        if not buf:
            return
        texts = [r.text for r in buf if r.text]
        combined = self.cfg.joiner.join(texts) if texts else ""
        for i, r in enumerate(buf):
            r.combined_text = combined
            r.is_last = i == len(buf) - 1
            r.skipped = (
                self.cfg.earlier_policy == "empty" and i != len(buf) - 1
            )
            r.event.set()

    async def wait(self, req: PendingRequest, timeout: float = 30) -> PendingRequest:
        try:
            await asyncio.wait_for(req.event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            req.combined_text = req.text
            req.is_last = True
            req.event.set()
        return req

    async def close(self) -> None:
        for t in self._timers.values():
            t.cancel()
        self._timers.clear()
        for key in list(self._buffers):
            await self.flush(key)
