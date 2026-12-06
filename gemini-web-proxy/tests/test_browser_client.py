async def _no_overlays():
    pass


async def test_clear_uploaded_previews_waits_for_generation_to_finish(monkeypatch):
    import asyncio
    import time
    from types import SimpleNamespace
    import pytest
    from app.browser_client import BrowserBusyError
    from app.config import GeminiConfig

    now = 0.0

    async def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    manager = BrowserGeminiManager(GeminiConfig())
    states = iter([(True, 0), (True, 0), (False, 1), (False, 0)])

    async def composer_state(*args, **kwargs):
        generating, previews = next(states)
        return {"generating": generating, "previews": previews, "uploading": False}

    await manager._clear_uploaded_previews(SimpleNamespace(evaluate=composer_state))
    assert now > 0
    assert next(states, None) is None

    async def still_generating(*args, **kwargs):
        return {"generating": True, "previews": 0, "uploading": False}

    started = now
    with pytest.raises(BrowserBusyError, match="网页回复仍在生成"):
        await manager._clear_uploaded_previews(SimpleNamespace(evaluate=still_generating))
    assert 10 <= now - started < 10.5


async def test_draw_recovery_returns_stable_text_while_native_image_is_generating():
    import asyncio
    import os
    from playwright.async_api import async_playwright
    from app.browser_client import BrowserChatSession
    from app.config import GeminiConfig

    url = "https://gemini.google.com/app/recovery-fixture"
    draw = "[[draw]]1girl, smile[[/draw]]"
    html = f"""
        <user-query>history</user-query>
        <model-response><div class="markdown">old reply</div></model-response>
        <input-area-v2>
          <div class="ql-editor" contenteditable="true" role="textbox"></div>
          <button aria-label="Send">Send</button>
        </input-area-v2>
        <script>
          document.querySelector('button').onclick = () => {{
            document.body.insertAdjacentHTML('beforeend',
              '<div class="conversation-container"><user-query>请重新输出画图暗号</user-query>' +
              '<model-response><div class="markdown">{draw}</div><generated-image></generated-image>' +
              '</model-response></div><button aria-label="Stop">Stop</button>');
          }};
        </script>
    """
    chrome = os.path.join(os.environ.get("ProgramFiles", "C:/Program Files"), "Google/Chrome/Application/chrome.exe")
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=chrome, headless=True)
        try:
            page = await browser.new_page()
            await page.route(url, lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))
            await page.goto(url)
            manager = BrowserGeminiManager(GeminiConfig())
            manager._browser = browser
            manager._page = page
            manager._context = _FakeContext([page])
            manager._scope_pages["private"] = page
            manager._page_targets["private"] = "fixture"

            async def noop(*args, **kwargs):
                pass

            manager._restore_bound_conversation = noop
            manager._set_unload_guard = noop
            manager._select_model_and_thinking = noop
            manager._restore_minimized_window = noop
            manager._check_limit_notice = noop
            manager._clear_overlays = noop
            session = BrowserChatSession(
                manager, cid=url, browser_thinking="medium", scope="private",
                before_send=noop, on_conversation=noop,
            )
            result = await asyncio.wait_for(
                session.send_message("请重新输出画图暗号", reply_ready=lambda text: text == draw),
                timeout=5,
            )
            assert result.text == draw and result.generated_image
            assert await page.get_by_role("button", name="Stop").is_visible()
            assert url not in manager._uncertain_urls
        finally:
            await browser.close()


async def test_send_uses_one_trusted_browser_event_and_rejects_changed_page():
    from playwright.async_api import async_playwright
    from app.config import GeminiConfig
    import os
    async with async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.path.join(os.environ.get('ProgramFiles', 'C:/Program Files'), 'Google/Chrome/Application/chrome.exe'), headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('<div contenteditable="true">test</div><button aria-label="Send" onclick="if(event.isTrusted){window.sent=(window.sent||0)+1;setTimeout(()=>document.body.insertAdjacentHTML(\'beforeend\',\'<user-query>test</user-query>\'),300)}">Send</button>')
            manager = BrowserGeminiManager(GeminiConfig())
            manager._page = page
            from app.browser_client import _COMPOSER_DOM
            data = {'expected': 'about:blank', 'isNew': False, 'box': await page.locator('[contenteditable]').element_handle(), 'selectors': _COMPOSER_DOM, 'files': 0, 'prompt': 'test'}
            button = page.get_by_role('button', name='Send', exact=True)
            assert await manager._click_send_once(button, data)
            assert await page.evaluate('window.sent') == 1
            assert await page.locator('user-query').count() == 1, 'focus scope must remain active until asynchronous submission is acknowledged'
            data['expected'] = 'https://gemini.google.com/app/other'
            assert not await manager._click_send_once(button, data)
            assert await page.evaluate('window.sent') == 1
        finally:
            await browser.close()


async def test_trusted_send_rechecks_spa_identity_at_event_dispatch():
    from playwright.async_api import async_playwright
    from app.config import GeminiConfig
    from app.browser_client import _COMPOSER_DOM
    import os
    async with async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.path.join(os.environ.get('ProgramFiles', 'C:/Program Files'), 'Google/Chrome/Application/chrome.exe'), headless=True)
        try:
            page = await browser.new_page()
            await page.route('http://qa.invalid/**', lambda route: route.fulfill(body='<div contenteditable="true">test</div><button onclick="window.sent=(window.sent||0)+1">Send</button>'))
            await page.goto('http://qa.invalid/app/original')
            real = page.get_by_role('button', name='Send')
            class Button:
                def __init__(self, target): self.target = target
                async def evaluate(self, *args, **kwargs): return await self.target.evaluate(*args, **kwargs)
                async def element_handle(self): return Button(await self.target.element_handle())
                async def click(self, **kwargs):
                    await page.evaluate("history.pushState({}, '', '/app/changed')")
                    await self.target.click(**kwargs)
            manager = BrowserGeminiManager(GeminiConfig())
            manager._page = page
            data = {'expected':'http://qa.invalid/app/original','isNew':False,'box':await page.locator('[contenteditable]').element_handle(),'selectors':_COMPOSER_DOM,'files':0,'prompt':'test'}
            assert not await manager._click_send_once(Button(real), data)
            assert await page.evaluate('window.sent || 0') == 0
        finally:
            await browser.close()


async def _fake_background_page(manager):
    page = await manager._context.new_page()
    return page, str(id(page))


class _FakeCDPSession:
    async def send(self, method, params=None):
        if method == "Browser.getWindowForTarget":
            return {"windowId": 1, "bounds": {"windowState": "normal"}}
    async def detach(self): pass


class _FakeContext:
    def __init__(self, pages=()): self.pages = list(pages)
    async def new_cdp_session(self, page): return _FakeCDPSession()


from app.browser_client import BrowserGeminiManager


async def test_native_long_input_roundtrips_and_rejects_silent_loss():
    import pytest
    from app.config import GeminiConfig
    from app.browser_client import BrowserInputError
    class Box:
        text = ''
        async def focus(self): pass
        async def inner_text(self, **kwargs): return self.text
    box = Box()
    class Keyboard:
        drop = False
        async def insert_text(self, text): box.text = text[:-1] if self.drop else text
    class Page:
        keyboard = Keyboard()
    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = Page()
    prompt = ('中文材料🙂\n下一段\n\n' * 4000).strip()
    await manager._insert_plain_prompt(box, prompt)
    assert box.text == prompt
    manager._page.keyboard.drop = True
    with pytest.raises(BrowserInputError):
        await manager._insert_plain_prompt(box, prompt)


async def test_delayed_send_waits_until_enabled_without_accepting_disabled():
    from app.config import GeminiConfig
    class Button:
        probes = 0
        async def is_enabled(self):
            self.probes += 1
            return self.probes > 1
    button = Button()
    manager = BrowserGeminiManager(GeminiConfig())
    async def find(*args, **kwargs): return button
    manager._find_first = find
    assert await manager._wait_send_button(timeout_ms=1000) is button
    assert button.probes == 2


async def test_unresponsive_renderer_is_quarantined_but_queue_timeout_is_not():
    import pytest
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
    from app.config import GeminiConfig
    class Page:
        closed = False
        def is_closed(self): return self.closed
        async def close(self): self.closed = True
        async def evaluate(self, script): raise PlaywrightTimeoutError('renderer stuck')
    class Context:
        async def new_page(self): return Page()
    manager = BrowserGeminiManager(GeminiConfig())
    manager._context = Context()
    manager._create_background_page = lambda: _fake_background_page(manager)
    with pytest.raises(PlaywrightTimeoutError):
        async with manager._use_page('private', 1, 's'):
            page = manager._page
            raise PlaywrightTimeoutError('navigation failed')
    assert page.closed and page in manager._quarantined_pages
    assert 's' not in manager._scope_pages
    async with manager._use_page('private', 1, 's'):
        assert manager._page is not page


async def test_cancelled_request_quarantines_frozen_renderer_but_preserves_healthy_page():
    import asyncio
    import pytest
    from app.config import GeminiConfig
    class Page:
        closed = False
        frozen = False
        def is_closed(self): return self.closed
        async def close(self): self.closed = True
        async def evaluate(self, script):
            if self.frozen: raise TimeoutError('renderer frozen')
            return 1
    class Context:
        async def new_page(self): return Page()
    manager = BrowserGeminiManager(GeminiConfig())
    manager._context = Context()
    manager._clear_overlays = _no_overlays
    manager._create_background_page = lambda: _fake_background_page(manager)
    with pytest.raises(asyncio.CancelledError):
        async with manager._use_page('private', 1, 's'):
            healthy = manager._page
            raise asyncio.CancelledError()
    assert not healthy.closed and manager._scope_pages['s'] is healthy
    with pytest.raises(asyncio.CancelledError):
        async with manager._use_page('private', 1, 's'):
            manager._page.frozen = True
            raise asyncio.CancelledError()
    assert healthy.closed and healthy in manager._quarantined_pages
    assert 's' not in manager._scope_pages


async def test_input_retry_only_before_claim_and_only_once():
    import pytest
    from app.config import GeminiConfig
    from app.browser_client import BrowserChatSession, BrowserInputError
    manager = BrowserGeminiManager(GeminiConfig())
    calls = []
    async def send(**kwargs):
        calls.append(1)
        if len(calls) == 1: raise BrowserInputError('not written')
        return 'answer', ''
    manager._send_in_browser = send
    assert (await BrowserChatSession(manager).send_message('material')).text == 'answer'
    assert len(calls) == 2
    calls.clear()
    async def claim(): pass
    async def uncertain(**kwargs):
        calls.append(1)
        await kwargs['before_send']()
        raise BrowserInputError('unexpected after claim')
    manager._send_in_browser = uncertain
    with pytest.raises(BrowserInputError):
        await BrowserChatSession(manager, before_send=claim).send_message('material')
    assert len(calls) == 1


def test_multiple_dedicated_windows_restore_without_activation(monkeypatch):
    from app import windows_browser
    class Function:
        def __init__(self, fn): self.fn = fn
        def __call__(self, *args): return self.fn(*args)
    restored = []
    class User32:
        FindWindowExW = Function(lambda parent, previous, *args: {None: 11, 11: 22, 22: 0}[previous])
        GetWindowThreadProcessId = Function(lambda hwnd, out: setattr(out._obj, 'value', 123))
        GetWindow = Function(lambda *args: 0)
        IsWindowVisible = Function(lambda hwnd: True)
        IsIconic = Function(lambda hwnd: True)
        SetWindowPos = Function(lambda hwnd, after, x, y, w, h, flags: bool(flags & 0x10))
        ShowWindowAsync = Function(lambda hwnd, mode: restored.append((hwnd, mode)) or True)
    monkeypatch.setattr(windows_browser.ctypes, 'WinDLL', lambda *args, **kwargs: User32())
    assert windows_browser.restore_window_behind(123)
    assert restored == [(11, 4), (22, 4)]


async def test_real_renderer_long_unicode_input_and_delayed_button():
    from pathlib import Path
    import pytest
    from playwright.async_api import async_playwright
    from app.config import GeminiConfig
    chrome = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not chrome.exists(): pytest.skip('Chrome not installed')
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=str(chrome), headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('<div contenteditable="true" role="textbox"></div><button aria-label="Send" disabled>Send</button>')
            manager = BrowserGeminiManager(GeminiConfig())
            manager._page = page
            prompt = (('完整长对话🙂' * 100) + '\n第二段\n\n') * 100
            prompt = prompt.strip()
            box = page.get_by_role('textbox')
            await manager._insert_plain_prompt(box, prompt)
            import re
            assert re.sub(r'\n{2,}', '\n\n', await box.inner_text()) == re.sub(r'\n{2,}', '\n\n', prompt)
            await page.evaluate("setTimeout(() => document.querySelector('button').disabled = false, 600)")
            button = await manager._wait_send_button(timeout_ms=3000)
            assert button is not None and await button.is_enabled()
        finally:
            await browser.close()


def test_strict_conversation_url_requires_unique_expected_gem():
    check = BrowserGeminiManager._conversation_url
    assert check("https://gemini.google.com/app/123?x=1", None) == "https://gemini.google.com/app/123"
    assert check("https://gemini.google.com/gem/gem1/chat1", "gem1") == "https://gemini.google.com/gem/gem1/chat1"
    assert not check("https://gemini.google.com/gem/gem1", "gem1")
    assert not check("https://gemini.google.com/app", None)
    assert not check("https://gemini.google.com/gem/gem2/chat1", "gem1")
    assert not check("https://gemini.google.com/gem/gem1/chat1", None)
    assert not check("https://gemini.google.com.evil.example/app/chat1", None)


async def test_model_selection_requires_hydrogen_and_medium_checked():
    from app.config import GeminiConfig
    import pytest

    class Locator:
        def __init__(self, checked="true", *, selectable=False, text=""):
            self.first = self
            self.checked = checked
            self.selectable = selectable
            self.text = text
            self.clicks = 0
        def filter(self, **kwargs): return self
        def nth(self, index): return self
        def locator(self, selector): return self.level
        async def wait_for(self, **kwargs): pass
        async def count(self): return 1
        async def is_visible(self): return True
        async def inner_text(self, **kwargs): return self.text
        async def evaluate(self, script, **kwargs):
            await self.click()
            return True
        async def click(self, **kwargs):
            self.clicks += 1
            if self.selectable:
                self.checked = "true"
        async def get_attribute(self, name, **kwargs):
            if name == "aria-controls": return "ng-menu-a95157-2"
            if name == "aria-expanded": return "true"
            return self.checked
    class Page:
        def __init__(self, checked, selectable=False):
            self.model = Locator("true", text="日常帮助\n4 Hydrogen")
            self.level = Locator(checked, selectable=selectable, text="中\n深度适中")
            self.menu = Locator()
            self.menu.level = self.level
            self.picker = Locator()
        def locator(self, selector):
            if selector == '[role="menuitemradio"]' or "bard-mode-option-" in selector: return self.model
            if selector.startswith('[id='): return self.menu
            if "bard-mode-menu-button" in selector: return self.picker
            return Locator()
    manager = BrowserGeminiManager(GeminiConfig())
    manager._clear_overlays = _no_overlays
    manager._page = Page("true")
    async def box(*args, **kwargs): return Locator()
    manager._find_first = box
    await manager._select_model_and_thinking("medium")
    assert manager._page.picker.clicks == 0
    manager._page = Page("false", selectable=True)
    await manager._select_model_and_thinking("medium")
    manager._page = Page("false")
    with pytest.raises(RuntimeError, match="无法验证"):
        await manager._select_model_and_thinking("medium")


async def test_compact_picker_with_or_without_open_menu():
    from app.config import GeminiConfig

    class Item:
        def __init__(self, page, kind):
            self.page = page
            self.kind = kind
            self.first = self

        def filter(self, **kwargs): return self
        def nth(self, index): return self
        def locator(self, selector): return Item(self.page, "level")
        async def wait_for(self, **kwargs): pass
        async def count(self):
            if self.kind == "root":
                return int(self.page.menu_open)
            return 1
        async def inner_text(self, **kwargs):
            return "日常帮助\n4 Hydrogen" if self.kind == "root" else "中\n深度适中"
        async def get_attribute(self, name, **kwargs):
            if name == "aria-controls": return None
            if name == "aria-expanded":
                return "true" if self.kind == "submenu" and self.page.submenu_open else None
            return "true"
        async def evaluate(self, script, **kwargs):
            await self.click()
            return True
        async def click(self, **kwargs):
            if self.kind == "picker":
                self.page.picker_clicks += 1
                self.page.menu_open = not self.page.menu_open
            if self.kind == "submenu":
                self.page.submenu_clicks += 1
                self.page.submenu_open = True

    class Page:
        def __init__(self, menu_open, submenu_open):
            self.menu_open = menu_open
            self.submenu_open = submenu_open
            self.picker_clicks = 0
            self.submenu_clicks = 0
        def locator(self, selector):
            if "bard-mode-menu-button" in selector: return Item(self, "picker")
            if "bard-mode-option-" in selector: return Item(self, "root")
            if selector == '[role="menuitemradio"]': return Item(self, "root")
            if selector.startswith('[id='): return Item(self, "menu")
            return Item(self, "submenu")

    for menu_open, submenu_open, expected_clicks, expected_submenu_clicks in [
        (False, False, 1, 1), (True, False, 0, 1), (True, True, 0, 0)
    ]:
        manager = BrowserGeminiManager(GeminiConfig())
        manager._clear_overlays = _no_overlays
        manager._page = Page(menu_open, submenu_open)
        async def box(*args, **kwargs): return Item(manager._page, "box")
        manager._find_first = box
        await manager._select_model_and_thinking("medium")
        assert manager._page.picker_clicks == expected_clicks
        assert manager._page.submenu_clicks == expected_submenu_clicks


async def test_model_selection_waits_for_asynchronous_checked_state():
    from app.config import GeminiConfig

    class Item:
        def __init__(self, page, kind):
            self.page, self.kind = page, kind
            self.first = self
        def filter(self, **kwargs): return self
        def nth(self, index): return self
        def locator(self, selector): return Item(self.page, "level")
        async def wait_for(self, **kwargs): pass
        async def count(self): return 1
        async def inner_text(self, **kwargs):
            return "Hydrogen" if self.kind == "model" else "中"
        async def get_attribute(self, name, **kwargs):
            if name == "aria-controls": return "level-menu"
            if name == "aria-expanded": return "true"
            if self.kind == "model":
                if self.page.selected:
                    self.page.reads += 1
                return "true" if self.page.reads >= 3 else "false"
            return "true"
        async def evaluate(self, script, **kwargs):
            if self.kind == "model":
                self.page.selected = True
                self.page.clicks += 1
            return True

    class Page:
        selected = False
        reads = 0
        clicks = 0
        def locator(self, selector):
            if "bard-mode-menu-button" in selector: return Item(self, "picker")
            if "bard-mode-option-" in selector: return Item(self, "model")
            if selector.startswith('[id='): return Item(self, "menu")
            return Item(self, "submenu")

    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = Page()
    manager._clear_overlays = _no_overlays
    await manager._select_model_and_thinking("medium")
    assert manager._page.reads >= 3
    assert manager._page.clicks == 1


def test_skill_route_takes_priority_over_old_gem_and_prompt(tmp_path):
    from app.config import GeminiConfig, ModelRouteConfig

    persona = tmp_path / "persona.md"
    persona.write_text("local fallback", encoding="utf-8")
    route = ModelRouteConfig(
        gem_id="old-gem",
        browser_skill="gemini-private",
        prompt_file=str(persona),
        browser_thinking="medium",
    )
    manager = BrowserGeminiManager(GeminiConfig(model_routes={"private": route}))
    manager.route_gems["private"] = "old-gem"
    assert manager.resolve_route("private") == (None, "", None)
    status = manager.route_status()["private"]
    assert status["skill_bound"] is True
    assert status["browser_skill"] == "gemini-private"
    assert status["gem_bound"] is False


async def test_skill_selection_keeps_chip_and_appends_prompt():
    from app.config import GeminiConfig
    import pytest

    class Chip:
        first = None
        def __init__(self, box):
            self.first = self
            self.box = box
        async def count(self): return int(self.box.selected)
        async def get_attribute(self, name, **kwargs): return self.box.skill

    class Box:
        def __init__(self):
            self.selected = False
            self.skill = "gemini-群聊"
            self.text = ""
        def locator(self, selector): return Chip(self)
        async def press(self, key): assert key == "End"
        async def fill(self, text): self.text = text
        async def inner_text(self, **kwargs): return self.text.replace("\n", "\n\n")

    class Choice:
        def __init__(self, box, label):
            self.box = box
            self.label = label
        async def get_attribute(self, name, **kwargs): return self.label
        async def click(self, **kwargs): self.box.selected = True
        async def evaluate(self, script):
            return {"text": self.label, "title": self.label.split(",", 1)[0], "aria": self.label}

    class Choices:
        def __init__(self, choices): self.choices = choices
        def get_by_role(self, role):
            assert role == "menuitem"
            return self
        def nth(self, index): return self.choices[index]
        def filter(self, **kwargs): return self
        @property
        def first(self): return self.choices[0]
        async def count(self): return len(self.choices)

    class Keyboard:
        def __init__(self, box): self.box = box
        async def type(self, text): assert text == "@"
        async def insert_text(self, text):
            if self.box.selected:
                self.box.text += text

    class Page:
        url = "https://gemini.google.com/app/chat"
        def __init__(self, box, labels):
            self.keyboard = Keyboard(box)
            self.choices = Choices([Choice(box, label) for label in labels])
        def locator(self, selector): return self.choices
        async def evaluate(self, script, skill):
            assert "text.split('\\n')" in script
            candidates = [item.label for item in self.choices.choices]
            matches = [item for item in self.choices.choices if item.label.split(",", 1)[0] == skill]
            if len(matches) == 1:
                self.choices.choices[0].box.selected = True
            return {"panel": True, "candidates": candidates, "matches": len(matches), "selected": len(matches) == 1}

    box = Box()
    manager = BrowserGeminiManager(GeminiConfig())
    manager._clear_overlays = _no_overlays
    manager._page = Page(box, ["gemini-群聊, 群聊人设"])
    prompt = "这是一条群聊\n下一行\n\n结束"
    await manager._insert_skill_prompt(box, box.skill, prompt)
    assert box.selected and box.text == prompt

    box = Box()
    manager._page = Page(box, ["gemini-群聊, 正确", "gemini-群聊扩展, 另一个"])
    await manager._insert_skill_prompt(box, box.skill, "消息")
    assert box.selected and box.text == "消息"

    box = Box()
    manager._page = Page(box, ["gemini-群聊, 一", "gemini-群聊, 二"])
    with pytest.raises(RuntimeError, match="唯一"):
        await manager._insert_skill_prompt(box, box.skill, "消息")
    assert not box.selected

    class WrongChip(Chip):
        async def get_attribute(self, name, **kwargs): return "other"

    box = Box()
    box.locator = lambda selector: WrongChip(box)
    manager._page = Page(box, ["gemini-群聊, 正确"])
    with pytest.raises(RuntimeError) as error:
        await manager._insert_skill_prompt(box, box.skill, "消息")
    diagnostic = str(error.value)
    assert all(field in diagnostic for field in ("skill=", "panel_exists=", "match_count=", "candidates=", "url="))


async def test_skill_ambiguity_never_claims_or_sends_existing_conversation():
    import pytest
    from app.config import GeminiConfig

    class Choice:
        async def evaluate(self, script):
            return {"text": "gemini-private, description", "title": "gemini-private", "aria": ""}

    class Choices:
        def get_by_role(self, role): return self
        def filter(self, **kwargs): return self
        def nth(self, index): return Choice()
        async def count(self): return 2

    class Keyboard:
        async def type(self, text): pass
        async def insert_text(self, text): pass

    class Page:
        url = "https://gemini.google.com/app/chat1"
        keyboard = Keyboard()
        def is_closed(self): return False
        def locator(self, selector): return Choices()
        async def evaluate(self, script, *args):
            if args:
                return {"panel": True, "candidates": ["gemini-private", "gemini-private"], "matches": 2, "selected": False}
            return []

    class Box:
        async def click(self): pass
        async def fill(self, text): pass
        async def focus(self): pass
        async def evaluate(self, script, selectors, **kwargs):
            return {"previews": 0, "generating": False, "uploading": False}

    claimed = []
    async def before_send(): claimed.append(True)
    async def on_conversation(url): pass
    async def select(thinking, browser_model="hydrogen"): pass
    async def find(*args, **kwargs): return Box()

    manager = BrowserGeminiManager(GeminiConfig())
    manager._clear_overlays = _no_overlays
    manager._page = Page()
    manager._context = _FakeContext([manager._page])
    manager._select_model_and_thinking = select
    manager._find_first = find
    async def restore(*args, **kwargs): pass
    manager._restore_bound_conversation = restore
    with pytest.raises(RuntimeError, match="唯一"):
        await manager._send_in_browser(
            prompt="你好",
            gem_id=None,
            chat_url=manager._page.url,
            browser_thinking="medium",
            browser_skill="gemini-private",
            before_send=before_send,
            on_conversation=on_conversation,
        )
    assert claimed == []


async def test_scope_pages_are_isolated_and_queue_timeout_does_not_close_live_page():
    import asyncio
    import time
    import pytest
    from app.config import GeminiConfig

    class Page:
        def __init__(self, name):
            self.name = name
            self.closed = False
        def is_closed(self):
            return self.closed
        async def close(self):
            self.closed = True

    class Context:
        def __init__(self):
            self.pages = []
        async def new_page(self):
            page = Page(str(len(self.pages)))
            self.pages.append(page)
            return page

    manager = BrowserGeminiManager(GeminiConfig())
    manager._clear_overlays = _no_overlays
    manual = Page("manual")
    manager._page = manual
    manager._context = Context()
    manager._create_background_page = lambda: _fake_background_page(manager)

    async with manager._use_page("private", 1):
        private_page = manager._page
        async def other_scope():
            async with manager._use_page("group", 1):
                assert manager._page is not private_page
                return manager._page
        group_page = await asyncio.create_task(other_scope())
        assert manager._page is private_page
        with pytest.raises(TimeoutError, match="browser_queue_timeout"):
            async with manager._use_page("private", 0.01):
                pass
        assert not private_page.is_closed()
    assert manager._page is manual
    assert private_page is not group_page


async def test_cancelled_scope_discards_owned_page_and_releases_lock():
    import time
    import pytest
    from app.config import GeminiConfig

    class Page:
        closed = False
        def is_closed(self): return self.closed
        async def close(self): self.closed = True

    class Context:
        async def new_page(self): return Page()

    manager = BrowserGeminiManager(GeminiConfig())
    manager._clear_overlays = _no_overlays
    manager._context = Context()
    manager._create_background_page = lambda: _fake_background_page(manager)
    manual = Page()
    manager._page = manual
    with pytest.raises(RuntimeError):
        async with manager._use_page("private", 1):
            abandoned = manager._page
            raise RuntimeError("late reply")
    assert not abandoned.closed
    assert not manual.closed
    async with manager._use_page("private", 1):
        assert manager._page is abandoned


async def test_connection_setup_time_is_not_charged_to_page_queue():
    import asyncio
    from app.config import GeminiConfig

    class Page:
        def is_closed(self): return False

    class Context:
        async def new_page(self):
            await asyncio.sleep(0.03)
            return Page()

    manager = BrowserGeminiManager(GeminiConfig())
    manager._clear_overlays = _no_overlays
    manager._context = Context()
    manager._create_background_page = lambda: _fake_background_page(manager)
    await asyncio.sleep(0.03)  # Cold connection happens before the page lock is requested.
    async with manager._use_page("private", 0.01):
        assert manager._page is not None


async def test_uncertain_existing_conversation_cannot_send_another_message():
    import pytest
    from app.browser_client import BrowserBusyError
    from app.config import GeminiConfig

    class Page:
        url = "https://gemini.google.com/app/previous"
        def is_closed(self): return False
        async def close(self): pass

    class Context:
        pages = []
        async def new_page(self): return Page()

    manager = BrowserGeminiManager(GeminiConfig())
    manager._clear_overlays = _no_overlays
    manager._page = Page()
    manager._context = Context()
    manager._create_background_page = lambda: _fake_background_page(manager)
    manager._uncertain_urls.add("https://gemini.google.com/app/previous")
    with pytest.raises(BrowserBusyError):
        await manager._send_in_browser(
            prompt="new message", gem_id=None,
            chat_url="https://gemini.google.com/app/previous",
            browser_thinking="medium", scope="private", queue_timeout=1,
        )


async def test_visible_limit_alerts_ignore_model_and_editable_text():
    from pathlib import Path
    import pytest
    from playwright.async_api import async_playwright
    from app.browser_client import BrowserLimitError
    from app.config import GeminiConfig

    chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    if not chrome.exists():
        pytest.skip("Chrome not installed")
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=str(chrome), headless=True)
        try:
            page = await browser.new_page()
            manager = BrowserGeminiManager(GeminiConfig())
            manager._clear_overlays = _no_overlays
            manager._page = page
            await page.set_content('<model-response><div role="alert">Limit reached</div></model-response><div contenteditable="true"><div role="alert">Limit reached</div></div><div role="alert" style="display:none">Limit reached</div>')
            await manager._check_limit_notice()
            await page.set_content('<div role="alert">Limit reached</div>')
            with pytest.raises(BrowserLimitError, match="browser_quota_exhausted"):
                await manager._check_limit_notice()
            await page.set_content('<div role="alert">Too many requests</div>')
            with pytest.raises(BrowserLimitError, match="browser_rate_limit"):
                await manager._check_limit_notice()
        finally:
            await browser.close()


async def test_mode_menu_reopens_when_model_option_disappears_after_level_click():
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
    from app.config import GeminiConfig

    class Item:
        def __init__(self, page, kind):
            self.page, self.kind = page, kind
            self.first = self
        def filter(self, **kwargs): return self
        def nth(self, index): return self
        def locator(self, selector): return Item(self.page, "level")
        async def wait_for(self, **kwargs): pass
        async def count(self): return 1
        async def inner_text(self, **kwargs):
            if self.kind == "model" and self.page.fail_once:
                self.page.fail_once = False
                raise PlaywrightTimeoutError("menu closed while reading")
            return "中" if self.kind == "level" else "日常帮助 Hydrogen"
        async def get_attribute(self, name, **kwargs):
            if name == "aria-controls": return "menu-level"
            if name == "aria-expanded": return "true"
            if self.kind == "level": return "true" if self.page.selected else "false"
            return "true"
        async def evaluate(self, script, **kwargs):
            await self.click()
            return True
        async def click(self, **kwargs):
            if self.kind == "level":
                self.page.selected = True
                self.page.fail_once = True
            if self.kind == "picker":
                self.page.picker_clicks += 1

    class Page:
        selected = False
        fail_once = False
        picker_clicks = 0
        def locator(self, selector):
            if selector == '[role="menuitemradio"]' or "bard-mode-option-" in selector: return Item(self, "model")
            if selector.startswith('[id='): return Item(self, "menu")
            if "bard-mode-menu-button" in selector: return Item(self, "picker")
            return Item(self, "root")
    manager = BrowserGeminiManager(GeminiConfig())
    manager._clear_overlays = _no_overlays
    manager._page = Page()
    async def find(*args, **kwargs): return Item(manager._page, "box")
    manager._find_first = find
    await manager._select_model_and_thinking("medium")
    assert manager._page.selected
    assert manager._page.picker_clicks == 1


async def test_initial_root_menu_retries_expanded_but_missing_options():
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
    from app.config import GeminiConfig

    class Item:
        def __init__(self, page, kind):
            self.page, self.kind = page, kind
            self.first = self
        def filter(self, **kwargs): return self
        def nth(self, index): return self
        def locator(self, selector): return Item(self.page, "level")
        async def wait_for(self, **kwargs):
            if self.kind == "model" and self.page.first_wait:
                self.page.first_wait = False
                assert kwargs["timeout"] == 1500
                raise PlaywrightTimeoutError("root options not yet visible")
        async def count(self):
            if self.kind == "model":
                return int(self.page.expanded and not self.page.first_wait)
            return 1
        async def inner_text(self, **kwargs):
            return "中" if self.kind == "level" else "日常帮助 Hydrogen"
        async def get_attribute(self, name, **kwargs):
            if name == "aria-controls": return "level-menu"
            if name == "aria-expanded": return "true" if self.page.expanded else "false"
            return "true"
        async def evaluate(self, script, **kwargs):
            await self.click()
            return True
        async def click(self, **kwargs):
            if self.kind == "picker":
                self.page.picker_clicks += 1
                self.page.expanded = not self.page.expanded

    class Page:
        first_wait = True
        expanded = True
        picker_clicks = 0
        def locator(self, selector):
            if "bard-mode-option-" in selector: return Item(self, "model")
            if "bard-mode-menu-button" in selector: return Item(self, "picker")
            if selector.startswith('[id='): return Item(self, "menu")
            return Item(self, "submenu")

    manager = BrowserGeminiManager(GeminiConfig())
    manager._clear_overlays = _no_overlays
    manager._page = Page()
    async def find(*args, **kwargs): return Item(manager._page, "box")
    manager._find_first = find
    await manager._select_model_and_thinking("medium")
    assert manager._page.picker_clicks == 2
    assert not manager._page.first_wait


async def test_strict_navigation_classifies_google_rate_limit_before_url_validation(monkeypatch):
    import asyncio
    import pytest
    from types import SimpleNamespace
    from app.browser_client import BrowserLimitError
    from app.config import GeminiConfig

    class Page:
        def __init__(self, target, status):
            self.url = "about:blank"
            self.target = target
            self.status = status
        def is_closed(self): return False
        async def goto(self, url, **kwargs):
            self.url = self.target
            return SimpleNamespace(status=self.status)
        async def evaluate(self, script, *args): return None

    async def no_sleep(_):
        pass

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    for chat_url in ("", "https://gemini.google.com/app/existing"):
        for destination, status in (
            ("https://gemini.google.com/app", 429),
            ("https://www.google.com/sorry/index?continue=example", 200),
            ("https://www.google.com/sorry", 200),
        ):
            manager = BrowserGeminiManager(GeminiConfig())
            manager._clear_overlays = _no_overlays
            manager._page = Page(destination, status)
            manager._context = _FakeContext([manager._page])
            with pytest.raises(BrowserLimitError, match="browser_rate_limit"):
                await manager._send_in_browser(
                    prompt="hello", gem_id=None, chat_url=chat_url,
                    browser_thinking="medium",
                )

    for destination in (
        "https://www.google.com.evil.example/sorry/index",
        "http://www.google.com/sorry/index",
        "https://www.google.com/sorry-other",
    ):
        manager = BrowserGeminiManager(GeminiConfig())
        manager._clear_overlays = _no_overlays
        manager._page = Page(destination, 200)
        manager._context = _FakeContext([manager._page])
        with pytest.raises(RuntimeError, match="无法确认新对话入口"):
            await manager._send_in_browser(
                prompt="hello", gem_id=None, chat_url="", browser_thinking="medium",
            )


async def test_new_conversation_with_visible_message_nodes_is_rejected_before_send(monkeypatch):
    import asyncio
    import pytest
    from types import SimpleNamespace
    from app.config import GeminiConfig

    class Page:
        url = "about:blank"
        def is_closed(self): return False
        async def goto(self, url, **kwargs):
            self.url = url
            return SimpleNamespace(status=200)
        async def evaluate(self, script, *args):
            if args: return None
            assert "user-query" in script and "model-response" in script
            return True

    async def no_sleep(_): pass
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    manager = BrowserGeminiManager(GeminiConfig())
    manager._clear_overlays = _no_overlays
    manager._page = Page()
    manager._context = _FakeContext([manager._page])
    with pytest.raises(RuntimeError, match="新对话入口含已有对话消息"):
        await manager._send_in_browser(
            prompt="new", gem_id=None, chat_url="", browser_thinking="medium",
        )


async def test_new_conversation_rechecks_messages_immediately_before_send(monkeypatch):
    import asyncio
    import pytest
    from types import SimpleNamespace
    from app.config import GeminiConfig

    class Box:
        async def inner_text(self, **kwargs): return "new"
        async def is_enabled(self): return True
        async def click(self, **kwargs): pass
        async def fill(self, text): pass
        async def focus(self): pass
        async def element_handle(self): return object()
        async def evaluate(self, script, selectors, **kwargs):
            return {"previews": 0, "generating": False, "uploading": False}

    class Page:
        class keyboard:
            @staticmethod
            async def insert_text(text): pass
        url = "about:blank"
        checks = 0
        def is_closed(self): return False
        async def goto(self, url, **kwargs):
            self.url = url
            return SimpleNamespace(status=200)
        async def evaluate(self, script, *args):
            if "user-query" in script and "model-response" in script:
                self.checks += 1
                return self.checks == 2
            return []

    calls = []
    async def no_sleep(_): pass
    async def no_select(_, browser_model="hydrogen"): calls.append("select")
    async def no_notice(): pass
    async def find(*args, **kwargs):
        calls.append("input")
        return Box()
    submitted = []
    async def before_send(): submitted.append(True)
    async def on_conversation(url): pass

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    manager = BrowserGeminiManager(GeminiConfig())
    manager._clear_overlays = _no_overlays
    manager._page = Page()
    manager._context = _FakeContext([manager._page])
    manager._select_model_and_thinking = no_select
    manager._check_limit_notice = no_notice
    manager._find_first = find
    with pytest.raises(RuntimeError, match="发送前新对话入口含已有对话消息"):
        await manager._send_in_browser(
            prompt="new", gem_id=None, chat_url="", browser_thinking="medium",
            before_send=before_send, on_conversation=on_conversation,
        )
    assert manager._page.checks == 2
    assert submitted == []
    assert calls[:2] == ["input", "select"]


def test_browser_route_configuration_defaults_and_limits():
    import pytest
    from pydantic import ValidationError
    from app.config import GeminiConfig, ModelRouteConfig

    assert GeminiConfig().browser_tab_limit == 6
    assert ModelRouteConfig().skill_inject_mode == "every_turn"
    assert ModelRouteConfig(skill_inject_mode="first_turn").skill_inject_mode == "first_turn"
    with pytest.raises(ValidationError):
        GeminiConfig(browser_tab_limit=0)
    with pytest.raises(ValidationError):
        ModelRouteConfig(skill_inject_mode="invalid")


def test_conversation_url_normalizes_query_fragment_and_trailing_slash():
    canonical = "https://gemini.google.com/app/abcd"
    assert BrowserGeminiManager._conversation_url(canonical + "/?hl=zh#part", None) == canonical
    assert BrowserGeminiManager._conversation_url("https://gemini.google.com/app/abcd-2", None) != canonical
    assert BrowserGeminiManager._conversation_url("https://gemini.google.com/gem/abc/xyz", "other") == ""


async def test_background_target_creation_is_explicit_and_matched():
    from app.config import GeminiConfig

    class CDP:
        async def send(self, method, params=None):
            assert method == "Target.createTarget"
            assert params == {"url": "about:blank", "background": True}
            return {"targetId": "new-target"}
        async def detach(self): pass

    class Browser:
        async def new_browser_cdp_session(self): return CDP()

    page = object()
    manager = BrowserGeminiManager(GeminiConfig())
    manager._clear_overlays = _no_overlays
    manager._browser = Browser()
    manager._context = type("Context", (), {"pages": [page]})()
    async def target_id(candidate):
        assert candidate is page
        return "new-target"
    manager._target_id = target_id
    assert await manager._create_background_page() == (page, "new-target")


async def test_first_turn_skill_only_for_unbound_conversation():
    from app.config import GeminiConfig, ModelRouteConfig

    class Browser:
        def is_connected(self): return True

    class Page:
        def is_closed(self): return False

    route = ModelRouteConfig(browser_skill="private", skill_inject_mode="first_turn",
                             browser_thinking="medium")
    manager = BrowserGeminiManager(GeminiConfig(model_routes={"private": route}))
    manager._browser = Browser()
    manager._page = Page()
    first = await manager.start_chat(model_name="private", session_key="sess:private:a")
    second = await manager.start_chat(model_name="private", cid="https://gemini.google.com/app/a",
                                      session_key="sess:private:a")
    assert first.browser_skill == "private"
    assert second.browser_skill == ""


async def test_session_pool_lru_preserves_active_pages():
    from app.config import GeminiConfig

    class Page:
        def __init__(self): self.closed = False
        def is_closed(self): return self.closed
        async def close(self): self.closed = True

    manager = BrowserGeminiManager(GeminiConfig(browser_tab_limit=2))
    manager._clear_overlays = _no_overlays
    counter = []
    async def create():
        page = Page()
        counter.append(page)
        return page, str(len(counter))
    manager._create_background_page = create
    async with manager._use_page("group", 1, "a"):
        first = manager._page
    async with manager._use_page("group", 1, "b"):
        second = manager._page
        async with manager._use_page("group", 1, "c"):
            assert first.closed
            assert not second.closed
            assert manager._page not in (first, second)


async def test_overlay_clear_uses_escape_without_clicking_input():
    from app.config import GeminiConfig

    class Overlay:
        def __init__(self, page): self.page = page
        async def count(self): return int(self.page.open)

    class Keyboard:
        def __init__(self, page): self.page = page
        async def press(self, key):
            assert key == "Escape"
            self.page.open = False

    class Page:
        open = True
        def __init__(self): self.keyboard = Keyboard(self)
        def is_closed(self): return False
        def locator(self, selector): return Overlay(self)

    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = Page()
    await manager._clear_overlays()
    assert not manager._page.open


async def test_cdp_reconnect_never_replays_claimed_send():
    import pytest
    from app.browser_client import BrowserChatSession, BrowserConnectionError
    from app.config import GeminiConfig

    class TargetClosedError(Exception): pass
    class Browser:
        def is_connected(self): return False
    manager = BrowserGeminiManager(GeminiConfig())
    manager._browser = Browser()
    attempts = []
    async def start(): pass
    async def send(**kwargs):
        attempts.append(1)
        await kwargs["before_send"](target_id="target")
        raise TargetClosedError()
    async def before_send(target_id=""): pass
    manager.start = start
    manager._send_in_browser = send
    chat = BrowserChatSession(manager, before_send=before_send)
    with pytest.raises(BrowserConnectionError):
        await chat.send_message("hello")
    assert len(attempts) == 1


async def test_page_crash_discards_tab_but_timeout_preserves_tab():
    import pytest
    from playwright.async_api import Error, TimeoutError as PlaywrightTimeoutError
    from app.config import GeminiConfig

    class Page:
        def __init__(self): self.closed = False
        def is_closed(self): return self.closed
        async def close(self): self.closed = True
        async def evaluate(self, script): return 1

    class Context:
        async def new_page(self): return Page()

    manager = BrowserGeminiManager(GeminiConfig())
    manager._context = Context()
    manager._clear_overlays = _no_overlays
    manager._create_background_page = lambda: _fake_background_page(manager)
    with pytest.raises(PlaywrightTimeoutError):
        async with manager._use_page("private", 1, "session"):
            page = manager._page
            raise PlaywrightTimeoutError("Locator timed out")
    assert not page.closed
    assert manager._scope_pages["session"] is page

    with pytest.raises(RuntimeError):
        async with manager._use_page("private", 1, "session"):
            try:
                raise Error("Page.evaluate: Page crashed")
            except Error as exc:
                raise RuntimeError("页面操作失败") from exc
    assert page.closed
    assert "session" not in manager._scope_pages
    async with manager._use_page("private", 1, "session"):
        assert manager._page is not page


async def test_crash_before_claim_retries_and_start_restores_client():
    from playwright.async_api import Error
    from app.browser_client import BrowserChatSession
    from app.config import GeminiConfig

    class Browser:
        def is_connected(self): return True

    class Page:
        def is_closed(self): return False

    manager = BrowserGeminiManager(GeminiConfig())
    manager._browser = Browser()
    manager._page = Page()
    manager.client = None
    assert await manager.start() is manager._browser
    assert manager.client is manager._browser
    attempts = []

    async def send(**kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise Error("Page.evaluate: Page crashed")
        return "answer", "https://gemini.google.com/app/a"

    manager._send_in_browser = send
    output = await BrowserChatSession(manager).send_message("hello")
    assert output.text == "answer"
    assert len(attempts) == 2
    assert manager.client is manager._browser


async def test_crash_after_claim_never_replays():
    import pytest
    from playwright.async_api import Error
    from app.browser_client import BrowserChatSession, BrowserConnectionError
    from app.config import GeminiConfig

    class Browser:
        def is_connected(self): return True

    class Page:
        def is_closed(self): return False

    manager = BrowserGeminiManager(GeminiConfig())
    manager._browser = Browser()
    manager._page = Page()
    attempts = []
    async def before_send(target_id=""): pass
    async def send(**kwargs):
        attempts.append(1)
        await kwargs["before_send"](target_id="target")
        raise Error("Page crashed")
    manager._send_in_browser = send
    with pytest.raises(BrowserConnectionError):
        await BrowserChatSession(manager, before_send=before_send).send_message("hello")
    assert len(attempts) == 1
    assert manager.client is manager._browser


async def test_bound_restore_waits_for_stable_history_and_does_not_reload(monkeypatch):
    import asyncio
    import time
    from app.config import GeminiConfig

    clock = [0.0]
    async def sleep(seconds): clock[0] += seconds
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(asyncio, "sleep", sleep)

    class Page:
        url = "https://gemini.google.com/app/old"
        calls = 0
        async def goto(self, *args, **kwargs): raise AssertionError("unexpected reload")
        async def evaluate(self, script):
            self.calls += 1
            return {"url": self.url, "users": int(self.calls >= 4), "responses": 1 if self.calls >= 5 else 0, "composer": True}

    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = Page()
    async def limit(): pass
    manager._check_limit_notice = limit
    await manager._restore_bound_conversation(manager._page.url, None, "session")
    assert manager._page.calls >= 8


async def test_bound_restore_requires_two_full_empty_observations(monkeypatch):
    import asyncio
    import time
    import pytest
    from types import SimpleNamespace
    from app.browser_client import BrowserConversationMissingError
    from app.config import GeminiConfig

    clock = [0.0]
    async def sleep(seconds): clock[0] += seconds
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(asyncio, "sleep", sleep)

    class Page:
        url = "about:blank"
        navigations = 0
        async def goto(self, url, **kwargs):
            self.navigations += 1
            self.url = "https://gemini.google.com/app"
            return SimpleNamespace(status=200)
        async def evaluate(self, script, *args):
            if args: return None
            return {"url": self.url, "users": 0, "responses": 0, "composer": True}

    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = Page()
    async def limit(): pass
    manager._check_limit_notice = limit
    with pytest.raises(BrowserConversationMissingError):
        await manager._restore_bound_conversation("https://gemini.google.com/app/old", None, "session")
    assert manager._page.navigations == 2
    assert clock[0] >= 24


async def test_thinking_menu_retries_after_temporary_closed_submenu():
    from app.config import GeminiConfig

    class Item:
        def __init__(self, page, kind): self.page, self.kind, self.first = page, kind, self
        def filter(self, **kwargs): return self
        def nth(self, index): return self
        def locator(self, selector): return Item(self.page, "level")
        async def count(self): return 1
        async def wait_for(self, **kwargs): pass
        async def inner_text(self, **kwargs): return "中" if self.kind == "level" else "Hydrogen"
        async def get_attribute(self, name, **kwargs):
            if name == "aria-controls": return "level-menu"
            if name == "aria-expanded": return str(self.page.submenu_clicks >= 2).lower() if self.kind == "submenu" else "true"
            return "true"
        async def evaluate(self, script, **kwargs):
            if self.kind == "submenu":
                self.page.submenu_clicks += 1
                if self.page.submenu_clicks == 1:
                    return {"clicked": False}
            return True

    class Page:
        submenu_clicks = 0
        def locator(self, selector):
            if "bard-mode-menu-button" in selector: return Item(self, "picker")
            if "bard-mode-option-" in selector: return Item(self, "model")
            if selector.startswith('[id='): return Item(self, "menu")
            return Item(self, "submenu")

    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = Page()
    manager._clear_overlays = _no_overlays
    await manager._select_model_and_thinking("medium")
    assert manager._page.submenu_clicks == 2


async def test_bound_restore_login_or_limit_never_means_missing():
    import pytest
    from types import SimpleNamespace
    from gemini_webapi.exceptions import AuthError
    from app.browser_client import BrowserLimitError
    from app.config import GeminiConfig

    class Page:
        def __init__(self, url, status): self.url, self.status = url, status
        async def goto(self, url, **kwargs): return SimpleNamespace(status=self.status)

    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = Page("https://accounts.google.com/signin", 200)
    with pytest.raises(AuthError):
        await manager._restore_bound_conversation("https://gemini.google.com/app/old", None, "session")
    manager._page = Page("https://www.google.com/sorry", 429)
    with pytest.raises(BrowserLimitError):
        await manager._restore_bound_conversation("https://gemini.google.com/app/old", None, "session")

async def test_missing_skill_panel_reloads_and_retries(monkeypatch):
    import itertools
    from types import SimpleNamespace
    from app import browser_client
    from app.config import GeminiConfig

    ticks = itertools.count(step=4)
    monkeypatch.setattr(browser_client, 'time', SimpleNamespace(monotonic=lambda: next(ticks)))
    async def no_sleep(_): pass
    monkeypatch.setattr(browser_client.asyncio, 'sleep', no_sleep)

    class Box:
        def __init__(self): self.text = ''; self.selected = False; self.first = self
        async def fill(self, text): self.text = text
        async def focus(self): pass
        async def press(self, key): pass
        async def inner_text(self, **kwargs): return self.text
        def locator(self, selector): return self
        async def count(self): return int(self.selected)
        async def get_attribute(self, name, **kwargs): return 'skill'
    class Keyboard:
        def __init__(self, page): self.page = page
        async def type(self, value): self.page.box.text += value
        async def insert_text(self, value): self.page.box.text += value
    class Page:
        url = 'https://gemini.google.com/app/chat'
        def __init__(self): self.box = Box(); self.keyboard = Keyboard(self); self.reloads = 0
        async def reload(self, **kwargs):
            assert kwargs['wait_until'] == 'domcontentloaded'
            assert self.box.text == ''
            self.reloads += 1
            self.box = Box()
        async def evaluate(self, script, skill):
            if self.reloads:
                self.box.selected = True
                self.box.text = ''
                return {'panel': True, 'matches': 1, 'selected': True, 'candidates': [skill]}
            return {'panel': False, 'matches': 0, 'selected': False, 'candidates': []}
    page = Page()
    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = page
    manager._clear_overlays = _no_overlays
    async def find(*args, **kwargs): return page.box
    manager._find_first = find
    await manager._insert_skill_prompt(page.box, 'skill', 'hello')
    assert page.reloads == 1 and page.box.text == 'hello'


async def test_skill_failure_clears_input(monkeypatch):
    import itertools
    import pytest
    from types import SimpleNamespace
    from app import browser_client
    from app.config import GeminiConfig
    ticks = itertools.count(step=4)
    monkeypatch.setattr(browser_client, 'time', SimpleNamespace(monotonic=lambda: next(ticks)))
    async def no_sleep(_): pass
    monkeypatch.setattr(browser_client.asyncio, 'sleep', no_sleep)
    class Box:
        text = ''
        async def fill(self, value): self.text = value
        async def focus(self): pass
    class Keyboard:
        def __init__(self, box): self.box = box
        async def type(self, value): self.box.text += value
        async def insert_text(self, value): self.box.text += value
    class Page:
        url = 'https://gemini.google.com/app/chat'
        def __init__(self, box): self.keyboard = Keyboard(box); self.reloads = 0
        async def reload(self, **kwargs): self.reloads += 1
        async def evaluate(self, *args): return {'panel': False, 'matches': 0, 'selected': False, 'candidates': []}
    box = Box()
    page = Page(box)
    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = page
    manager._clear_overlays = _no_overlays
    async def find(*args, **kwargs): return box
    manager._find_first = find
    with pytest.raises(RuntimeError): await manager._insert_skill_prompt(box, 'skill', 'hello')
    assert page.reloads == 1 and box.text == ''


async def test_session_allocation_reuses_and_deduplicates_canonical_url():
    from app.config import GeminiConfig
    class Page:
        def __init__(self, url): self.url = url; self.closed = False
        def is_closed(self): return self.closed
        async def close(self): self.closed = True
    canonical = 'https://gemini.google.com/app/abc'
    first = Page(canonical + '?x=1')
    duplicate = Page(canonical + '/#x')
    other = Page('https://gemini.google.com/app/other')
    manager = BrowserGeminiManager(GeminiConfig())
    manager._context = type('Context', (), {'pages': [first, duplicate, other]})()
    manager._page = other
    async def target(page): return str(id(page))
    manager._target_id = target
    async with manager._use_page('group', 1, 'session', canonical_chat=canonical):
        assert manager._page is first
    assert duplicate.closed and not first.closed and not other.closed


async def test_focus_emulation_stays_active_and_detaches_on_failure():
    import pytest
    from app.config import GeminiConfig
    events = []
    page = object()
    class Session:
        async def send(self, method, params): events.append((method, params))
        async def detach(self): events.append("detached")
    class Context:
        async def new_cdp_session(self, target):
            assert target is page
            return Session()
    manager = BrowserGeminiManager(GeminiConfig())
    manager._context = Context()
    with pytest.raises(ValueError):
        async with manager._focus_emulation(page):
            assert events == [("Emulation.setFocusEmulationEnabled", {"enabled": True})]
            raise ValueError("failure")
    assert events[-1] == "detached"


async def test_minimized_window_is_restored_without_any_cdp_window_activation(monkeypatch):
    from app.config import GeminiConfig
    events = []
    class PageSession:
        async def send(self, method, params=None):
            events.append((method, params))
            if method == "Browser.getWindowForTarget":
                return {"windowId": 42, "bounds": {"windowState": "minimized"}}
        async def detach(self): pass
    class BrowserSession:
        async def send(self, method):
            assert method == "SystemInfo.getProcessInfo"
            return {"processInfo": [{"type": "renderer", "id": 733}, {"type": "browser", "id": 700}]}
        async def detach(self): pass
    class Context:
        async def new_cdp_session(self, page): return PageSession()
    class Browser:
        async def new_browser_cdp_session(self): return BrowserSession()
    def restore(pid):
        events.append(("restore behind", pid))
        return False
    monkeypatch.setattr("app.browser_client._restore_window_behind", restore, raising=False)
    manager = BrowserGeminiManager(GeminiConfig())
    manager._context = Context()
    manager._browser = Browser()
    monkeypatch.setattr(manager, "_uses_local_windows_chrome", lambda: True, raising=False)
    await manager._restore_minimized_window(object())
    assert events == [
        ("Browser.getWindowForTarget", None),
        ("restore behind", 700),
    ]


async def test_normal_window_is_not_changed(monkeypatch):
    from app.config import GeminiConfig
    events = []
    class Session:
        async def send(self, method, params=None):
            events.append(method)
            return {"windowId": 42, "bounds": {"windowState": "normal"}}
        async def detach(self): events.append("detach")
    class Context:
        async def new_cdp_session(self, page): return Session()
    manager = BrowserGeminiManager(GeminiConfig())
    manager._context = Context()
    monkeypatch.setattr(manager, "_uses_local_windows_chrome", lambda: True, raising=False)
    await manager._restore_minimized_window(object())
    assert events == ["Browser.getWindowForTarget", "detach"]


async def test_first_target_after_chrome_restart_is_created_inactive_and_minimized(monkeypatch):
    from app.config import GeminiConfig

    page = object()
    options = []
    class Session:
        async def send(self, method, params):
            assert method == "Target.createTarget"
            options.append(params)
            manager._context.pages.append(page)
            return {"targetId": "fixture-target"}
        async def detach(self): pass
    class Browser:
        async def new_browser_cdp_session(self): return Session()
    async def target_id(candidate):
        assert candidate is page
        return "fixture-target"

    manager = BrowserGeminiManager(GeminiConfig())
    manager._browser = Browser()
    manager._context = _FakeContext()
    monkeypatch.setattr(manager, "_uses_local_windows_chrome", lambda: True, raising=False)
    monkeypatch.setattr(manager, "_target_id", target_id)
    assert await manager._create_background_page() == (page, "fixture-target")
    assert options == [{
        "url": "about:blank", "background": True, "newWindow": True,
        "windowState": "minimized", "width": 1280, "height": 900,
    }]


async def test_guard_is_reenabled_when_navigation_fails():
    import pytest
    from app.config import GeminiConfig
    calls = []
    class Page:
        async def goto(self, url, **kwargs):
            calls.append("goto")
            raise RuntimeError("navigation failed")
    manager = BrowserGeminiManager(GeminiConfig())
    async def guard(page, enabled): calls.append(enabled)
    manager._set_unload_guard = guard
    with pytest.raises(RuntimeError, match="navigation failed"):
        await manager._navigate(Page(), "https://gemini.google.com/app")
    assert calls == [False, "goto", True]


async def test_guard_keeps_beforeunload_dialog_for_user():
    import asyncio
    from app.config import GeminiConfig
    class Page:
        url = "https://gemini.google.com/app"
        def __init__(self): self.listeners = {}
        def on(self, event, handler): self.listeners[event] = handler
        async def evaluate(self, *args): pass
    class Dialog:
        def __init__(self, kind): self.type, self.dismissed = kind, False
        async def dismiss(self): self.dismissed = True
    page = Page()
    manager = BrowserGeminiManager(GeminiConfig())
    await manager._set_unload_guard(page, True)
    beforeunload = Dialog("beforeunload")
    page.listeners["dialog"](beforeunload)
    alert = Dialog("alert")
    page.listeners["dialog"](alert)
    await asyncio.sleep(0)
    assert not beforeunload.dismissed
    assert alert.dismissed
    await manager._set_unload_guard(page, True)
    assert len(manager._guarded_dialog_pages) == 1
    page.listeners["close"](page)
    assert not manager._guarded_dialog_pages


def test_only_local_cdp_connection_refusal_allows_restart(monkeypatch):
    from app import browser_client
    from types import SimpleNamespace
    from app.config import GeminiConfig
    from playwright.async_api import Error
    monkeypatch.setattr(browser_client, "os", SimpleNamespace(name="nt"))
    manager = BrowserGeminiManager(GeminiConfig())
    refused = Error("connect ECONNREFUSED 127.0.0.1:9222")
    assert manager._is_dedicated_cdp_refused(refused, "http://127.0.0.1:9222")
    assert manager._is_dedicated_cdp_refused(Error("[WinError 10061]"), "http://localhost:9222/")
    for url in ("http://example.com:9222", "https://localhost:9222", "http://localhost:9222/path",
                "http://user@localhost:9222", "http://localhost:9222?x=1", "http://localhost:9223"):
        assert not manager._is_dedicated_cdp_refused(refused, url)
    assert not manager._is_dedicated_cdp_refused(Error("connection timeout"), "http://127.0.0.1:9222")
    assert not manager._is_dedicated_cdp_refused(RuntimeError("ECONNREFUSED"), "http://127.0.0.1:9222")
    monkeypatch.setattr("app.browser_client.os.name", "posix")
    assert not manager._is_dedicated_cdp_refused(refused, "http://127.0.0.1:9222")


async def test_refused_cdp_restarts_once_then_reconnects(monkeypatch):
    from app.browser_client import _DedicatedCdpRefused
    from app.config import GeminiConfig
    calls = []
    manager = BrowserGeminiManager(GeminiConfig())
    browser = object()
    async def connect():
        calls.append("connect")
        if calls.count("connect") == 1:
            raise _DedicatedCdpRefused()
        manager._browser = browser
    async def launch(): calls.append("launch")
    async def discover(): calls.append("discover")
    async def sleep(_): pass
    monkeypatch.setattr("app.browser_client.asyncio.sleep", sleep)
    manager._connect_cdp = connect
    manager._launch_dedicated_browser = launch
    manager._resolve_gems_from_browser = discover
    assert await manager.start() is browser
    assert calls == ["connect", "launch", "connect", "discover"]


async def test_other_cdp_errors_and_repeated_refusal_do_not_relaunch(monkeypatch):
    import pytest
    from app.browser_client import BrowserConnectionError, _DedicatedCdpRefused
    from app.config import GeminiConfig
    from playwright.async_api import Error
    async def sleep(_): pass
    monkeypatch.setattr("app.browser_client.asyncio.sleep", sleep)
    for error, expected_launches in ((Error("port occupied"), 0), (_DedicatedCdpRefused(), 1)):
        manager = BrowserGeminiManager(GeminiConfig())
        calls = []
        async def connect(): raise error
        async def launch(): calls.append("launch")
        manager._connect_cdp = connect
        manager._launch_dedicated_browser = launch
        with pytest.raises(BrowserConnectionError): await manager.start()
        with pytest.raises(BrowserConnectionError): await manager.start()
        assert len(calls) == expected_launches


async def test_restart_uses_dedicated_launcher_without_console(monkeypatch):
    import subprocess
    from app.config import GeminiConfig
    calls = []
    class Process:
        returncode = 0
        async def communicate(self): return b"", b""
    async def create(*args, **kwargs):
        calls.append((args, kwargs))
        return Process()
    monkeypatch.setattr("app.browser_client.asyncio.create_subprocess_exec", create)
    manager = BrowserGeminiManager(GeminiConfig())
    await manager._launch_dedicated_browser()
    args, kwargs = calls[0]
    assert args[0].lower().endswith(r"system32\windowspowershell\v1.0\powershell.exe")
    assert args[args.index("-File") + 1].lower().endswith(r"deploy\run-at-logon.ps1")
    assert args[-4:] == ("-Component", "Browser", "-WaitForNetworkSec", "10")
    assert kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW


async def test_connect_marks_only_local_refusal(monkeypatch):
    import pytest
    from types import SimpleNamespace
    from app.browser_client import _DedicatedCdpRefused
    from app.config import GeminiConfig
    from playwright.async_api import Error
    monkeypatch.setattr("app.browser_client.os.name", "nt")
    class Chromium:
        async def connect_over_cdp(self, *args, **kwargs):
            raise Error("connect ECONNREFUSED 127.0.0.1:9222")
    for url, expected in (("http://127.0.0.1:9222", _DedicatedCdpRefused),
                          ("http://remote.example:9222", Error)):
        manager = BrowserGeminiManager(GeminiConfig(cdp_url=url))
        manager._pw = SimpleNamespace(chromium=Chromium())
        with pytest.raises(expected) as raised:
            await manager._connect_cdp()
        assert isinstance(raised.value, _DedicatedCdpRefused) == (expected is _DedicatedCdpRefused)

async def test_ambiguous_skill_clears_input_without_reload():
    import pytest
    from app.config import GeminiConfig
    class Box:
        text = ''
        async def fill(self, text): self.text = text
    class Keyboard:
        def __init__(self, box): self.box = box
        async def type(self, text): self.box.text += text
        async def insert_text(self, text): self.box.text += text
    class Page:
        url = 'https://gemini.google.com/app/abc'
        def __init__(self, box): self.keyboard = Keyboard(box); self.reloads = 0
        async def reload(self, **kwargs): self.reloads += 1
        async def evaluate(self, *args):
            return {'panel': True, 'matches': 2, 'selected': False, 'candidates': ['skill', 'skill']}
    box = Box()
    page = Page(box)
    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = page
    manager._clear_overlays = _no_overlays
    with pytest.raises(RuntimeError, match='match_count=2'):
        await manager._insert_skill_prompt(box, 'skill', 'hello')
    assert box.text == '' and page.reloads == 0

async def test_rebinding_preserves_unrelated_old_page_and_pool_limit():
    import pytest
    from app.config import GeminiConfig
    class Page:
        def __init__(self, url): self.url = url; self.closed = False
        def is_closed(self): return self.closed
        async def close(self): self.closed = True
    old = Page('https://gemini.google.com/app/old')
    desired = Page('https://gemini.google.com/app/new')
    manager = BrowserGeminiManager(GeminiConfig(browser_tab_limit=1))
    manager._context = type('Context', (), {'pages': [old, desired]})()
    manager._page = old
    manager._scope_pages['a'] = old
    manager._page_targets['a'] = 'old'
    async def target(page): return 'new'
    manager._target_id = target
    async with manager._use_page('a', 1, canonical_chat=desired.url):
        assert manager._page is desired
    assert not old.closed and manager._page_targets['a'] == 'new'
    manager._active_sessions.add('a')
    third = Page('https://gemini.google.com/app/third')
    manager._context.pages.append(third)
    with pytest.raises(TimeoutError):
        async with manager._use_page('b', 0.01, canonical_chat=third.url): pass
    assert 'b' not in manager._scope_pages


async def test_unkeyed_default_waits_for_active_owner():
    import pytest
    from app.config import GeminiConfig
    class Page:
        url = 'https://gemini.google.com/app/abc'
        def is_closed(self): return False
    page = Page()
    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = page
    blank = Page()
    blank.url = "about:blank"
    manager._context = _FakeContext([page, blank])
    manager._scope_pages['a'] = page
    manager._active_sessions.add('a')
    with pytest.raises(TimeoutError):
        async with manager._use_page('', 0.01): pass

async def test_unkeyed_missing_conversation_waits_for_default_owned_by_other_key():
    import pytest
    from app.config import GeminiConfig
    class Page:
        url = 'https://gemini.google.com/app/other'
        def is_closed(self): return False
    page = Page()
    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = page
    manager._context = _FakeContext([page])
    manager._scope_pages['a'] = page
    manager._active_sessions.add('a')
    with pytest.raises(TimeoutError):
        async with manager._use_page('', 0.01, canonical_chat='https://gemini.google.com/app/missing'): pass


async def test_unkeyed_can_use_other_existing_page_while_default_is_busy():
    from app.config import GeminiConfig
    class Page:
        def __init__(self, url): self.url = url
        def is_closed(self): return False
    default = Page("https://gemini.google.com/app/default")
    other = Page("https://gemini.google.com/app/other")
    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = default
    manager._context = type("Context", (), {"pages": [default, other]})()
    manager._scope_pages["a"] = default
    manager._active_sessions.add("a")
    async with manager._use_page("", 0.1, canonical_chat=other.url):
        assert manager._page is other
import pytest
from app.browser_client import BrowserGeminiManager
from app.config import GeminiConfig, ModelRouteConfig

@pytest.mark.parametrize("selected,expected", [("neon", "Neon"), ("hydrogen", "Hydrogen")])
async def test_routes_select_the_named_model_and_medium(selected, expected):
    class Item:
        def __init__(self, page, kind, name=""):
            self.page, self.kind, self.name = page, kind, name
            self.first = self
        def filter(self, **kwargs): return self
        def nth(self, index):
            return Item(self.page, "option", ["Hydrogen", "Neon"][index]) if self.kind == "options" else self
        def locator(self, selector): return Item(self.page, "level")
        async def wait_for(self, **kwargs): pass
        async def count(self): return 2 if self.kind == "options" else 1
        async def all_inner_texts(self):
            return ["日常帮助\n4 Hydrogen", "更深入的分析\n4 Neon"] if self.kind == "options" else ["中\n深度适中"]
        async def inner_text(self, **kwargs):
            if self.kind == "picker": return self.page.model
            return "中" if self.kind == "level" else self.name
        async def get_attribute(self, attr, **kwargs):
            if attr == "aria-expanded": return "true"
            if attr == "aria-controls": return "levels"
            if attr == "aria-label": return self.page.model
            if attr == "aria-checked":
                if self.kind == "option": return str(self.page.model == self.name).lower()
                return str(self.page.medium).lower()
            return None
        async def evaluate(self, script, **kwargs):
            if self.kind == "option": self.page.model = self.name
            if self.kind == "level": self.page.medium = True
            return True

    class Page:
        url = "https://gemini.google.com/app/test"
        model = "Hydrogen"
        medium = False
        def locator(self, selector):
            if "bard-mode-menu-button" in selector: return Item(self, "picker")
            if "bard-mode-option-" in selector: return Item(self, "options")
            if selector.startswith('[id='): return Item(self, "menu")
            return Item(self, "submenu")
        async def evaluate(self, script): return 100

    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = Page()
    manager._clear_overlays = _no_overlays
    await manager._select_model_and_thinking("medium", selected)
    assert manager._page.model == expected
    assert manager._page.medium


async def test_start_chat_propagates_model_and_route_status():
    class Browser:
        def is_connected(self): return True
    class Page:
        def is_closed(self): return False
    cfg = GeminiConfig(model_routes={
        "private": ModelRouteConfig(browser_skill="gemini-private", browser_model="neon", browser_thinking="medium"),
        "group": ModelRouteConfig(browser_skill="gemini-group", browser_model="hydrogen", browser_thinking="medium"),
    })
    manager = BrowserGeminiManager(cfg)
    manager._browser, manager._page = Browser(), Page()
    private = await manager.start_chat("private")
    group = await manager.start_chat("group")
    assert (private.browser_model, private.browser_thinking, private.browser_skill) == ("neon", "medium", "gemini-private")
    assert (group.browser_model, group.browser_thinking, group.browser_skill) == ("hydrogen", "medium", "gemini-group")
    assert manager.route_status()["private"]["browser_model"] == "neon"
    assert manager.route_status()["group"]["browser_thinking"] == "medium"

async def test_mode_cache_promotes_new_conversation():
    manager = BrowserGeminiManager(GeminiConfig())
    class Page:
        url = "https://gemini.google.com/app/abc"
        async def evaluate(self, script): return 123
    page = Page()
    manager._page = page
    manager._verified_modes[page] = ("", 123, "hydrogen", "medium")
    await manager._promote_verified_mode(page, page.url)
    assert manager._verified_modes[page] == (page.url, 123, "hydrogen", "medium")
    page.url = "https://gemini.google.com/app/other"
    manager._verified_modes[page] = ("", 456, "hydrogen", "medium")
    await manager._promote_verified_mode(page, page.url)
    assert manager._verified_modes[page][0] == ""
async def test_mode_cache_reuses_and_rechecks():
    manager = BrowserGeminiManager(GeminiConfig())
    class Item:
        def __init__(self, page, kind): self.page, self.kind, self.first = page, kind, self
        def filter(self, **kwargs): return self
        def nth(self, index): return self
        def locator(self, selector): return Item(self.page, "level")
        async def wait_for(self, **kwargs): pass
        async def count(self): return int(self.page.open) if self.kind == "root" else 1
        async def inner_text(self, **kwargs):
            if self.kind == "picker": return self.page.label
            if self.kind == "root": return self.page.model
            return self.page.level
        async def get_attribute(self, name, **kwargs):
            if name == "aria-label": return self.page.aria
            if name == "aria-expanded": return "true" if self.kind == "submenu" else None
            if name == "aria-controls": return None
            if name == "aria-checked" and self.kind == "level": return "true" if self.page.checked else "false"
            return "true"
        async def evaluate(self, script, **kwargs):
            if self.kind == "picker":
                self.page.clicks += 1
                self.page.open = True
            if self.kind == "level": self.page.checked = True
            return True
    class Page:
        url = "https://gemini.google.com/app"
        origin = 123
        open = False
        clicks = 0
        model = "Hydrogen"
        checked = True
        level = "中"
        label = "Hydrogen"
        aria = "Hydrogen"
        async def evaluate(self, script): return self.origin
        def locator(self, selector):
            if "bard-mode-menu-button" in selector: return Item(self, "picker")
            if "bard-mode-option-" in selector: return Item(self, "root")
            return Item(self, "submenu")
    page = Page()
    manager._page = page
    async def close_menu(): page.open = False
    manager._clear_overlays = close_menu
    await manager._select_model_and_thinking("medium")
    assert page.clicks == 1
    await manager._select_model_and_thinking("medium")
    assert page.clicks == 2
    page.url += "/abc"
    await manager._promote_verified_mode(page, page.url)
    await manager._select_model_and_thinking("medium")
    assert page.clicks == 2
    page.origin += 1
    await manager._select_model_and_thinking("medium")
    assert page.clicks == 3
    page.url = "https://gemini.google.com/app/other"
    await manager._select_model_and_thinking("medium")
    assert page.clicks == 4
    page.level = "低"
    await manager._select_model_and_thinking("low")
    assert page.clicks == 5
    page.model = "Neon"
    page.label = "Neon"
    page.aria = "Neon"
    await manager._select_model_and_thinking("low", "neon")
    assert page.clicks == 6
    page.label = "自动"
    await manager._select_model_and_thinking("low", "neon")
    assert page.clicks == 7

    page.label = "Neon"
    page.aria = "Neon"
    page.level = "中"
    await manager._select_model_and_thinking("medium", "neon")
    assert page.clicks == 8
    page.label = "Neon\n中"
    page.aria = "打开模式选择器，当前模式为“Neon 中”"
    await manager._select_model_and_thinking("medium", "neon")
    assert page.clicks == 8
    page.label = "Neon\n高"
    page.aria = "打开模式选择器，当前模式为“Neon 高”"
    page.checked = False
    await manager._select_model_and_thinking("medium", "neon")
    assert page.clicks == 9
    assert page.checked

    page.label = "Neon"
    page.aria = 'Current mode "Neon High"'
    page.checked = False
    await manager._select_model_and_thinking("medium", "neon")
    assert page.clicks == 10
    assert page.checked


async def test_response_js_preserves_block_and_br_newlines_while_stripping_noise():
    from pathlib import Path
    import pytest
    from playwright.async_api import async_playwright
    from app.browser_client import _RESPONSE_JS

    chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    if not chrome.exists():
        pytest.skip("Chrome not installed")

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=str(chrome), headless=True)
        try:
            page = await browser.new_page()

            # 1. 核心回归用例：多行段落换行与尖括号文本不能丢失
            await page.set_content(
                """
                <model-response>
                  <div class="markdown">
                    <p>第一段内容 &lt;note:ok&gt;</p>
                    <p>【目的】xxx<br>【需求】陪<br>【状态】正常</p>
                  </div>
                </model-response>
                """
            )
            extracted = await page.evaluate(_RESPONSE_JS)
            assert extracted == [
                {
                    "text": "第一段内容 <note:ok>\n【目的】xxx\n【需求】陪\n【状态】正常",
                    "generatedImage": False,
                }
            ]

            # 2. 块级元素、<br>、HTML 源码缩进、噪声剔除与特殊格式保护
            await page.set_content(
                """
                <model-response>
                  <model-thoughts>隐藏思考内容</model-thoughts>
                  <div class="thoughts-container">折叠思考过程</div>
                  <div class="markdown">
                    <p>你好 <strong>朋友</strong> ||| 来聊两句</p>
                    <p>&lt;summary&gt;早点休息&lt;/summary&gt;<br></p>
                    <h3>小标题</h3>
                    <ul><li>条目一</li><li>条目二</li></ul>
                    <blockquote><p>引用一句</p></blockquote>
                    <div>补充块</div>
                    <table><tr><th>键</th><th>值</th></tr><tr><td>A</td><td>1</td></tr></table>
                    <p>行一<br>
                      行二</p>
                    <code-block><div>Python</div><button>Copy</button><pre><code>def hi():
    return 1

print(hi())</code></pre></code-block>
                    <generated-image></generated-image>
                    <elicitations>推荐追问一</elicitations>
                    <div class="elicitations-container">推荐追问二<button>点我<mat-icon>arrow</mat-icon></button></div>
                  </div>
                </model-response>
                """
            )
            rich_extracted = await page.evaluate(_RESPONSE_JS)
            expected_rich = (
                "你好 朋友 ||| 来聊两句\n"
                "<summary>早点休息</summary>\n"
                "小标题\n"
                "条目一\n"
                "条目二\n"
                "引用一句\n"
                "补充块\n"
                "键\t值\n"
                "A\t1\n"
                "行一\n"
                "行二\n"
                "def hi():\n    return 1\n\nprint(hi())"
            )
            assert rich_extracted == [{"text": expected_rich, "generatedImage": True}]
            for noise in ("隐藏思考内容", "折叠思考过程", "Copy", "推荐追问一", "推荐追问二", "点我", "arrow", "Python"):
                assert noise not in rich_extracted[0]["text"]

            # 3. 独立 code-block 保持兼容
            await page.set_content(
                "<model-response><div class='markdown'><code-block>"
                "<div>Plaintext</div><pre><code>[[draw]]1girl, smile[[/draw]]</code></pre>"
                "</code-block></div></model-response>"
            )
            assert await page.evaluate(_RESPONSE_JS) == [
                {"text": "[[draw]]1girl, smile[[/draw]]", "generatedImage": False}
            ]
        finally:
            await browser.close()


async def test_long_text_paste_succeeds_and_falls_back_when_empty(caplog):
    from pathlib import Path
    import logging
    import pytest
    from playwright.async_api import async_playwright
    from app.config import GeminiConfig

    chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    if not chrome.exists():
        pytest.skip("Chrome not installed")

    long_prompt = ("自驱引擎交接内容第一段🙂\n第二段包含  空格与换行\n\n" * 450).strip()
    assert len(long_prompt) > 10000

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=str(chrome), headless=True)
        try:
            # 1. Quill-style paste listener intercepts ClipboardEvent('paste') asynchronously and normalizes <p> newlines
            page = await browser.new_page()
            await page.set_content(
                """
                <rich-textarea>
                  <div class="ql-editor" contenteditable="true" role="textbox"></div>
                </rich-textarea>
                <script>
                  const ed = document.querySelector('.ql-editor');
                  window.pasteCount = 0;
                  ed.addEventListener('paste', (e) => {
                    e.preventDefault();
                    window.pasteCount += 1;
                    const text = e.clipboardData.getData('text/plain');
                    setTimeout(() => {
                      ed.innerHTML = text.split(/\\r?\\n/).map(line =>
                        '<p>' + (line.replace(/  /g, ' \\u00a0') || '<br>') + '</p>'
                      ).join('');
                    }, 30);
                  });
                </script>
                """
            )
            manager = BrowserGeminiManager(GeminiConfig())
            manager._page = page
            box = page.locator("div.ql-editor").first

            insert_calls = []
            orig_insert = page.keyboard.insert_text

            async def spy_insert(text):
                insert_calls.append(len(text))
                await orig_insert(text)

            page.keyboard.insert_text = spy_insert
            await manager._insert_plain_prompt(box, long_prompt)
            assert await page.evaluate("window.pasteCount") == 1
            assert insert_calls == [], "successful paste must not fall back to keyboard.insert_text"

            # 2. Skill prompt body also uses ClipboardEvent('paste') while preserving the @skill chip
            page_skill = await browser.new_page()
            await page_skill.set_content(
                """
                <rich-textarea>
                  <div class="ql-editor" contenteditable="true" role="textbox"></div>
                </rich-textarea>
                <script>
                  (() => {
                    const ed = document.querySelector('.ql-editor');
                    window.skillPasteCount = 0;
                    ed.addEventListener('paste', (e) => {
                      e.preventDefault();
                      window.skillPasteCount += 1;
                      const text = e.clipboardData.getData('text/plain');
                      const span = document.createElement('span');
                      span.textContent = ' ' + text;
                      ed.appendChild(span);
                    });
                  })();
                </script>
                """
            )
            await page_skill.evaluate(
                """() => {
                  const ed = document.querySelector('.ql-editor');
                  const chip = document.createElement('span');
                  chip.setAttribute('data-at-mention-chip', 'true');
                  chip.setAttribute('data-doc-chip-title', 'gemini-private');
                  chip.textContent = '@gemini-private';
                  ed.appendChild(chip);
                }"""
            )
            manager._page = page_skill
            orig_eval = page_skill.evaluate

            async def skill_eval(script, *args):
                if isinstance(script, str) and "at-mentions-menu-redesign-panel" in script:
                    return {"panel": True, "candidates": ["gemini-private"], "matches": 1, "selected": True}
                return await orig_eval(script, *args)

            page_skill.evaluate = skill_eval
            manager._clear_overlays = _no_overlays
            skill_insert_calls = []
            orig_skill_insert = page_skill.keyboard.insert_text

            async def noop_type(text):
                return None

            async def spy_skill_insert(text):
                if text == "gemini-private":
                    return None
                skill_insert_calls.append(len(text))
                await orig_skill_insert(text)

            page_skill.keyboard.type = noop_type
            page_skill.keyboard.insert_text = spy_skill_insert
            await manager._insert_skill_prompt(page_skill.locator("div.ql-editor").first, "gemini-private", long_prompt)
            page_skill.evaluate = orig_eval
            assert await page_skill.evaluate("window.skillPasteCount") == 1
            assert skill_insert_calls == []

            # 3. Plain contenteditable without paste handler falls back to keyboard.insert_text
            page2 = await browser.new_page()
            await page2.set_content('<div class="ql-editor" contenteditable="true" role="textbox"></div>')
            manager._page = page2
            box2 = page2.locator("div.ql-editor").first
            fallback_calls = []
            orig_insert2 = page2.keyboard.insert_text

            async def spy_insert2(text):
                fallback_calls.append(len(text))
                await orig_insert2(text)

            page2.keyboard.insert_text = spy_insert2
            fallback_prompt = "降级写入测试\n第二行\n\n结束"
            with caplog.at_level(logging.INFO, logger="gemini_web_proxy.browser"):
                await manager._insert_plain_prompt(box2, fallback_prompt)
            assert fallback_calls == [len(fallback_prompt)]
            assert "降级使用 keyboard.insert_text" in caplog.text
        finally:
            await browser.close()


@pytest.mark.parametrize("signal_kind", ["user_query", "model_response", "stop_button", "aria_busy", "box_cleared", "wrong_user", "remounted_history"])
async def test_background_send_confirm_requires_current_user_query_and_scrolls_into_view(signal_kind):
    from pathlib import Path
    import pytest
    from playwright.async_api import async_playwright
    from app.browser_client import _COMPOSER_DOM
    from app.config import GeminiConfig

    chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    if not chrome.exists():
        pytest.skip("Chrome not installed")

    signal_js = {
        "user_query": "document.body.insertAdjacentHTML('beforeend', '<user-query><user-query-content><div class=\"query-text\"><h5>Screenreader text</h5><p class=\"query-text-line\"><span data-at-mention-chip=\"true\">Skill</span>长文本草稿内容</p></div></user-query-content></user-query>')",
        "model_response": "document.body.appendChild(document.createElement('model-response'))",
        "stop_button": (
            "const s = document.createElement('button');"
            "s.className = 'stop-button'; s.textContent = 'Stop'; document.body.appendChild(s);"
        ),
        "aria_busy": (
            "const m = document.createElement('div');"
            "m.setAttribute('aria-busy', 'true'); m.textContent = 'loading'; document.body.appendChild(m);"
        ),
        "box_cleared": "document.querySelector('.ql-editor').innerHTML = '<p><br></p>';",
        "wrong_user": "document.body.insertAdjacentHTML('beforeend', '<user-query>wrong</user-query>')",
        "remounted_history": "document.querySelector('user-query').replaceWith(document.querySelector('user-query').cloneNode(true))",
    }[signal_kind]

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=str(chrome), headless=True)
        try:
            page = await browser.new_page(viewport={"width": 800, "height": 400})
            # Put a tall spacer above composer so the send button starts off-screen (stretched input scenario)
            await page.set_content(
                f"""
                <div style="height: 1200px;"></div>
                <user-query>长文本草稿内容</user-query>
                <input-area-v2>
                  <div class="ql-editor" contenteditable="true" role="textbox">长文本草稿内容</div>
                  <button aria-label="Send" id="send-btn">Send</button>
                </input-area-v2>
                <script>
                  window.sent = 0;
                  window.clickedTop = -1;
                  document.getElementById('send-btn').addEventListener('click', (e) => {{
                    if (!e.isTrusted) return;
                    window.sent += 1;
                    window.clickedTop = e.currentTarget.getBoundingClientRect().top;
                    setTimeout(() => {{ {signal_js} }}, 150);
                  }});
                </script>
                """
            )
            manager = BrowserGeminiManager(GeminiConfig())
            manager._page = page
            box = page.locator(".ql-editor").first
            btn = page.locator("#send-btn")
            # Confirm send button is initially outside the viewport
            initial_top = await btn.evaluate("el => el.getBoundingClientRect().top")
            assert initial_top > 400

            data = {
                "expected": "about:blank",
                "isNew": False,
                "box": await box.element_handle(),
                "selectors": _COMPOSER_DOM,
                "files": 0,
                "promptLen": 8000,
                "prompt": "长文本草稿内容",
            }
            if signal_kind == "user_query":
                assert await manager._click_send_once(btn, data, confirm_timeout_ms=1000) is True
            else:
                with pytest.raises(TimeoutError, match="未确认提交"):
                    await manager._click_send_once(btn, data, confirm_timeout_ms=400)
            assert await page.evaluate("window.sent") == 1
            clicked_top = await page.evaluate("window.clickedTop")
            assert 0 <= clicked_top <= 400
        finally:
            await browser.close()


async def test_send_confirm_timeout_never_duplicates_send_and_logs_diagnostics(caplog):
    from pathlib import Path
    import logging
    import pytest
    from playwright.async_api import async_playwright
    from app.browser_client import BrowserChatSession, _COMPOSER_DOM
    from app.config import GeminiConfig

    chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    if not chrome.exists():
        pytest.skip("Chrome not installed")

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=str(chrome), headless=True)
        try:
            page = await browser.new_page()
            await page.route(
                "https://gemini.google.com/app/stuckchat",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html",
                    body="""
                    <user-query>history</user-query>
                    <model-response><div class="markdown">old reply</div></model-response>
                    <input-area-v2>
                      <div class="ql-editor" contenteditable="true" role="textbox"></div>
                      <button aria-label="Send" id="send-btn">Send</button>
                    </input-area-v2>
                    <script>
                      window.clickCount = 0;
                      window.enterCount = 0;
                      document.getElementById('send-btn').addEventListener('click', (e) => {
                        if (e.isTrusted) {
                          window.clickCount += 1;
                          sessionStorage.clickCount = String(Number(sessionStorage.clickCount || 0) + 1);
                        }
                        // Intentionally do NOT emit user-query, model-response, stop button, or clear box.
                      });
                      document.addEventListener('keydown', (e) => {
                        if (e.key === 'Enter') window.enterCount += 1;
                      });
                    </script>
                    """,
                ),
            )
            await page.goto("https://gemini.google.com/app/stuckchat")

            manager = BrowserGeminiManager(GeminiConfig())
            manager._browser = browser
            manager._context = _FakeContext([page])
            manager._page = page
            manager._scope_pages["private"] = page
            manager._page_targets["private"] = "target-1"
            manager._clear_overlays = _no_overlays

            async def noop_restore(*args, **kwargs):
                pass

            async def noop_select(*args, **kwargs):
                pass

            async def noop_unload(*args, **kwargs):
                pass

            manager._restore_bound_conversation = noop_restore
            manager._select_model_and_thinking = noop_select
            manager._set_unload_guard = noop_unload
            manager._restore_minimized_window = noop_restore
            manager._check_limit_notice = noop_restore

            orig_click_once = manager._click_send_once

            async def fast_confirm_click(button, data):
                return await orig_click_once(button, data, confirm_timeout_ms=350)

            manager._click_send_once = fast_confirm_click

            claimed = []
            not_sent_called = []

            async def before_send(target_id=""):
                claimed.append(target_id)

            async def on_not_sent():
                not_sent_called.append(True)

            async def on_conversation(url):
                pass

            session = BrowserChatSession(
                manager,
                cid="https://gemini.google.com/app/stuckchat",
                browser_thinking="medium",
                before_send=before_send,
                on_conversation=on_conversation,
                on_not_sent=on_not_sent,
                scope="private",
                session_key="private",
            )

            with caplog.at_level(logging.ERROR, logger="gemini_web_proxy.browser"):
                with pytest.raises(TimeoutError, match="未确认提交"):
                    await session.send_message("这是不会自动重发的长消息内容")

            # Strictly clicked once, never pressed Enter, never retried, receipt retained (on_not_sent not called)
            assert await page.evaluate("window.clickCount") == 0  # recovery reloaded the document
            assert await page.evaluate("sessionStorage.clickCount") == "1"
            assert await page.evaluate("window.enterCount") == 0
            assert len(claimed) == 1
            assert not_sent_called == []
            assert "https://gemini.google.com/app/stuckchat" in manager._uncertain_urls

            # Diagnostic log must contain all required fields
            log_text = caplog.text
            for field in (
                "stage=send-confirm",
                "prompt_len=14",
                "box_text_len=0",
                "send_btn_exists=True",
                "send_btn_disabled=False",
                "user_query_count=1",
                "reason=submission_unconfirmed",
            ):
                assert field in log_text, f"missing diagnostic field {field!r} in {log_text!r}"
        finally:
            await browser.close()


@pytest.mark.parametrize("corrupt_native", [False, True])
async def test_plain_input_reenters_markdown_bullets_as_literal_text(corrupt_native):
    from pathlib import Path
    from unittest.mock import patch
    from playwright.async_api import async_playwright
    from app.browser_client import BrowserInputError, _normalize_input_text
    from app.config import GeminiConfig

    chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    if not chrome.exists():
        pytest.skip("Chrome not installed")
    prompt = "Test:\n- first\n- second\n- third"
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=str(chrome), headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('<div contenteditable="true"></div>')
            box = page.locator('[contenteditable]')
            await box.evaluate("""(el, corrupt) => {
                el.addEventListener('paste', event => {
                    event.preventDefault();
                    el.innerHTML = '<p>Test:</p><ul><li>first</li><li>second</li><li>third</li></ul>';
                });
                el.addEventListener('input', event => {
                    if (event.inputType !== 'insertText') return;
                    if (corrupt) el.textContent = el.innerText.replace('first', 'wrong');
                });
            }""", corrupt_native)
            manager = BrowserGeminiManager(GeminiConfig())
            manager._page = page
            with patch.object(page.keyboard, "insert_text", wraps=page.keyboard.insert_text) as native_insert:
                if corrupt_native:
                    with pytest.raises(BrowserInputError):
                        await manager._insert_plain_prompt(box, prompt)
                else:
                    await manager._insert_plain_prompt(box, prompt)
                    assert _normalize_input_text(await box.inner_text()) == _normalize_input_text(prompt)
                native_insert.assert_awaited_once_with(prompt)
            assert not await box.locator('ul > li').count()
        finally:
            await browser.close()


async def test_plain_input_and_send_ready_failures_log_full_diagnostics(caplog):
    from pathlib import Path
    import logging
    import pytest
    from playwright.async_api import async_playwright
    from app.browser_client import BrowserInputError
    from app.config import GeminiConfig

    chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    if not chrome.exists():
        pytest.skip("Chrome not installed")

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=str(chrome), headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <user-query>q1</user-query>
                <user-query>q2</user-query>
                <div class="ql-editor" contenteditable="true" role="textbox"></div>
                <button aria-label="Send" disabled>Send</button>
                <script>
                  document.querySelector('.ql-editor').addEventListener('paste', (e) => {
                    e.preventDefault();
                    e.currentTarget.textContent = 'truncated';
                  });
                </script>
                """
            )
            manager = BrowserGeminiManager(GeminiConfig())
            manager._page = page
            box = page.locator(".ql-editor").first

            caplog.clear()
            with caplog.at_level(logging.ERROR, logger="gemini_web_proxy.browser"):
                with pytest.raises(BrowserInputError):
                    await manager._insert_plain_prompt(box, "完整输入内容必须全部保留")

            for field in (
                "stage=plain-input",
                "prompt_len=12",
                "box_text_len=9",
                "send_btn_exists=True",
                "send_btn_disabled=True",
                "user_query_count=2",
                "content_check=failed",
            ):
                assert field in caplog.text, f"missing diagnostic field {field!r} in {caplog.text!r}"
        finally:
            await browser.close()


async def test_response_js_strips_model_thoughts_before_selecting_markdown():
    from pathlib import Path
    import pytest
    from playwright.async_api import async_playwright
    from app.browser_client import _RESPONSE_JS

    chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    if not chrome.exists():
        pytest.skip("Chrome not installed")

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=str(chrome), headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <model-response>
                  <model-thoughts>
                    <div class="thoughts-container">
                      <div class="markdown markdown-main-panel">内部思考草稿：绝对不能发到群里</div>
                    </div>
                  </model-thoughts>
                  <message-content>
                    <div class="markdown markdown-main-panel">真正要发的群聊回复喵</div>
                  </message-content>
                </model-response>
                <model-response>
                  <model-thoughts>
                    <div class="thoughts-container">
                      <div class="markdown">仍在思考中还未输出正文</div>
                    </div>
                  </model-thoughts>
                </model-response>
                <model-response>
                  <message-content>
                    <div class="markdown">普通无思考块的正常回复</div>
                  </message-content>
                </model-response>
                """
            )
            results = await page.evaluate(_RESPONSE_JS)
            assert [item["text"] for item in results] == [
                "真正要发的群聊回复喵",
                "",
                "普通无思考块的正常回复",
            ]
        finally:
            await browser.close()

async def test_native_draw_dom_scopes_loading_stop_edit_and_races():
    from pathlib import Path
    import pytest
    from playwright.async_api import async_playwright
    from app.config import GeminiConfig

    chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    if not chrome.exists():
        pytest.skip("Chrome not installed")
    url = "https://gemini.google.com/app/fixture"
    html = """
    <style>user-query, model-response, input-area-v2, rich-textarea, thinking-overlay {display: block}</style>
    <div class="conversation-container">
      <user-query>history</user-query>
      <model-response>historical
        <thinking-overlay><div class="thinking-container">
          <span class="animated-thinking-content">Creating your image</span>
        </div></thinking-overlay>
      </model-response>
    </div>
    <button aria-label="停止回答" onclick="window.wrong = true">other panel</button>
    <input-area-v2><rich-textarea><div contenteditable="true">draft</div></rich-textarea></input-area-v2>
    <script>
      window.addTurn = (label, structural) => {
        const turn = document.createElement('div');
        turn.className = 'conversation-container';
        turn.innerHTML = '<user-query>draw request<img class="preview-image" src="/fixture.jpg"></user-query>' +
            '<model-response><div class="markdown">[[draw]]solo[[/draw]]</div></model-response>';
        document.body.append(turn);
        const response = turn.querySelector('model-response');
        if (structural) {
          response.insertAdjacentHTML('beforeend', '<thinking-overlay><div class="thinking-container">' +
            '<span class="animated-thinking-content">' + label + '</span></div></thinking-overlay>');
        } else {
          response.querySelector('.markdown').textContent = label;
        }
        const stop = document.createElement('button');
        stop.setAttribute('aria-label', '停止回答');
        stop.textContent = 'Stop';
        stop.onclick = event => {
          if (!event.isTrusted || window.ignoreStop) return;
          stop.remove();
          response.querySelector('thinking-overlay')?.remove();
          window.stopped = true;
        };
        document.querySelector('input-area-v2').append(stop);
      };
    </script>
    """
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=str(chrome), headless=True)
        try:
            page = await browser.new_page()
            await page.route("https://gemini.google.com/**", lambda r: r.fulfill(
                content_type="text/html; charset=utf-8", body=html if r.request.is_navigation_request() else "",
            ))
            manager = BrowserGeminiManager(GeminiConfig())
            manager._page = page
            async def arrange(label, structural=True):
                await page.goto(url)
                assert (await manager._native_draw_dom("arm", url, "r", prompt="draw request"))["armed"]
                assert not (await manager._native_draw_dom("scan", url, "r")).get("owned")
                await page.evaluate("args => window.addTurn(...args)", [label, structural])

            await arrange("Creating your image", structural=False)
            assert not (await manager._native_draw_dom("scan", url, "r"))["signal"]
            assert not (await manager._native_draw_dom("scan", url, "other")).get("owned")
            await arrange("正在创建您的图片")
            assert (await manager._native_draw_dom("scan", url, "r"))["signal"]
            assert await manager._stop_native_draw(url, "r") == "stopped"
            assert await page.evaluate("window.stopped === true && !window.wrong")

            await arrange("Creating your image")
            await page.locator("model-response").last.evaluate("""el => {
                el.insertAdjacentHTML('beforeend','<generated-image><img src="/generated.jpg" width="20" height="20"></generated-image>');
            }""")
            assert await manager._stop_native_draw(url, "r") == "landed"
            assert not await page.evaluate("Boolean(window.stopped)")

            await arrange("Creating your image")
            prepared = await manager._native_draw_dom("stop", url, "r")
            assert prepared.get("button")
            await page.evaluate("""() => history.replaceState({}, '', '/app/different')""")
            await page.locator("button[data-relay-native-button]").click()
            assert not await page.evaluate("Boolean(window.stopped)")

            await arrange("Creating your image")
            await page.evaluate("window.ignoreStop = true")
            assert await manager._stop_native_draw(url, "r") == "stop_unconfirmed"
        finally:
            await browser.close()

@pytest.mark.parametrize("recovery", ["reply", "no-reply", "progress"])
async def test_confirmed_turn_recovery_uses_progress_even_with_stop_button(recovery):
    import os
    from playwright.async_api import async_playwright
    from app.browser_client import BrowserChatSession, BrowserConversationMissingError, BrowserReplyMissingError
    from app.config import GeminiConfig

    url = "https://gemini.google.com/app/reload-fixture"
    history = '<div class="conversation-container"><user-query>old</user-query><model-response>old reply</model-response></div>'
    pending = '<div class="conversation-container" id="current"><user-query>this request</user-query></div>'
    recovered = pending.replace("</div>", "<model-response>right reply</model-response></div>")
    stop = '<button class="stop-button" aria-label="Stop">Stop</button>'
    next_html = recovered if recovery == "reply" else pending + stop
    later = '<div class="conversation-container"><user-query>other</user-query><model-response>wrong reply</model-response></div>'
    editor = """
      <input-area-v2>
        <div class="ql-editor" contenteditable="true"></div><button aria-label="Send">Send</button>
      </input-area-v2>
      <script>
        document.querySelector('button').onclick = event => {
          if (!event.isTrusted) return;
          sessionStorage.clicks = String(Number(sessionStorage.clicks || 0) + 1);
          document.querySelector('.conversation-container').insertAdjacentHTML('afterend', PENDING + STOP);
          if (PROGRESS) {
            const turn = document.getElementById('current');
            turn.insertAdjacentHTML('beforeend', '<model-response></model-response>');
            const response = turn.querySelector('model-response');
            let counter = 0;
            const timer = setInterval(() => { response.textContent = 'progress ' + ++counter; }, 300);
            setTimeout(() => {
              clearInterval(timer);
              response.textContent = 'right reply';
              document.querySelector('.stop-button').remove();
            }, 4200);
          }
        };
      </script>
    """
    editor = editor.replace("PENDING", repr(pending)).replace("STOP", repr(stop))
    editor = editor.replace("PROGRESS", "true" if recovery == "progress" else "false")
    loads = 0

    async def serve(route):
        nonlocal loads
        loads += 1
        await route.fulfill(
            content_type="text/html",
            body=history + (editor if loads == 1 else next_html + (later if recovery == "reply" else "") + editor),
        )

    chrome = os.path.join(os.environ.get("ProgramFiles", "C:/Program Files"), "Google/Chrome/Application/chrome.exe")
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=chrome, headless=True)
        try:
            page = await browser.new_page()
            await page.route(url, serve)
            await page.goto(url)
            manager = BrowserGeminiManager(GeminiConfig(request_timeout=8, rebind_missing_conversation=True))
            manager._browser = browser
            manager._page = page
            manager._context = _FakeContext([page])
            manager._scope_pages["private"] = page

            async def noop(*args, **kwargs):
                pass

            manager._restore_bound_conversation = noop
            manager._set_unload_guard = noop
            manager._select_model_and_thinking = noop
            manager._restore_minimized_window = noop
            manager._check_limit_notice = noop
            manager._clear_overlays = noop
            session = BrowserChatSession(
                manager, cid=url, browser_thinking="medium", scope="private",
                before_send=noop, on_conversation=noop,
            )
            if recovery == "no-reply":
                with pytest.raises(BrowserReplyMissingError):
                    await session.send_message("this request")
                old_url, anchor, failed_at = manager._stalled_turns[""]
                manager._stalled_turns[""] = (old_url, anchor, failed_at - 16)
                with pytest.raises(BrowserConversationMissingError):
                    await session.send_message("a fresh request")
            else:
                reply = await session.send_message("this request")
                assert reply.text == "right reply"
            assert loads == (1 if recovery == "progress" else 2)
            assert await page.evaluate("sessionStorage.clicks") == "1"
        finally:
            await browser.close()


async def test_maintenance_defers_active_requests_and_restarts_only_once(monkeypatch):
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.config import GeminiConfig

    manager = BrowserGeminiManager(GeminiConfig())
    manager._browser = SimpleNamespace(is_connected=lambda: True)
    manager._last_restart = time.monotonic() - 30000
    monkeypatch.setattr(manager, "_uses_local_windows_chrome", lambda: True)
    monkeypatch.setattr(manager, "_inspect_dedicated_browser", AsyncMock(return_value={
        "pid": 12, "processes": 6, "workingMiB": 600, "freeMiB": 8000, "totalMiB": 16000,
    }))
    monkeypatch.setattr(manager, "_maintenance_pages", AsyncMock(return_value=[]))
    restart = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_restart_dedicated_browser", restart)

    await manager.maintain(lambda: False)
    manager._active_sessions.add("busy")
    await manager.maintain(lambda: True)
    restart.assert_not_awaited()
    manager._active_sessions.clear()
    await manager.maintain(lambda: True)
    await manager.maintain(lambda: True)
    restart.assert_awaited_once_with(12)
    assert manager.is_idle()
