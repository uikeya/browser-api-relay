"""可选降级：Google AI Studio 官方 OpenAI 兼容接口。

仅当网页版 Cookies 彻底失效（AuthError）或返回空且 on_empty 开启时使用。
发送完整 messages（官方 API 无服务端会话状态）。
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

import httpx

from .api.schemas import ChatCompletionRequest
from .config import FallbackConfig

logger = logging.getLogger("gemini_web_proxy.fallback")


class OfficialFallback:
    def __init__(self, cfg: FallbackConfig) -> None:
        self.cfg = cfg

    @property
    def available(self) -> bool:
        return self.cfg.enabled and bool(self.cfg.api_key)

    def should_take_over(self, error: BaseException | None, empty: bool) -> bool:
        if not self.available:
            return False
        if error is not None and self.cfg.on_auth_error:
            text = str(error).lower()
            if any(k in text for k in ("auth", "cookie", "1psid", "unauthorized", "permission")):
                return True
        if empty and self.cfg.on_empty:
            return True
        return False

    async def complete(self, body: ChatCompletionRequest) -> dict[str, Any]:
        url = self.cfg.base_url.rstrip("/") + "/chat/completions"
        payload = body.model_dump(exclude_none=True, exclude_unset=True)
        # 去掉本代理私有字段
        payload.pop("stream_options", None)
        headers = {
            "Authorization": f"Bearer {self.cfg.api_key}",
            "Content-Type": "application/json",
        }
        # 官方接口不支持假流式时也统一非流式拿全量，由上层决定怎么吐
        payload["stream"] = False
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        # 统一成本代理的响应形状
        model = data.get("model") or self.cfg.model
        content = ""
        try:
            content = data["choices"][0]["message"]["content"] or ""
        except Exception:
            pass
        return {
            "id": "chatcmpl-" + uuid.uuid4().hex,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": data.get("usage")
            or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            "proxy": "official-fallback",
        }
