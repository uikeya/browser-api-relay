"""OpenAI 兼容接口：非流式 / 流式 / XML 清洗 / 记忆 / 自动轮转 / 会话隔离 / 浏览器错误恢复。"""

import json
from types import SimpleNamespace

import pytest


def _body(**kw):
    base = {
        "model": "gemini-web-pro",
        "messages": [{"role": "user", "content": "你好"}],
        "stream": False,
    }
    base.update(kw)
    return base


def test_models(app_client):
    r = app_client.get("/v1/models")
    assert r.status_code == 200
    ids = [m["id"] for m in r.json()["data"]]
    assert "gemini-web-pro" in ids


def test_health(app_client):
    r = app_client.get("/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_nonstream_basic(app_client, manager):
    r = app_client.post("/v1/chat/completions", json=_body())
    assert r.status_code == 200
    data = r.json()
    assert data["choices"][0]["message"]["content"] == "测试回复"
    assert data["object"] == "chat.completion"
    # 只发最后一轮，不重发历史
    assert manager.prompts[-1] == "你好"
    assert data["proxy_session"]


def test_incremental_only_last_user(app_client, manager):
    app_client.post(
        "/v1/chat/completions",
        json=_body(
            messages=[
                {"role": "system", "content": "系统说明"},
                {"role": "user", "content": "第一句"},
                {"role": "assistant", "content": "好"},
                {"role": "user", "content": "第二句"},
            ]
        ),
    )
    # 同一会话第二轮（指纹相同：同 system + 同首条 user）
    r2 = app_client.post(
        "/v1/chat/completions",
        json=_body(
            messages=[
                {"role": "system", "content": "系统说明"},
                {"role": "user", "content": "第一句"},
                {"role": "assistant", "content": "好"},
                {"role": "user", "content": "第三句"},
            ]
        ),
    )
    assert r2.status_code == 200
    texts = [p for p in manager.prompts]
    assert texts[-1].endswith("第三句") or texts[-1] == "第三句"
    assert "第一句" not in texts[-1]


def test_xml_stripped_and_memory_saved(app_client, manager, memory):
    manager.next_text = "好呀 <save_memory>用户爱吃白米饭</save_memory> <draw>鲸鱼</draw>"
    r = app_client.post("/v1/chat/completions", json=_body(stream=False))
    content = r.json()["choices"][0]["message"]["content"]
    assert "<save_memory>" not in content
    assert "<draw>" not in content
    assert content == "好呀"
    entries = memory._entries
    assert any("白米饭" in e["content"] for e in entries)


def test_stream_sse(app_client):
    r = app_client.post("/v1/chat/completions", json=_body(stream=True))
    assert r.status_code == 200
    assert "text/event-stream" in r.headers["content-type"]
    body = r.content.decode()
    assert body.startswith("data: ")
    assert "data: [DONE]" in body
    chunks = []
    for line in body.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            obj = json.loads(line[6:])
            delta = obj["choices"][0]["delta"].get("content")
            if delta:
                chunks.append(delta)
    assert "".join(chunks) == "测试回复"


def test_session_header_isolation(app_client, manager):
    r1 = app_client.post(
        "/v1/chat/completions",
        json=_body(),
        headers={"X-Session-Key": "group:111"},
    )
    r2 = app_client.post(
        "/v1/chat/completions",
        json=_body(),
        headers={"X-Session-Key": "direct:222"},
    )
    assert r1.json()["proxy_session"] == "group:111"
    assert r2.json()["proxy_session"] == "direct:222"
    assert manager.prompts[0] == "你好"
    assert manager.prompts[1] == "你好"


def test_50_turn_reset(app_client, manager, store, cfg):
    # conftest 里 max_turns=3
    headers = {"X-Session-Key": "reset-test"}
    for i in range(4):
        r = app_client.post("/v1/chat/completions", json=_body(), headers=headers)
        assert r.status_code == 200
        data = r.json()
        turn = data["proxy_turn"]
        if i < 3:
            assert turn == i + 1
        else:
            # 第 4 次：上一轮结束已达 3，先归档再开新会话，turn 重新从 1 开始
            assert turn == 1
            assert data["proxy_session"] == "reset-test"


def test_new_session_injects_memory(app_client, manager, memory):
    memory._entries.append(
        {"id": "x", "timestamp": 0, "source_session": "s", "content": "测试长期记忆条目"}
    )
    app_client.post(
        "/v1/chat/completions",
        json=_body(),
        headers={"X-Session-Key": "mem-inject"},
    )
    assert "测试长期记忆条目" in manager.prompts[0]
    assert "你好" in manager.prompts[0]


def test_existing_session_no_memory_reinject(app_client, manager, memory):
    memory._entries.append(
        {"id": "x", "timestamp": 0, "source_session": "s", "content": "不该重复注入"}
    )
    h = {"X-Session-Key": "no-again"}
    app_client.post("/v1/chat/completions", json=_body(), headers=h)
    app_client.post("/v1/chat/completions", json=_body(), headers=h)
    assert "不该重复注入" not in manager.prompts[-1]


def test_auth_required():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.routes import router
    from app.config import AppConfig
    from tests.conftest import FakeManager, NoopHooks
    from app.debouncer import Debouncer
    from app.official_fallback import OfficialFallback
    from app.session_store import SessionStore
    from app.shared_memory import SharedMemory
    import tempfile, pathlib

    tmp = pathlib.Path(tempfile.mkdtemp())
    cfg = AppConfig()
    cfg.server.api_keys = ["sk-test"]
    store = SessionStore(tmp / "s.sqlite", max_turns=50)
    mem = SharedMemory(tmp / "m.json")
    app = FastAPI()
    app.include_router(router)
    app.state.svc = {
        "cfg": cfg,
        "manager": FakeManager(),
        "store": store,
        "memory": mem,
        "debouncer": Debouncer(cfg.debounce),
        "webhooks": NoopHooks(cfg),
        "fallback": OfficialFallback(cfg.fallback),
        "locks": {},
    }
    client = TestClient(app, raise_server_exceptions=False)
    r0 = client.post("/v1/chat/completions", json=_body())
    assert r0.status_code == 401
    r1 = client.post(
        "/v1/chat/completions",
        json=_body(),
        headers={"Authorization": "Bearer sk-test"},
    )
    assert r1.status_code == 200
    r2 = client.post("/v1/chat/completions", json=_body(), headers={"x-api-key": "sk-test"})
    assert r2.status_code == 200
    store.close()


def test_gemini_image_appended(app_client, manager):
    manager.next_images = [SimpleNamespace(url="https://example.com/cat.png")]
    r = app_client.post("/v1/chat/completions", json=_body())
    content = r.json()["choices"][0]["message"]["content"]
    assert "![image](https://example.com/cat.png)" in content


def test_no_user_message_400(app_client):
    r = app_client.post(
        "/v1/chat/completions",
        json={"model": "gemini-web-pro", "messages": [{"role": "system", "content": "x"}]},
    )
    assert r.status_code == 400


def test_model_route_local_prompt_file_and_models_list(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.routes import router
    from app.config import AppConfig, ModelRouteConfig
    from app.debouncer import Debouncer
    from app.gemini_client import GeminiClientManager
    from app.official_fallback import OfficialFallback
    from app.session_store import SessionStore
    from app.shared_memory import SharedMemory
    from tests.conftest import FakeChat, NoopHooks

    pf = tmp_path / "custom.md"
    pf.write_text("你是简洁的技术助手", encoding="utf-8")

    cfg = AppConfig()
    cfg.gemini.model_routes = {
        "gemini-web-custom": ModelRouteConfig(gem_id="", prompt_file=str(pf)),
        "gemini-web-gem": ModelRouteConfig(gem_id="gem-route-123", prompt_file=""),
    }
    mgr = GeminiClientManager(cfg.gemini)
    sent_prompts: list[str] = []
    used_gems: list = []

    class DummyClient:
        running = True

        def start_chat(self, **kwargs):
            used_gems.append(kwargs.get("gem"))
            return FakeChat(
                type("M", (), {"prompts": sent_prompts, "files": [], "next_text": "好", "next_images": []})(),
                cid=kwargs.get("cid") or "c1",
                rid=kwargs.get("rid") or "r1",
                rcid=kwargs.get("rcid") or "rc1",
            )

    mgr.client = DummyClient()  # type: ignore[assignment]
    store = SessionStore(tmp_path / "s.sqlite", max_turns=50)
    mem = SharedMemory(tmp_path / "m.json")
    app = FastAPI()
    app.include_router(router)
    app.state.svc = {
        "cfg": cfg,
        "manager": mgr,
        "store": store,
        "memory": mem,
        "debouncer": Debouncer(cfg.debounce),
        "webhooks": NoopHooks(cfg),
        "fallback": OfficialFallback(cfg.fallback),
        "locks": {},
    }
    client = TestClient(app)

    m_ids = [m["id"] for m in client.get("/v1/models").json()["data"]]
    assert "gemini-web-custom" in m_ids
    assert "gemini-web-gem" in m_ids

    r1 = client.post(
        "/v1/chat/completions",
        json=_body(model="gemini-web-custom"),
        headers={"X-Session-Key": "custom-1"},
    )
    assert r1.status_code == 200
    assert "你是简洁的技术助手" in sent_prompts[0]
    assert used_gems[0] is None

    r2 = client.post(
        "/v1/chat/completions",
        json=_body(model="gemini-web-custom"),
        headers={"X-Session-Key": "custom-1"},
    )
    assert r2.status_code == 200
    assert "你是简洁的技术助手" not in sent_prompts[1]

    r3 = client.post(
        "/v1/chat/completions",
        json=_body(model="gemini-web-gem"),
        headers={"X-Session-Key": "gem-1"},
    )
    assert r3.status_code == 200
    assert used_gems[2] == "gem-route-123"
    store.close()


def test_confirmed_browser_limit_returns_429_for_stream_and_json(app_client, cfg, manager):
    from app.browser_client import BrowserLimitError

    cfg.gemini.backend = "browser"
    for code in ("browser_quota_exhausted", "browser_rate_limit"):
        manager.fail_with = BrowserLimitError(code)
        for streaming in (False, True):
            response = app_client.post(
                "/v1/chat/completions",
                json=_body(stream=streaming),
                headers={"X-Session-Key": f"limit-{code}-{streaming}"},
            )
            assert response.status_code == 429
            assert response.json()["error"]["code"] == code


def test_missing_conversation_default_preserves_binding(app_client, cfg, manager, store):
    from app.browser_client import BrowserConversationMissingError

    cfg.gemini.backend = "browser"
    url = "https://gemini.google.com/app/missing"
    key = "sess:missing-default"
    with store._conn:
        store._conn.execute(
            "INSERT INTO sessions (session_key, cid, rid, rcid, created_at, updated_at) VALUES (?, ?, ?, ?, 1, 1)",
            (key, url, url, url),
        )

    async def start_chat(**kwargs):
        raise BrowserConversationMissingError(kwargs["session_key"], url)

    manager.start_chat = start_chat
    response = app_client.post("/v1/chat/completions", json=_body(), headers={"X-Session-Key": key})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "browser_conversation_missing"
    assert store._conn.execute("SELECT cid FROM sessions WHERE session_key = ?", (key,)).fetchone()[0] == url
    assert store._conn.execute("SELECT COUNT(*) FROM session_archive WHERE reason='browser_conversation_missing'").fetchone()[0] == 0


def test_missing_conversation_rebind_success_and_same_key_reuse(app_client, cfg, manager, store):
    from app.browser_client import BrowserConversationMissingError

    cfg.gemini.backend = "browser"
    cfg.gemini.rebind_missing_conversation = True
    old = "https://gemini.google.com/app/old"
    new = "https://gemini.google.com/app/new"
    key = "sess:rebind-ok"
    with store._conn:
        store._conn.execute(
            "INSERT INTO sessions (session_key, cid, rid, rcid, created_at, updated_at) VALUES (?, ?, ?, ?, 1, 1)",
            (key, old, old, old),
        )

    calls = []

    async def start_chat(**kwargs):
        calls.append((kwargs["session_key"], kwargs["cid"]))
        if kwargs["cid"] == old:
            raise BrowserConversationMissingError(kwargs["session_key"], old)
        cid = kwargs["cid"] or new

        async def send(prompt, files=None):
            return SimpleNamespace(text="OK", images=[])

        return SimpleNamespace(send_message=send, cid=cid, rid=cid, rcid=cid)

    manager.start_chat = start_chat
    assert app_client.post("/v1/chat/completions", json=_body(), headers={"X-Session-Key": key}).status_code == 200
    assert app_client.post("/v1/chat/completions", json=_body(), headers={"X-Session-Key": key}).status_code == 200
    assert calls == [(key, old), (key, ""), (key, new)]
    assert store._conn.execute("SELECT COUNT(*) FROM session_archive WHERE reason='browser_conversation_missing'").fetchone()[0] == 1


def test_repeated_confirmed_losses_reuse_and_throttle(app_client, cfg, manager, store):
    from app.browser_client import BrowserConversationMissingError

    cfg.gemini.backend = "browser"
    cfg.gemini.rebind_missing_conversation = True
    store.max_turns = 50
    urls = [f"https://gemini.google.com/app/cycle-{i}" for i in range(4)]
    key = "sess:rebind-limit"
    with store._conn:
        store._conn.execute(
            "INSERT INTO sessions (session_key, cid, rid, rcid, created_at, updated_at) VALUES (?, ?, ?, ?, 1, 1)",
            (key, urls[0], urls[0], urls[0]),
        )
    lost = set()
    created = []

    async def start_chat(**kwargs):
        if kwargs["cid"] in lost:
            raise BrowserConversationMissingError(kwargs["session_key"], kwargs["cid"])
        cid = kwargs["cid"]
        if not cid:
            cid = urls[len(created) + 1]
            created.append(cid)

        async def send(prompt, files=None):
            return SimpleNamespace(text="OK", images=[])

        return SimpleNamespace(send_message=send, cid=cid, rid=cid, rcid=cid)

    manager.start_chat = start_chat

    def post():
        return app_client.post("/v1/chat/completions", json=_body(), headers={"X-Session-Key": key})

    assert post().status_code == 200
    assert created == []
    lost.add(urls[0])
    assert post().status_code == 200
    assert post().status_code == 200
    lost.add(urls[1])
    assert post().status_code == 200
    assert post().status_code == 200
    assert created == urls[1:3]
    lost.add(urls[2])
    for _ in range(3):
        response = post()
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "browser_rebind_cooldown"
    assert created == urls[1:3]
    assert store._conn.execute("SELECT cid FROM sessions WHERE session_key = ?", (key,)).fetchone()[0] == urls[2]
    assert store._conn.execute("SELECT COUNT(*) FROM session_archive WHERE reason='browser_conversation_missing'").fetchone()[0] == 2


def test_mismatched_missing_session_never_rebinds(app_client, cfg, manager, store):
    from app.browser_client import BrowserConversationMissingError

    cfg.gemini.backend = "browser"
    cfg.gemini.rebind_missing_conversation = True
    url = "https://gemini.google.com/app/key-mismatch"
    key = "sess:owner"
    with store._conn:
        store._conn.execute(
            "INSERT INTO sessions (session_key, cid, rid, rcid, created_at, updated_at) VALUES (?, ?, ?, ?, 1, 1)",
            (key, url, url, url),
        )

    async def start_chat(**kwargs):
        raise BrowserConversationMissingError("sess:other", url)

    manager.start_chat = start_chat
    response = app_client.post("/v1/chat/completions", json=_body(), headers={"X-Session-Key": key})
    assert response.status_code == 503
    assert store._conn.execute("SELECT cid FROM sessions WHERE session_key = ?", (key,)).fetchone()[0] == url
    assert store._conn.execute("SELECT COUNT(*) FROM session_archive").fetchone()[0] == 0


@pytest.mark.parametrize("failure", ["network", "timeout", "runtime"])
def test_transient_errors_do_not_rebuild_bound_session(app_client, cfg, manager, store, failure):
    import asyncio
    from app.browser_client import BrowserConnectionError

    cfg.gemini.backend = "browser"
    cfg.gemini.rebind_missing_conversation = True
    url = "https://gemini.google.com/app/transient"
    key = "sess:transient"
    with store._conn:
        store._conn.execute(
            "INSERT INTO sessions (session_key, cid, rid, rcid, created_at, updated_at) VALUES (?, ?, ?, ?, 1, 1)",
            (key, url, url, url),
        )
    calls = []

    async def start_chat(**kwargs):
        calls.append(kwargs["cid"])
        if failure == "network":
            raise BrowserConnectionError("disconnected")
        if failure == "timeout":
            raise asyncio.TimeoutError()
        raise RuntimeError("Upstream error")

    manager.start_chat = start_chat
    for _ in range(3):
        response = app_client.post("/v1/chat/completions", json=_body(), headers={"X-Session-Key": key})
        assert response.status_code in (502, 503, 504)
    assert calls == [url, url, url]
    assert store._conn.execute("SELECT cid FROM sessions WHERE session_key = ?", (key,)).fetchone()[0] == url
    assert store._conn.execute("SELECT COUNT(*) FROM session_archive").fetchone()[0] == 0
