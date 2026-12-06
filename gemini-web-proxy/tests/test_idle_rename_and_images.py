"""闲时对话改名（会话名+编号）与图片直传回归测试。"""

from __future__ import annotations

import base64
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from app.api.schemas import ChatMessage, ContentPartImage, ContentPartText, ImageURL
from app.browser_client import BrowserGeminiManager
from app.config import AppConfig, GeminiConfig, ModelRouteConfig
from app.session_store import SessionStore
from app.vision import iter_image_urls
from main import is_idle_for_rename, is_in_allowed_hours, run_idle_rename_once

PNG_1X1_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
PNG_DATA_URL = f"data:image/png;base64,{PNG_1X1_B64}"
MODEL_A = "gemini-web-pro"
CHAT_BASE = "https://gemini.google.com/app/chat"


def _browser_cfg() -> AppConfig:
    cfg = AppConfig()
    cfg.server.models = [MODEL_A]
    cfg.gemini.backend = "browser"
    cfg.gemini.model_routes = {
        MODEL_A: ModelRouteConfig(
            browser_thinking="medium",
            browser_model="hydrogen",
        )
    }
    return cfg


def _headers(*, session: str = "s-1", chat_name: str = "") -> dict[str, str]:
    h = {"X-Session-Key": session}
    if chat_name:
        h["X-Chat-Name"] = quote(chat_name)
    return h


class _CaptureManager:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.sent_files: list[list[str]] = []
        self.prompts: list[str] = []
        self.existed_during_send: list[bool] = []
        self.renamed: list[tuple[str, str]] = []
        self.idle: bool = True
        self.rename_result: bool = True
        self.rename_error: Exception | None = None
        self.client = None
        self.gem = None

    @property
    def gem_id(self) -> str:
        return ""

    def resolve_route(self, model_name):
        return None, "", None

    def is_auth_error(self, error: BaseException) -> bool:
        return False

    def is_idle(self) -> bool:
        return self.idle

    async def rename_conversation(self, cid: str, new_title: str) -> bool:
        if self.rename_error is not None:
            raise self.rename_error
        if not self.rename_result:
            return False
        self.renamed.append((cid, new_title))
        return True

    async def start_chat(self, **kwargs):
        self.calls.append(kwargs)
        idx = len(self.calls)
        cid = kwargs.get("cid") or f"{CHAT_BASE}{idx}"

        async def send(prompt, files=None):
            self.prompts.append(prompt)
            paths = list(files or [])
            self.sent_files.append(paths)
            self.existed_during_send.append(all(Path(p).is_file() for p in paths))
            return SimpleNamespace(text="收到图片啦", images=[])

        return SimpleNamespace(cid=cid, rid=cid, rcid=cid, send_message=send)


def _install(manager) -> _CaptureManager:
    stub = _CaptureManager()
    manager.start_chat = stub.start_chat
    manager.resolve_route = stub.resolve_route
    manager.is_auth_error = stub.is_auth_error
    manager.is_idle = stub.is_idle
    manager.rename_conversation = stub.rename_conversation
    return stub


# ---------------------------------------------------------------------------
# 1. 带图直传 Gemini 与临时文件清理
# ---------------------------------------------------------------------------


def test_iter_image_urls_supports_pydantic_models_and_dicts():
    msg_model = ChatMessage(
        role="user",
        content=[
            ContentPartText(type="text", text="看图"),
            ContentPartImage(type="image_url", image_url=ImageURL(url=PNG_DATA_URL)),
        ],
    )
    assert iter_image_urls(msg_model) == [PNG_DATA_URL]

    raw_msg = SimpleNamespace(
        content=[{"type": "image_url", "image_url": {"url": PNG_DATA_URL}}]
    )
    assert iter_image_urls(raw_msg) == [PNG_DATA_URL]


def test_route_forwards_images_and_cleans_temp_files(app_client, manager):
    cfg = _browser_cfg()
    app_client.app.state.svc["cfg"] = cfg
    stub = _install(manager)

    # 1) 图文直传
    req = {
        "model": MODEL_A,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看看这张图"},
                    {"type": "image_url", "image_url": {"url": PNG_DATA_URL}},
                ],
            }
        ],
    }
    resp = app_client.post(
        "/v1/chat/completions",
        json=req,
        headers=_headers(session="s-img-1", chat_name="设计讨论"),
    )
    assert resp.status_code == 200, resp.text
    assert len(stub.sent_files) == 1
    assert len(stub.sent_files[0]) == 1
    assert stub.sent_files[0][0].endswith(".png")
    assert stub.existed_during_send[0] is True
    assert not Path(stub.sent_files[0][0]).exists()

    # 2) 纯图片（无文字）自动补「请看图片」
    pure_img_req = {
        "model": MODEL_A,
        "messages": [
            {
                "role": "user",
                "content": [{"type": "image_url", "image_url": {"url": PNG_DATA_URL}}],
            }
        ],
    }
    resp2 = app_client.post(
        "/v1/chat/completions",
        json=pure_img_req,
        headers=_headers(session="s-img-2", chat_name="直接对话"),
    )
    assert resp2.status_code == 200, resp2.text
    assert len(stub.sent_files[1]) == 1
    assert "请看图片" in stub.prompts[1]
    assert not Path(stub.sent_files[1][0]).exists()


def test_route_rejects_undecodable_image_without_silently_dropping(app_client, manager):
    cfg = _browser_cfg()
    app_client.app.state.svc["cfg"] = cfg
    stub = _install(manager)

    bad_req = {
        "model": MODEL_A,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看图"},
                    {"type": "image_url", "image_url": {"url": "file:///etc/passwd"}},
                ],
            }
        ],
    }
    resp = app_client.post(
        "/v1/chat/completions",
        json=bad_req,
        headers=_headers(session="s-bad-img"),
    )
    assert resp.status_code == 400
    assert stub.calls == []


# ---------------------------------------------------------------------------
# 2. 闲时对话改名：编号分配、幂等、失败退避、闲时判定与 DOM 流程
# ---------------------------------------------------------------------------


async def test_session_store_enqueue_rename_sequence_and_retry(tmp_path):
    store = SessionStore(tmp_path / "rename.sqlite")
    try:
        t1 = await store.enqueue_rename(f"{CHAT_BASE}1", "sess:group:s1", "项目讨论")
        assert t1 is not None
        assert t1.target_title == "项目讨论 1"
        assert t1.status == "pending"

        # 同一 cid 幂等，不重复跳号
        t1_again = await store.enqueue_rename(f"{CHAT_BASE}1", "sess:group:s1", "项目讨论")
        assert t1_again is not None
        assert t1_again.target_title == "项目讨论 1"

        # 轮转开新对话，编号顺延为 2
        t2 = await store.enqueue_rename(f"{CHAT_BASE}2", "sess:group:s1", "项目讨论")
        assert t2 is not None
        assert t2.target_title == "项目讨论 2"

        # 不同会话名独立编号
        t_other = await store.enqueue_rename(f"{CHAT_BASE}3", "sess:group:s2", "设计评审")
        assert t_other is not None
        assert t_other.target_title == "设计评审 1"

        # 失败退避与最大重试次数
        await store.mark_rename_failed(f"{CHAT_BASE}1", "sidebar not ready", max_attempts=2)
        nxt = await store.next_pending_rename(now=t1.updated_at + 10, max_attempts=2, retry_backoff_sec=300)
        assert nxt is not None and nxt.cid == f"{CHAT_BASE}2"

        await store.mark_rename_done(f"{CHAT_BASE}2")
        await store.mark_rename_done(f"{CHAT_BASE}3")
        retry_t1 = await store.next_pending_rename(now=t1.updated_at + 400, max_attempts=2, retry_backoff_sec=300)
        assert retry_t1 is not None and retry_t1.cid == f"{CHAT_BASE}1" and retry_t1.attempts == 1

        await store.mark_rename_failed(f"{CHAT_BASE}1", "still missing", max_attempts=2)
        assert await store.next_pending_rename(now=t1.updated_at + 1000, max_attempts=2, retry_backoff_sec=300) is None
        tasks = {t.cid: t for t in await store.list_rename_tasks()}
        assert tasks[f"{CHAT_BASE}1"].status == "failed"
        assert tasks[f"{CHAT_BASE}2"].status == "done"
    finally:
        store.close()


def test_routes_enqueue_rename_from_header_and_persist_across_rotation(app_client, manager):
    cfg = _browser_cfg()
    cfg.gemini.model_routes[MODEL_A].max_turns = 1
    app_client.app.state.svc["cfg"] = cfg
    _install(manager)

    # 第 1 轮：带 X-Chat-Name
    r1 = app_client.post(
        "/v1/chat/completions",
        json={"model": MODEL_A, "messages": [{"role": "user", "content": "大家好"}]},
        headers=_headers(session="s-rn-1", chat_name="技术沙龙"),
    )
    assert r1.status_code == 200

    # 第 2 轮触发 max_turns=1 轮转开新对话，沿用已记录的 chat_name 自动顺延编号
    r2 = app_client.post(
        "/v1/chat/completions",
        json={"model": MODEL_A, "messages": [{"role": "user", "content": "新话题"}]},
        headers=_headers(session="s-rn-1"),
    )
    assert r2.status_code == 200

    admin = app_client.get("/admin/renames")
    assert admin.status_code == 200
    titles = sorted(t["target_title"] for t in admin.json()["tasks"])
    assert titles == ["技术沙龙 1", "技术沙龙 2"]


async def test_idle_rename_guard_and_execution(tmp_path):
    cfg = _browser_cfg()
    cfg.session.idle_rename.quiet_sec = 180
    cfg.session.idle_rename.allowed_hours = []
    store = SessionStore(tmp_path / "idle.sqlite")
    stub = _CaptureManager()
    svc = {
        "cfg": cfg,
        "store": store,
        "manager": stub,
        "logger": None,
        "active_requests": 0,
        "last_activity_at": 1000.0,
    }
    try:
        await store.enqueue_rename(f"{CHAT_BASE}1", "sess:group:s1", "技术沙龙")

        assert is_idle_for_rename(svc, now_mono=1100.0, now_hour=14) is False
        assert await run_idle_rename_once(svc, now_mono=1100.0, now_hour=14) == "busy"

        svc["active_requests"] = 1
        assert await run_idle_rename_once(svc, now_mono=1300.0, now_hour=14) == "busy"
        svc["active_requests"] = 0

        stub.idle = False
        assert await run_idle_rename_once(svc, now_mono=1300.0, now_hour=14) == "busy"
        stub.idle = True

        assert is_in_allowed_hours(23, [[23, 8]]) is True
        assert is_in_allowed_hours(3, [[23, 8]]) is True
        assert is_in_allowed_hours(12, [[23, 8]]) is False
        cfg.session.idle_rename.allowed_hours = [[23, 8]]
        assert await run_idle_rename_once(svc, now_mono=1300.0, now_hour=12) == "busy"

        assert await run_idle_rename_once(svc, now_mono=1300.0, now_hour=3) == "renamed"
        assert stub.renamed == [(f"{CHAT_BASE}1", "技术沙龙 1")]
        assert await run_idle_rename_once(svc, now_mono=1400.0, now_hour=3) == "empty"
    finally:
        store.close()


async def test_browser_manager_upload_and_rename_dom_flow(tmp_path):
    img = tmp_path / "sample.png"
    img.write_bytes(base64.b64decode(PNG_1X1_B64))

    class FakeLocator:
        def __init__(self, page, selector):
            self.page = page
            self.selector = selector

        @property
        def first(self):
            return self

        @property
        def last(self):
            return self

        def locator(self, sub):
            return FakeLocator(self.page, f"{self.selector} {sub}")

        async def count(self):
            return self.page.count_for(self.selector)

        async def is_visible(self):
            return self.page.count_for(self.selector) > 0

        async def wait_for(self, state="visible", timeout=5000):
            return None

        async def evaluate(self, script, arg=None, timeout=5000):
            if self.selector == ".ql-editor":
                return {"previews": self.page.preview_count, "generating": False, "uploading": False}
            return self.page.eval_for(self.selector, script)

        async def set_input_files(self, files):
            self.page.uploaded.extend(files)
            self.page.preview_count += len(files)

        async def fill(self, value):
            self.page.input_value = value

    class FakeKeyboard:
        async def press(self, key):
            return None

    class FakePage:
        def __init__(self):
            self.url = f"{CHAT_BASE}abc"
            self.closed = False
            self.upload_menu_open = False
            self.preview_count = 0
            self.uploaded: list[str] = []
            self.title = "默认旧标题"
            self.input_value = ""
            self.saved = False
            self.keyboard = FakeKeyboard()

        def is_closed(self):
            return self.closed

        def locator(self, selector):
            return FakeLocator(self, selector)

        async def evaluate(self, script, arg=None):
            return False

        def count_for(self, sel: str) -> int:
            if sel == "uploader-file-preview":
                return self.preview_count
            if "mat-spinner" in sel or "progressbar" in sel:
                return 0
            if "cdk-overlay" in sel or "at-mentions" in sel:
                return 0
            if 'input[type="file"]' in sel:
                return 1 if self.upload_menu_open else 0
            if "上传和工具" in sel:
                return 1
            if 'data-conversation-id="c_chatabc"' in sel:
                return 1
            if "actions-menu-button" in sel or "rename-button" in sel or "edit-title-dialog" in sel:
                return 1
            return 0

        def eval_for(self, sel: str, script: str):
            if "上传和工具" in sel:
                self.upload_menu_open = True
                return {"clicked": True}
            if "title-text" in script:
                return self.title
            if "save-button" in sel:
                self.title = self.input_value
                self.saved = True
                return True
            return {"clicked": True}

    class FakeCdpSession:
        async def send(self, method, params=None):
            if method == "Browser.getWindowForTarget":
                return {"windowId": 1, "bounds": {"windowState": "normal"}}
            return {}

        async def detach(self):
            return None

    class FakeContext:
        def __init__(self, page):
            self.pages = [page]

        async def new_cdp_session(self, page):
            return FakeCdpSession()

    class FakeBrowser:
        def is_connected(self):
            return True

    page = FakePage()
    mgr = BrowserGeminiManager(GeminiConfig(backend="browser"))
    mgr._browser = FakeBrowser()
    mgr._context = FakeContext(page)
    mgr._default_page = page

    await mgr._upload_files(page.locator(".ql-editor"), [str(img)], strict=False)
    assert page.uploaded == [str(img)]
    assert page.preview_count == 1

    ok = await mgr.rename_conversation(f"{CHAT_BASE}abc", "测试会话 1")
    assert ok is True
    assert page.saved is True
    assert page.title == "测试会话 1"

    page.saved = False
    ok_again = await mgr.rename_conversation(f"{CHAT_BASE}abc", "测试会话 1")
    assert ok_again is True
    assert page.saved is False

    mgr._active_sessions.add("sess:group:busy")
    assert await mgr.rename_conversation(f"{CHAT_BASE}abc", "测试会话 2") is False


@pytest.mark.parametrize("scenario", ["text", "two-images", "generating", "stuck", "late"])
async def test_new_browser_send_handles_only_this_composers_attachments(tmp_path, scenario):
    from playwright.async_api import async_playwright
    from app.browser_client import BrowserBusyError

    fixture = """
        <user-query><uploader-file-preview id="history">以前已发送的附件
            <button aria-label="Remove file" onclick="this.parentNode.remove()">×</button>
        </uploader-file-preview></user-query>
        <input-area-v2>
            <rich-textarea><div class="ql-editor" contenteditable="true">旧草稿</div></rich-textarea>
            <div class="file-preview-container">
                <gem-media-attachment class="gem-attachment-tile" data-file="stale-modern">
                    <gem-icon-button class="gem-attachment-close-button"><button onclick="this.closest('gem-media-attachment').remove()">×</button></gem-icon-button>
                </gem-media-attachment>
            </div>
            <uploader-file-preview data-file="stale-old"><button aria-label="Remove file" onclick="this.parentNode.remove()">×</button></uploader-file-preview>
            <input type="file" accept="image/*" multiple>
            <button class="send-button">Send</button>
        </input-area-v2>
        <script>
        const composer = document.querySelector('input-area-v2');
        composer.querySelector('input').onchange = e => {
            for (const file of e.target.files) {
                const card = document.createElement('uploader-file-preview');
                card.dataset.file = file.name;
                composer.append(card);
            }
        };
        composer.querySelector('.send-button').onclick = () => {
            window.sent = {
                files: [...composer.querySelectorAll('[data-file]')].map(el => el.dataset.file),
                text: composer.querySelector('[contenteditable]').textContent,
            };
            const turn = document.createElement('div');
            turn.className = 'conversation-container';
            const user = document.createElement('user-query');
            user.textContent = window.sent.text;
            for (const _ of window.sent.files) {
                const image = document.createElement('img');
                image.className = 'preview-image';
                user.append(image);
            }
            turn.append(user);
            turn.insertAdjacentHTML('beforeend', '<model-response><p class="markdown">fixture reply</p></model-response>');
            document.body.append(turn);
        };
        </script>
    """
    async with async_playwright() as pw:
        executable = Path(pw.chromium.executable_path)
        if not executable.is_file():
            chrome = Path(os.environ.get("ProgramFiles", "")) / "Google/Chrome/Application/chrome.exe"
            if os.name != "nt" or not chrome.is_file():
                pytest.skip("Chromium unavailable for composer DOM fixture")
            executable = chrome
        browser = await pw.chromium.launch(executable_path=str(executable))
        try:
            context = await browser.new_context()
            page = await context.new_page()
            url = f"{CHAT_BASE}fixture"
            await context.route(url, lambda route: route.fulfill(
                content_type="text/html; charset=utf-8", body=fixture,
            ))
            await page.goto(url)
            manager = BrowserGeminiManager(GeminiConfig())
            manager._context = context
            manager._page = page
            manager._browser = browser
            files = None
            if scenario == "two-images":
                files = []
                for name in ("first.png", "second.png"):
                    image = tmp_path / name
                    image.write_bytes(base64.b64decode(PNG_1X1_B64))
                    files.append(str(image))
            if scenario == "generating":
                await page.locator("input-area-v2").evaluate(
                    """el => el.insertAdjacentHTML('beforeend', '<gem-icon-button class="send-button stop"><button>Stop</button></gem-icon-button>')"""
                )
                with pytest.raises(BrowserBusyError):
                    await manager._send_in_browser(prompt="new message", gem_id=None, chat_url=url)
                assert await page.locator("input-area-v2 [data-file]").count() == 2
                assert await page.locator(".ql-editor").text_content() == "旧草稿"
            elif scenario == "stuck":
                await page.locator('uploader-file-preview[data-file] button').evaluate(
                    """el => { el.removeAttribute('aria-label'); el.onclick = () => { window.unsafeClick = true; }; }"""
                )
                with pytest.raises(RuntimeError, match="残留附件"):
                    await manager._send_in_browser(prompt="new message", gem_id=None, chat_url=url)
                assert not await page.evaluate("window.unsafeClick")
            elif scenario == "late":
                await page.locator(".ql-editor").evaluate(
                    """el => el.addEventListener('input', () => {
                        if (el.textContent === 'new message') el.closest('input-area-v2').insertAdjacentHTML(
                            'beforeend', '<uploader-file-preview data-file="late"></uploader-file-preview>');
                    })"""
                )
                with pytest.raises(RuntimeError, match="发送前页面、附件或按钮发生变化"):
                    await manager._send_in_browser(prompt="new message", gem_id=None, chat_url=url)
            else:
                reply, _ = await manager._send_in_browser(prompt="new message", gem_id=None, chat_url=url, files=files)
                assert reply == "fixture reply"
            assert await page.locator("#history").count() == 1
            assert await page.evaluate("window.sent") == (
                None if scenario in ("generating", "stuck", "late") else
                {"text": "new message", "files": ["first.png", "second.png"] if files else []}
            )
        finally:
            await browser.close()
