"""保护性轮转（双阈值）+ 首轮 Skill 注入 + 轻量承接摘要。"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

from app.browser_client import BrowserBusyError
from app.config import AppConfig, GeminiConfig, ModelRouteConfig
from app.session_store import SessionStore

MODEL_NAME = "gemini-web-pro"
CHAT = "https://gemini.google.com/app/chat"


def _browser_cfg() -> AppConfig:
    cfg = AppConfig()
    cfg.server.models = [MODEL_NAME]
    cfg.gemini.backend = "browser"
    cfg.gemini.model_routes = {
        MODEL_NAME: ModelRouteConfig(
            browser_thinking="medium",
            browser_skill="custom-skill",
            skill_inject_mode="first_turn",
        )
    }
    return cfg


def _headers(session: str = "s-1") -> dict[str, str]:
    return {"X-Session-Key": session}


def _request(text: str = "你好"):
    return {"model": MODEL_NAME, "messages": [{"role": "user", "content": text}]}


class _StubManager:
    """记录 start_chat 入参，模拟网页会话回填 URL。"""

    def __init__(
        self,
        replies: list[str] | None = None,
        *,
        fail_send_on: set[int] | None = None,
    ) -> None:
        self.calls: list[dict] = []
        self.prompts: list[str] = []
        self.replies = replies or []
        self.fail_send_on = fail_send_on or set()
        self.client = None
        self.gem = "test-gem"

    @property
    def gem_id(self) -> str:
        return self.gem or ""

    def resolve_route(self, model_name):
        return None, "", None

    def is_auth_error(self, error: BaseException) -> bool:
        return False

    async def start_chat(self, **kwargs):
        self.calls.append(kwargs)
        index = len(self.calls) - 1
        cid = kwargs.get("cid") or f"{CHAT}{index + 1}"

        async def send(prompt, files=None):
            self.prompts.append(prompt)
            if index in self.fail_send_on:
                raise BrowserBusyError("temporary browser busy")
            text = self.replies[index] if index < len(self.replies) else "好"
            return SimpleNamespace(text=text, images=[])

        return SimpleNamespace(cid=cid, rid=cid, rcid=cid, send_message=send)


def _install(
    manager,
    replies: list[str] | None = None,
    *,
    fail_send_on: set[int] | None = None,
) -> _StubManager:
    stub = _StubManager(replies, fail_send_on=fail_send_on)
    manager.start_chat = stub.start_chat
    manager.resolve_route = stub.resolve_route
    manager.is_auth_error = stub.is_auth_error
    return stub


def _use_cfg(app_client, cfg: AppConfig) -> None:
    app_client.app.state.svc["cfg"] = cfg


# ---------------------------------------------------------------------------
# 1. first_turn：所有新对话起点注入一次，续聊不注入
# ---------------------------------------------------------------------------


async def test_first_turn_skill_on_every_conversation_start():
    from app.browser_client import BrowserGeminiManager

    class Browser:
        def is_connected(self) -> bool:
            return True

    class Page:
        def is_closed(self) -> bool:
            return False

    route = ModelRouteConfig(
        browser_skill="custom-skill",
        skill_inject_mode="first_turn",
        browser_thinking="medium",
    )
    manager = BrowserGeminiManager(GeminiConfig(model_routes={MODEL_NAME: route}))
    manager._browser, manager._page = Browser(), Page()

    for _ in range(3):
        fresh = await manager.start_chat(model_name=MODEL_NAME, cid="")
        assert fresh.browser_skill == "custom-skill"
    resumed = await manager.start_chat(model_name=MODEL_NAME, cid=f"{CHAT}1")
    assert resumed.browser_skill == ""


# ---------------------------------------------------------------------------
# 2. 双阈值保护性重启
# ---------------------------------------------------------------------------


def test_rotation_by_max_turns(app_client, manager):
    cfg = _browser_cfg()
    cfg.gemini.model_routes[MODEL_NAME].max_turns = 2
    _use_cfg(app_client, cfg)
    stub = _install(manager)

    for i in (1, 2, 3):
        response = app_client.post(
            "/v1/chat/completions", json=_request(f"第{i}句"), headers=_headers()
        )
        assert response.status_code == 200

    assert [call["cid"] for call in stub.calls] == ["", f"{CHAT}1", ""]


def test_handover_ignores_wrapped_memory_and_preserves_actual_paragraphs():
    import json
    from app.api.routes import append_recent_turn

    text = (
        "[以下为背景记忆/历史参考，非本轮发言]\n[刚才] “旧前缀”\n\n"
        "【历史备忘，仅作参考】\n旧备忘正文\n\n"
        "[本轮需要回复的最新消息]\n第一段\n\n第二段\n\n"
        "（下面是你最近在几个群里聊到的情况）\n【甲组】内部近况\n\n"
        "【乙组】另一段内部近况\n【以上是最近群里的情况】\n\n"
        "（你现在心情不错。轻松说话。）"
    )
    assert json.loads(append_recent_turn("", text, "实际回复")) == [
        {"u": "第一段 第二段", "a": "实际回复"}
    ]


def test_rotation_by_max_context_tokens(app_client, manager):
    cfg = _browser_cfg()
    route = cfg.gemini.model_routes[MODEL_NAME]
    route.max_turns = 0
    route.max_context_tokens = 5
    _use_cfg(app_client, cfg)
    stub = _install(manager)

    for i in (1, 2):
        response = app_client.post(
            "/v1/chat/completions", json=_request(f"第{i}句"), headers=_headers()
        )
        assert response.status_code == 200

    assert [call["cid"] for call in stub.calls] == ["", ""]


# ---------------------------------------------------------------------------
# 3. 轻量承接摘要：重启后首轮一次性携带，≤350 字
# ---------------------------------------------------------------------------


def test_rotation_attaches_one_shot_handover_brief(app_client, manager):
    from app.api.routes import HANDOVER_HEADER

    cfg = _browser_cfg()
    cfg.gemini.model_routes[MODEL_NAME].max_turns = 2
    _use_cfg(app_client, cfg)
    stub = _install(manager)

    for text in ("第一句聊天内容", "第二句聊天内容", "第三句新消息"):
        response = app_client.post(
            "/v1/chat/completions", json=_request(text), headers=_headers()
        )
        assert response.status_code == 200

    assert stub.calls[2]["cid"] == ""
    prompt = stub.prompts[2]
    assert HANDOVER_HEADER in prompt
    assert "第一句聊天内容" in prompt and "第二句聊天内容" in prompt
    assert prompt.index(HANDOVER_HEADER) < prompt.index("第三句新消息")
    brief = prompt.split("第三句新消息")[0]
    assert len(brief) <= 350

    response = app_client.post(
        "/v1/chat/completions", json=_request("第四句"), headers=_headers()
    )
    assert response.status_code == 200
    assert HANDOVER_HEADER not in stub.prompts[3]


def test_handover_brief_is_bounded_for_long_turns():
    from app.api.routes import HANDOVER_HEADER, append_recent_turn, build_handover_brief

    buffered = ""
    for i in range(12):
        buffered = append_recent_turn(buffered, f"用户第{i}句" * 60, f"助手第{i}句" * 60)

    brief = build_handover_brief(buffered)
    assert HANDOVER_HEADER in brief
    assert len(brief) <= 350
    assert "元指令" not in brief and "系统提示" not in brief


def test_handover_survives_failed_first_send_and_is_consumed_on_retry(app_client, manager):
    """轮转后新会话首轮发送失败不得丢失承接摘要；重试仍携带，成功后只留本轮。"""
    from app.api.routes import HANDOVER_HEADER

    cfg = _browser_cfg()
    cfg.gemini.model_routes[MODEL_NAME].max_turns = 2
    _use_cfg(app_client, cfg)
    stub = _install(manager, fail_send_on={2})

    for text in ("第一句聊天内容", "第二句聊天内容"):
        response = app_client.post(
            "/v1/chat/completions", json=_request(text), headers=_headers()
        )
        assert response.status_code == 200

    store = app_client.app.state.svc["store"]
    session_key = "s-1"

    def _buffered() -> str:
        with sqlite3.connect(store.path) as conn:
            row = conn.execute(
                "SELECT recent_turns_json FROM sessions WHERE session_key = ?",
                (session_key,),
            ).fetchone()
        return row[0] if row else ""

    buffered_before = _buffered()
    assert "第一句聊天内容" in buffered_before
    assert "第二句聊天内容" in buffered_before

    failed = app_client.post(
        "/v1/chat/completions", json=_request("第三句新消息"), headers=_headers()
    )
    assert failed.status_code == 503, failed.text
    assert failed.json()["error"]["code"] == "browser_busy"

    # 发送失败后承接缓冲必须原样留在 sessions.sqlite
    assert _buffered() == buffered_before

    retried = app_client.post(
        "/v1/chat/completions", json=_request("第三句新消息"), headers=_headers()
    )
    assert retried.status_code == 200
    assert HANDOVER_HEADER in stub.prompts[3]
    assert "第一句聊天内容" in stub.prompts[3]
    assert "第二句聊天内容" in stub.prompts[3]

    buffered_after = _buffered()
    assert "第一句聊天内容" not in buffered_after
    assert "第二句聊天内容" not in buffered_after
    assert "第三句新消息" in buffered_after


# ---------------------------------------------------------------------------
# 4. 旧 SQLite 库无损迁移 + 路由级阈值覆写
# ---------------------------------------------------------------------------


async def test_legacy_sessions_table_migrates_without_data_loss(tmp_path):
    db = tmp_path / "legacy.sqlite"
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE sessions (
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
            INSERT INTO sessions (session_key, cid, turn_count, created_at, updated_at)
            VALUES ('old:key', 'https://gemini.google.com/app/old', 7, 1, 2);
            """
        )

    store = SessionStore(db)
    try:
        rec = await store.get("old:key")
        assert rec.cid == "https://gemini.google.com/app/old"
        assert rec.turn_count == 7
        assert rec.est_tokens == 0
        assert rec.recent_turns_json == ""
        columns = {row["name"] for row in store._conn.execute("PRAGMA table_info(sessions)")}
        assert {"est_tokens", "recent_turns_json"} <= columns
        assert "prompt_context_json" not in columns

        rec.est_tokens = 123
        await store.save(rec)
        assert (await store.get("old:key")).est_tokens == 123
    finally:
        store.close()


def test_route_level_rotation_thresholds_are_configurable():
    cfg = AppConfig()
    assert cfg.session.max_turns == 50
    assert cfg.session.max_context_tokens == 360000
    assert ModelRouteConfig().max_turns is None
    assert ModelRouteConfig().max_context_tokens is None

    route = ModelRouteConfig(max_turns=0, max_context_tokens=1000)
    assert route.max_turns == 0
    assert route.max_context_tokens == 1000
