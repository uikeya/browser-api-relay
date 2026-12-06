"""共享 fixtures。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.api.routes import router  # noqa: E402
from app.config import AppConfig  # noqa: E402
from app.debouncer import Debouncer  # noqa: E402
from app.official_fallback import OfficialFallback  # noqa: E402
from app.session_store import SessionStore  # noqa: E402
from app.shared_memory import SharedMemory  # noqa: E402
from app.webhooks import WebhookDispatcher  # noqa: E402


class FakeChat:
    def __init__(self, manager: "FakeManager", cid: str = "", rid: str = "", rcid: str = ""):
        self.geminiclient = None
        self.cid = cid
        self.rid = rid
        self.rcid = rcid
        self._manager = manager

    async def send_message(self, prompt: str, files=None, **kwargs):
        self._manager.prompts.append(prompt)
        self._manager.files.append(files)
        from types import SimpleNamespace

        imgs = self._manager.next_images
        return SimpleNamespace(text=self._manager.next_text, images=imgs)


class FakeManager:
    def __init__(self, text: str = "好的", images: list | None = None):
        self.client = None
        self.gem = "test-gem-id"
        self.next_text = text
        self.next_images = images or []
        self.prompts: list[str] = []
        self.files: list = []
        self.fail_with: Exception | None = None

    @property
    def gem_id(self) -> str:
        return self.gem or ""

    async def start_chat(self, **kwargs):
        chat = FakeChat(self, cid=kwargs.get("cid") or "", rid=kwargs.get("rid") or "", rcid=kwargs.get("rcid") or "")
        if self.fail_with:
            raise self.fail_with
        # 模拟网页版回填 cid
        if not chat.cid:
            chat.cid = "cid-new"
            chat.rid = "rid-new"
            chat.rcid = "rcid-new"
        self.last_chat = chat
        return chat

    @staticmethod
    def is_auth_error(e: BaseException) -> bool:
        return "auth" in str(e).lower() or "cookie" in str(e).lower()


class NoopHooks(WebhookDispatcher):
    async def dispatch(self, hits, session_key: str) -> None:
        return None


@pytest.fixture
def cfg() -> AppConfig:
    return AppConfig()


@pytest.fixture
def store(tmp_path: Path) -> SessionStore:
    s = SessionStore(tmp_path / "sessions.sqlite", max_turns=3)  # 测试用小阈值
    yield s
    s.close()


@pytest.fixture
def memory(tmp_path: Path) -> SharedMemory:
    return SharedMemory(tmp_path / "memory.json", max_entries=5, dedup=True)


@pytest.fixture
def manager() -> FakeManager:
    return FakeManager("测试回复")


@pytest.fixture
def app_client(manager: FakeManager, store: SessionStore, memory: SharedMemory, cfg: AppConfig):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(router)
    app.state.svc = {
        "cfg": cfg,
        "manager": manager,
        "store": store,
        "memory": memory,
        "debouncer": Debouncer(cfg.debounce),
        "webhooks": NoopHooks(cfg),
        "fallback": OfficialFallback(cfg.fallback),
        "locks": {},
    }
    client = TestClient(app, raise_server_exceptions=False)
    return client
