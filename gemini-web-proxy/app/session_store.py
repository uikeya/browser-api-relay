"""在 SQLite 持久化 Gemini 网页会话、发送记录和可选的轮次归档。"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


_MISSING_CONVERSATION = "browser_conversation_missing"
_REBIND_WINDOW_SECONDS = 120
_REBIND_WINDOW_LIMIT = 2


class BrowserRebindCooldownError(RuntimeError):
    """Too many confirmed missing conversations in a short period."""


def normalize_browser_conversation_url(url: str | None) -> str:
    """Return the stable Gemini conversation URL, or an empty string for other pages."""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return ""
    if parts.scheme != "https" or parts.netloc != "gemini.google.com":
        return ""
    path = parts.path.rstrip("/")
    if re.fullmatch(r"(?:/app|/gem/[A-Za-z0-9_-]+)/[A-Za-z0-9_-]+", path):
        return f"https://gemini.google.com{path}"
    return ""


@dataclass(frozen=True)
class PendingBrowserSend:
    request_id: str
    claimed_at: float
    target_id: str


@dataclass(frozen=True)
class RenameTask:
    cid: str
    session_key: str
    chat_name: str
    target_title: str
    status: str
    attempts: int
    last_error: str
    created_at: float
    updated_at: float


def sanitize_chat_name(raw: str) -> str:
    cleaned = re.sub(r"[\r\n\t\x00-\x1f]+", " ", str(raw or ""))
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned[:60]


@dataclass
class SessionRecord:
    session_key: str
    cid: str = ""
    rid: str = ""
    rcid: str = ""
    turn_count: int = 0
    est_tokens: int = 0
    recent_turns_json: str = ""
    prompt_context_json: str = ""
    chat_name: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    last_model: str = ""
    last_prompt_hash: str = ""
    archived: int = 0

    @property
    def has_web_session(self) -> bool:
        return bool(self.cid)

    def touch(self) -> None:
        self.updated_at = time.time()


class SessionStore:
    def __init__(self, path: str | Path, max_turns: int = 50, max_context_tokens: int = 0) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_turns = max_turns
        # 默认 0：保持旧调用方（测试/旧配置）不因水位意外轮转
        self.max_context_tokens = max_context_tokens
        self._lock = asyncio.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.create_function("gemini_conversation_url", 1, normalize_browser_conversation_url, deterministic=True)
        self._migrate()

    def _migrate(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_key TEXT PRIMARY KEY,
                    cid TEXT NOT NULL DEFAULT '',
                    rid TEXT NOT NULL DEFAULT '',
                    rcid TEXT NOT NULL DEFAULT '',
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_model TEXT NOT NULL DEFAULT '',
                    last_prompt_hash TEXT NOT NULL DEFAULT '',
                    archived INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS session_archive (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_key TEXT NOT NULL,
                    cid TEXT, rid TEXT, rcid TEXT,
                    turn_count INTEGER,
                    archived_at REAL NOT NULL,
                    reason TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS prompt_context_deliveries (
                    session_key TEXT PRIMARY KEY,
                    cid TEXT NOT NULL,
                    context_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS browser_sends (
                    session_key TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    awaiting_url INTEGER NOT NULL,
                    claimed_at REAL NOT NULL DEFAULT 0,
                    target_id TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (session_key, request_id)
                );
                CREATE INDEX IF NOT EXISTS browser_sends_awaiting_url
                    ON browser_sends(session_key) WHERE awaiting_url = 1;
                CREATE TABLE IF NOT EXISTS chat_title_seq (
                    chat_name TEXT PRIMARY KEY,
                    next_seq INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rename_tasks (
                    cid TEXT PRIMARY KEY,
                    session_key TEXT NOT NULL,
                    chat_name TEXT NOT NULL,
                    target_title TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS rename_tasks_pending
                    ON rename_tasks(status, updated_at);
                """
            )
            self._conn.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(browser_sends)")}
            if "claimed_at" not in columns:
                self._conn.execute("ALTER TABLE browser_sends ADD COLUMN claimed_at REAL NOT NULL DEFAULT 0")
            if "target_id" not in columns:
                self._conn.execute("ALTER TABLE browser_sends ADD COLUMN target_id TEXT NOT NULL DEFAULT ''")
            if "prompt_context_json" not in columns:
                self._conn.execute("ALTER TABLE browser_sends ADD COLUMN prompt_context_json TEXT NOT NULL DEFAULT ''")
            session_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(sessions)")}
            if "est_tokens" not in session_columns:
                self._conn.execute("ALTER TABLE sessions ADD COLUMN est_tokens INTEGER NOT NULL DEFAULT 0")
            if "recent_turns_json" not in session_columns:
                self._conn.execute(
                    "ALTER TABLE sessions ADD COLUMN recent_turns_json TEXT NOT NULL DEFAULT ''"
                )
            if "chat_name" not in session_columns:
                self._conn.execute(
                    "ALTER TABLE sessions ADD COLUMN chat_name TEXT NOT NULL DEFAULT ''"
                )

    async def get(self, session_key: str) -> SessionRecord:
        async with self._lock:
            row = self._conn.execute(
                """
                SELECT sessions.*, COALESCE(delivery.context_json, '') AS prompt_context_json
                FROM sessions
                LEFT JOIN prompt_context_deliveries AS delivery
                    ON delivery.session_key = sessions.session_key AND delivery.cid = sessions.cid
                WHERE sessions.session_key = ?
                """, (session_key,),
            ).fetchone()
            if row is None:
                return SessionRecord(session_key=session_key)
            return SessionRecord(**dict(row))

    async def browser_send_state(self, session_key: str, request_id: str) -> tuple[bool, bool]:
        """Return whether this message was claimed and whether a first send lacks a URL."""
        async with self._lock:
            seen, unresolved = self._conn.execute(
                """
                SELECT EXISTS (SELECT 1 FROM browser_sends WHERE session_key = ? AND request_id = ?),
                       EXISTS (SELECT 1 FROM browser_sends WHERE session_key = ? AND awaiting_url = 1)
                """,
                (session_key, request_id, session_key),
            ).fetchone()
            return bool(seen), bool(unresolved)

    async def record_browser_send(
        self, session_key: str, request_id: str, *, awaiting_url: bool, target_id: str = "",
        prompt_context_json: str = "",
    ) -> bool:
        """Claim a message before the browser send, including across process restarts."""
        async with self._lock:
            with self._conn:
                claimed = self._conn.execute(
                    """
                    INSERT INTO browser_sends (session_key, request_id, awaiting_url, claimed_at, target_id, prompt_context_json)
                    VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(session_key, request_id) DO NOTHING
                    """,
                    (session_key, request_id, int(awaiting_url), time.time(), target_id, prompt_context_json),
                )
                return claimed.rowcount == 1

    async def browser_pending_sends(self, session_key: str) -> list[PendingBrowserSend]:
        async with self._lock:
            rows = self._conn.execute(
                """
                SELECT request_id, claimed_at, target_id FROM browser_sends
                WHERE session_key = ? AND awaiting_url = 1
                ORDER BY claimed_at, request_id
                """,
                (session_key,),
            )
            return [PendingBrowserSend(**dict(row)) for row in rows]

    async def expire_browser_send(self, session_key: str, request_id: str) -> None:
        """Unblock subsequent requests while preserving this receipt for deduplication."""
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE browser_sends SET awaiting_url = 0 WHERE session_key = ? AND request_id = ?",
                    (session_key, request_id),
                )

    async def release_browser_send(self, session_key: str, request_id: str) -> None:
        """Release a claim after the browser confirms that dispatch never began."""
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    "DELETE FROM browser_sends WHERE session_key = ? AND request_id = ?",
                    (session_key, request_id),
                )

    def _save_record(self, rec: SessionRecord) -> None:
        self._conn.execute(
            """
            INSERT INTO sessions (
                session_key, cid, rid, rcid, turn_count, est_tokens, recent_turns_json, chat_name,
                created_at, updated_at, last_model, last_prompt_hash, archived
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_key) DO UPDATE SET
                cid=excluded.cid, rid=excluded.rid, rcid=excluded.rcid,
                turn_count=excluded.turn_count, est_tokens=excluded.est_tokens,
                recent_turns_json=excluded.recent_turns_json,
                chat_name=CASE WHEN excluded.chat_name != '' THEN excluded.chat_name ELSE sessions.chat_name END,
                updated_at=excluded.updated_at,
                last_model=excluded.last_model, last_prompt_hash=excluded.last_prompt_hash,
                archived=excluded.archived
            """,
            (rec.session_key, rec.cid, rec.rid, rec.rcid, rec.turn_count,
             rec.est_tokens, rec.recent_turns_json, rec.chat_name,
             rec.created_at, rec.updated_at, rec.last_model, rec.last_prompt_hash,
             rec.archived),
        )
        if rec.cid and rec.prompt_context_json:
            self._conn.execute(
                """
                INSERT INTO prompt_context_deliveries (session_key, cid, context_json) VALUES (?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET cid=excluded.cid, context_json=excluded.context_json
                """, (rec.session_key, rec.cid, rec.prompt_context_json),
            )

    async def save(self, rec: SessionRecord, *, browser_request_id: str | None = None) -> None:
        rec.touch()
        async with self._lock:
            with self._conn:
                self._save_record(rec)
                if browser_request_id is not None and rec.cid:
                    self._conn.execute(
                        "UPDATE browser_sends SET awaiting_url = 0 WHERE session_key = ? AND request_id = ?",
                        (rec.session_key, browser_request_id),
                    )

    def _browser_url_retired_or_shared(self, session_key: str, url: str) -> bool:
        retired = self._conn.execute(
            "SELECT 1 FROM session_archive WHERE reason IN ('browser_url_conflict', ?) "
            "AND gemini_conversation_url(cid) = ? LIMIT 1",
            (_MISSING_CONVERSATION, url),
        ).fetchone()
        if retired:
            return True
        shared = self._conn.execute(
            "SELECT 1 FROM sessions WHERE session_key != ? "
            "AND gemini_conversation_url(cid) = ? LIMIT 1",
            (session_key, url),
        ).fetchone()
        if shared:
            self._conn.execute(
                "INSERT INTO session_archive (session_key, cid, rid, rcid, turn_count, archived_at, reason) VALUES (?, ?, '', '', 0, ?, 'browser_url_conflict')",
                (session_key, url, time.time()),
            )
            return True
        return False

    async def browser_url_conflicted(self, session_key: str, url: str) -> bool:
        url = normalize_browser_conversation_url(url)
        if not session_key or not url:
            return False
        async with self._lock:
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                return self._browser_url_retired_or_shared(session_key, url)

    async def bind_strict_browser_url(self, rec: SessionRecord, url: str, request_id: str) -> bool:
        """Bind a browser URL atomically or retire it and release this request's pending flag."""
        url = normalize_browser_conversation_url(url)
        if not rec.session_key or not url:
            raise ValueError("A session key and browser URL are required")
        async with self._lock:
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                current = self._conn.execute(
                    "SELECT cid FROM sessions WHERE session_key = ?", (rec.session_key,),
                ).fetchone()
                existing_url = current["cid"] if current else ""
                if existing_url and normalize_browser_conversation_url(existing_url) != url:
                    return False
                if self._browser_url_retired_or_shared(rec.session_key, url):
                    if existing_url or not self._has_missing_browser_rebind(rec.session_key):
                        self._conn.execute(
                            "UPDATE browser_sends SET awaiting_url = 0 WHERE session_key = ? AND request_id = ?",
                            (rec.session_key, request_id),
                        )
                    return False
                # Old draw receipts include a hash of the stored URL string.
                rec.cid = rec.rid = rec.rcid = existing_url or url
                receipt = self._conn.execute(
                    "SELECT prompt_context_json FROM browser_sends WHERE session_key = ? AND request_id = ?",
                    (rec.session_key, request_id),
                ).fetchone()
                if receipt and receipt["prompt_context_json"]:
                    rec.prompt_context_json = receipt["prompt_context_json"]
                rec.touch()
                self._save_record(rec)
                self._conn.execute(
                    "UPDATE browser_sends SET awaiting_url = 0, prompt_context_json = '' WHERE session_key = ? AND request_id = ?",
                    (rec.session_key, request_id),
                )
                return True

    def rotation_reason(
        self,
        rec: SessionRecord,
        *,
        max_turns: int | None = None,
        max_context_tokens: int | None = None,
    ) -> str:
        """返回保护性轮转原因；空串表示无需轮转。"""
        turns = self.max_turns if max_turns is None else max_turns
        tokens = self.max_context_tokens if max_context_tokens is None else max_context_tokens
        if turns > 0 and rec.turn_count >= turns:
            return "max_turns"
        if tokens > 0 and rec.est_tokens >= tokens:
            return "max_context_tokens"
        return ""

    async def should_reset(
        self,
        rec: SessionRecord,
        *,
        max_turns: int | None = None,
        max_context_tokens: int | None = None,
    ) -> bool:
        return bool(
            self.rotation_reason(
                rec, max_turns=max_turns, max_context_tokens=max_context_tokens
            )
        )

    def _has_missing_browser_rebind(self, session_key: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM sessions WHERE session_key = ? AND cid = '' AND "
            "(SELECT reason FROM session_archive WHERE session_key = ? "
            "AND reason != 'browser_url_conflict' ORDER BY id DESC LIMIT 1) = ?",
            (session_key, session_key, _MISSING_CONVERSATION),
        ).fetchone() is not None

    async def has_missing_browser_rebind(self, session_key: str) -> bool:
        async with self._lock:
            return self._has_missing_browser_rebind(session_key)

    async def prepare_missing_browser_rebind(self, rec: SessionRecord, expected_url: str) -> bool:
        """Reserve a replacement for a confirmed missing bound URL."""
        expected = normalize_browser_conversation_url(expected_url)
        if not rec.session_key or not expected:
            return False
        async with self._lock:
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                stored = self._conn.execute(
                    "SELECT * FROM sessions WHERE session_key = ?", (rec.session_key,),
                ).fetchone()
                if stored is None or normalize_browser_conversation_url(stored["cid"]) != expected:
                    return False
                if self._conn.execute(
                    "SELECT 1 FROM browser_sends WHERE session_key = ? AND awaiting_url = 1 LIMIT 1",
                    (rec.session_key,),
                ).fetchone():
                    return False
                if self._browser_url_retired_or_shared(rec.session_key, expected):
                    return False
                now = time.time()
                recent = self._conn.execute(
                    "SELECT COUNT(*) FROM session_archive WHERE session_key = ? AND reason = ? "
                    "AND archived_at > ?",
                    (rec.session_key, _MISSING_CONVERSATION, now - _REBIND_WINDOW_SECONDS),
                ).fetchone()[0]
                if recent >= _REBIND_WINDOW_LIMIT:
                    raise BrowserRebindCooldownError(rec.session_key)
                self._archive_and_reset(SessionRecord(**dict(stored)), _MISSING_CONVERSATION, now)
            self._reset_record(rec, now)
            return True

    def _archive_and_reset(self, rec: SessionRecord, reason: str, now: float) -> None:
        self._conn.execute(
            """
            INSERT INTO session_archive (session_key, cid, rid, rcid, turn_count, archived_at, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (rec.session_key, rec.cid, rec.rid, rec.rcid, rec.turn_count, now, reason),
        )
        self._conn.execute(
            """
            UPDATE sessions
            SET cid='', rid='', rcid='', turn_count=0, est_tokens=0,
                archived=0, updated_at=?
            WHERE session_key=?
            """,
            (now, rec.session_key),
        )
        self._conn.execute("DELETE FROM prompt_context_deliveries WHERE session_key=?", (rec.session_key,))
        self._conn.execute(
            "UPDATE browser_sends SET awaiting_url = 0 WHERE session_key = ? AND awaiting_url = 1",
            (rec.session_key,),
        )
        if reason == _MISSING_CONVERSATION and rec.cid:
            canonical = normalize_browser_conversation_url(rec.cid) or rec.cid
            self._conn.execute(
                "UPDATE rename_tasks SET status='skipped', last_error='conversation_missing', updated_at=? "
                "WHERE cid=? AND status='pending'",
                (now, canonical),
            )

    @staticmethod
    def _reset_record(rec: SessionRecord, now: float) -> None:
        rec.cid = rec.rid = rec.rcid = ""
        rec.turn_count = 0
        rec.est_tokens = 0
        rec.prompt_context_json = ""
        # recent_turns_json 故意不清：作为一次性交接缓冲留给新对话首轮消费
        rec.archived = 0
        rec.updated_at = now

    async def archive_and_reset(self, rec: SessionRecord, reason: str = "max_turns") -> SessionRecord:
        """归档旧会话，清空网页版指针，开启新会话。"""
        async with self._lock:
            now = time.time()
            with self._conn:
                self._archive_and_reset(rec, reason, now)
            self._reset_record(rec, now)
        return rec

    async def list_sessions(self) -> list[SessionRecord]:
        async with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT 200"
            ).fetchall()
            return [SessionRecord(**dict(r)) for r in rows]

    async def enqueue_rename(self, cid: str, session_key: str, chat_name: str) -> RenameTask | None:
        """为已绑定的 Gemini 对话分配「群名/私聊名 编号」并登记待闲时改名任务（同 cid 幂等）。"""
        canonical = normalize_browser_conversation_url(cid)
        clean_name = sanitize_chat_name(chat_name)
        if not canonical or not clean_name:
            return None
        async with self._lock:
            now = time.time()
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                existing = self._conn.execute(
                    "SELECT * FROM rename_tasks WHERE cid = ?", (canonical,)
                ).fetchone()
                if existing is not None:
                    return RenameTask(**dict(existing))
                seq_row = self._conn.execute(
                    "SELECT next_seq FROM chat_title_seq WHERE chat_name = ?", (clean_name,)
                ).fetchone()
                seq = int(seq_row["next_seq"]) if seq_row is not None else 1
                self._conn.execute(
                    """
                    INSERT INTO chat_title_seq (chat_name, next_seq) VALUES (?, ?)
                    ON CONFLICT(chat_name) DO UPDATE SET next_seq = excluded.next_seq
                    """,
                    (clean_name, seq + 1),
                )
                target_title = f"{clean_name} {seq}"
                self._conn.execute(
                    """
                    INSERT INTO rename_tasks (
                        cid, session_key, chat_name, target_title, status,
                        attempts, last_error, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'pending', 0, '', ?, ?)
                    """,
                    (canonical, session_key, clean_name, target_title, now, now),
                )
                row = self._conn.execute(
                    "SELECT * FROM rename_tasks WHERE cid = ?", (canonical,)
                ).fetchone()
                return RenameTask(**dict(row))

    async def next_pending_rename(
        self,
        now: float | None = None,
        *,
        max_attempts: int = 5,
        retry_backoff_sec: float = 300.0,
    ) -> RenameTask | None:
        current = time.time() if now is None else now
        cutoff = current - max(0.0, float(retry_backoff_sec))
        async with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM rename_tasks
                WHERE status = 'pending' AND attempts < ?
                  AND (attempts = 0 OR updated_at <= ?)
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (max(1, int(max_attempts)), cutoff),
            ).fetchone()
            return RenameTask(**dict(row)) if row is not None else None

    async def mark_rename_done(self, cid: str) -> None:
        canonical = normalize_browser_conversation_url(cid) or cid
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE rename_tasks SET status='done', last_error='', updated_at=? WHERE cid=?",
                    (time.time(), canonical),
                )

    async def mark_rename_failed(self, cid: str, error: str, *, max_attempts: int = 5) -> None:
        canonical = normalize_browser_conversation_url(cid) or cid
        now = time.time()
        limit = max(1, int(max_attempts))
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE rename_tasks
                    SET attempts = attempts + 1,
                        status = CASE WHEN attempts + 1 >= ? THEN 'failed' ELSE 'pending' END,
                        last_error = ?,
                        updated_at = ?
                    WHERE cid = ?
                    """,
                    (limit, str(error or "")[:300], now, canonical),
                )

    async def list_rename_tasks(self, limit: int = 100) -> list[RenameTask]:
        async with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM rename_tasks ORDER BY updated_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [RenameTask(**dict(r)) for r in rows]

    async def delete(self, session_key: str) -> None:
        async with self._lock:
            with self._conn:
                self._conn.execute("DELETE FROM prompt_context_deliveries WHERE session_key=?", (session_key,))
                self._conn.execute("DELETE FROM sessions WHERE session_key=?", (session_key,))

    def close(self) -> None:
        self._conn.close()
