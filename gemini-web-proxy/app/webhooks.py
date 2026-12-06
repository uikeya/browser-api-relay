"""<draw> 本地 Webhook 分发。"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

import httpx

from .config import AppConfig
from .xml_tools import XmlResult

logger = logging.getLogger("gemini_web_proxy.webhook")


class WebhookDispatcher:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self._tasks: set[asyncio.Task] = set()

    async def dispatch(self, hits: XmlResult, session_key: str) -> None:
        xml = self.cfg.xml
        jobs: list[tuple[str, str]] = []
        for h in hits.by_tag("draw"):
            if xml.draw.webhook:
                jobs.append(("draw", h.content))
        if not jobs:
            return
        for kind, content in jobs:
            task = asyncio.create_task(self._post(kind, content, session_key))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        if not self.cfg.webhook.fire_and_forget:
            if self._tasks:
                await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _post(self, kind: str, content: str, session_key: str) -> None:
        url = self.cfg.xml.draw.webhook if kind == "draw" else ""
        if not url:
            return
        payload: dict[str, Any] = {
            "type": kind,
            "content": content,
            "session_key": session_key,
            "timestamp": int(time.time()),
            "id": uuid.uuid4().hex,
        }
        payload.update(self.cfg.webhook.extra or {})
        try:
            async with httpx.AsyncClient(timeout=self.cfg.webhook.timeout_sec) as client:
                resp = await client.post(url, json=payload)
                logger.info("webhook %s -> %s %s", kind, resp.status_code, url)
        except Exception as e:
            logger.warning("webhook %s 失败：%s", kind, e)

    async def close(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
