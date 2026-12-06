"""跨场景共享记忆 shared_memory.json。"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any


_WS = re.compile(r"\s+")


def _normalize(text: str) -> str:
    # 去重时把所有空白去掉："喜欢 猫" 与 "喜欢猫" 视为同一条
    return _WS.sub("", (text or "")).lower()


class SharedMemory:
    def __init__(self, path: str | Path, max_entries: int = 200, dedup: bool = True) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_entries = max_entries
        self.dedup = dedup
        self._lock = asyncio.Lock()
        self._entries: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            self._entries = []
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            entries = data.get("entries", data) if isinstance(data, dict) else data
            if not isinstance(entries, list):
                entries = []
            self._entries = [
                {
                    "id": str(e.get("id") or uuid.uuid4()),
                    "timestamp": float(e.get("timestamp") or time.time()),
                    "source_session": str(e.get("source_session") or ""),
                    "content": str(e.get("content") or ""),
                }
                for e in entries
                if isinstance(e, dict) and str(e.get("content") or "").strip()
            ]
        except Exception:
            self._entries = []

    def _dump(self) -> None:
        self.path.write_text(
            json.dumps({"entries": self._entries}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    async def add(self, content: str, source_session: str = "") -> bool:
        content = (content or "").strip()
        if not content:
            return False
        async with self._lock:
            if self.dedup:
                key = _normalize(content)
                if any(_normalize(e["content"]) == key for e in self._entries):
                    return False
            self._entries.append(
                {
                    "id": uuid.uuid4().hex,
                    "timestamp": time.time(),
                    "source_session": source_session,
                    "content": content,
                }
            )
            if len(self._entries) > self.max_entries:
                # 保留最新的 max_entries 条
                self._entries = self._entries[-self.max_entries :]
            self._dump()
            return True

    async def delete(self, needle: str) -> int:
        """按内容精确/包含匹配删除，返回删除条数。"""
        needle_n = _normalize(needle)
        if not needle_n:
            return 0
        async with self._lock:
            before = len(self._entries)
            self._entries = [
                e
                for e in self._entries
                if needle_n not in _normalize(e["content"]) and needle_n != e["id"]
            ]
            deleted = before - len(self._entries)
            if deleted:
                self._dump()
            return deleted

    async def all(self) -> list[dict[str, Any]]:
        async with self._lock:
            return list(self._entries)

    async def clear(self) -> int:
        async with self._lock:
            n = len(self._entries)
            self._entries = []
            self._dump()
            return n

    def format_block(self, max_chars: int = 4000) -> str:
        """格式化为 [全局长期记忆] 块，拼在首轮消息前。"""
        if not self._entries:
            return ""
        lines = ["[全局长期记忆]"]
        used = len(lines[0])
        for e in reversed(self._entries):  # 最新在前
            line = f"- {e['content']}"
            if used + len(line) > max_chars:
                break
            lines.append(line)
            used += len(line)
        lines.append("[/全局长期记忆]")
        return "\n".join(lines)
