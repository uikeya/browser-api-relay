"""OpenAI Vision image_url → 本地临时文件，透传给 gemini-webapi。"""

from __future__ import annotations

import base64
import logging
import mimetypes
import re
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .api.schemas import ChatMessage

logger = logging.getLogger("gemini_web_proxy.vision")

_DATA_URL = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.*)$", re.DOTALL)
_MAX_BYTES = 20 * 1024 * 1024


@dataclass
class TempImage:
    path: Path
    media_type: str


_EXT_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}


def _ext_for_mime(media_type: str) -> str:
    clean = (media_type or "").split(";")[0].strip().lower()
    return _EXT_BY_MIME.get(clean) or mimetypes.guess_extension(clean) or ".png"


def iter_image_urls(message: ChatMessage) -> list[str]:
    urls: list[str] = []
    if isinstance(message.content, list):
        for part in message.content:
            if isinstance(part, dict):
                if part.get("type") != "image_url":
                    continue
                iu = part.get("image_url")
                url = iu.get("url") if isinstance(iu, dict) else iu
            else:
                if getattr(part, "type", None) != "image_url":
                    continue
                iu = getattr(part, "image_url", None)
                url = getattr(iu, "url", None) if iu is not None else None
            if isinstance(url, str) and url.strip():
                urls.append(url.strip())
    return urls


async def materialize_images(messages: list[ChatMessage], limit: int = 8) -> list[TempImage]:
    """只取最后一轮 user 消息里的图。下载/解码到临时目录，用完请 cleanup。"""
    last = None
    for m in reversed(messages):
        if m.role == "user":
            last = m
            break
    if last is None:
        return []
    urls = iter_image_urls(last)[: max(1, limit)]
    out: list[TempImage] = []
    tmp_root = Path(tempfile.gettempdir()) / "gemini-web-proxy"
    tmp_root.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        for url in urls:
            try:
                item = await _materialize_one(client, url, tmp_root)
                if item:
                    out.append(item)
            except Exception as e:
                logger.warning("图片 materialize 失败 %s…：%s", url[:60], e)
    return out


async def _materialize_one(client: httpx.AsyncClient, url: str, tmp_root: Path) -> TempImage | None:
    m = _DATA_URL.match(url)
    if m:
        media_type, b64 = m.group(1), m.group(2)
        try:
            raw = base64.b64decode(b64, validate=False)
        except Exception as e:
            logger.warning("base64 解码失败：%s", e)
            return None
        if not raw:
            return None
        if len(raw) > _MAX_BYTES:
            logger.warning("base64 图片过大，丢弃：%s 字节", len(raw))
            return None
        ext = _ext_for_mime(media_type)
        path = tmp_root / f"{uuid.uuid4().hex}{ext}"
        path.write_bytes(raw)
        return TempImage(path=path, media_type=media_type)
    if not url.startswith(("http://", "https://")):
        logger.warning("不支持的图片地址：%s…", url[:40])
        return None
    resp = await client.get(url)
    resp.raise_for_status()
    raw = resp.content
    if len(raw) > _MAX_BYTES:
        logger.warning("图片过大，丢弃：%s 字节", len(raw))
        return None
    media_type = resp.headers.get("content-type", "").split(";")[0].strip()
    if not media_type.startswith("image/"):
        media_type = "image/png"
    ext = _ext_for_mime(media_type)
    path = tmp_root / f"{uuid.uuid4().hex}{ext}"
    path.write_bytes(raw)
    return TempImage(path=path, media_type=media_type)


def cleanup_images(images: list[TempImage]) -> None:
    for item in images:
        try:
            item.path.unlink(missing_ok=True)
        except Exception:
            pass
