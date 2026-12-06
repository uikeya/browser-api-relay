import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from playwright.async_api import async_playwright

from app.browser_client import BrowserBusyError, BrowserGeminiManager, BrowserSendUncertainError
from app.config import GeminiConfig

URL = "https://gemini.google.com/app/load-fixture"
PROMPT = "Pinned tool result whose submit never lands"
HISTORY = '<user-query>history</user-query><model-response>old reply</model-response>'
TOAST = "无法加载完整对话。请尝试重新加载此页面。"


@pytest.mark.parametrize("failure", ["reload", "persistent", "slow", "healthy"])
async def test_bound_send_history_load_recovery(monkeypatch, failure):
    chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    if not chrome.exists():
        pytest.skip("Chrome not installed")

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=str(chrome), headless=True)
        try:
            context = await browser.new_context()
            await context.route("**/*", lambda route: route.abort())
            page = await context.new_page()
            loads = []

            async def fixture(route):
                loads.append(route.request.url)
                history = "" if failure == "persistent" and len(loads) == 3 else HISTORY
                await route.fulfill(content_type="text/html; charset=utf-8", body=f"""
                    <div id="history">{history}</div>
                    <input-area-v2>
                      <div class="ql-editor" contenteditable="true" role="textbox"></div>
                      <button aria-label="Send">Send</button>
                    </input-area-v2>
                    <button id="sidebar">Conversation</button>
                    <div role="alert"></div>
                    <script>
                      const box = document.querySelector('.ql-editor');
                      box.textContent = sessionStorage.draft || '';
                      document.querySelector('[aria-label="Send"]').onclick = e => {{
                        if (!e.isTrusted) return;
                        sessionStorage.draft = box.innerText;
                        sessionStorage.clicks = Number(sessionStorage.clicks || 0) + 1;
                        if (sessionStorage.clicks === '1') return;
                        document.querySelector('#history').insertAdjacentHTML('beforeend',
                          '<div class="conversation-container"><user-query></user-query>' +
                          '<model-response><div class="markdown">new reply</div></model-response></div>');
                        document.querySelector('.conversation-container user-query').textContent = box.innerText;
                        box.textContent = '';
                      }};
                      document.querySelector('#sidebar').onclick = () => {{
                        document.querySelector('[role="alert"]').textContent = '{TOAST}';
                      }};
                    </script>
                """)

            await page.route(URL, fixture)
            await page.goto(URL)
            manager = BrowserGeminiManager(GeminiConfig())
            manager._browser = browser
            manager._context = page.context
            manager._page = page
            manager._scope_pages["fixture"] = page
            manager._page_targets["fixture"] = "target-1"
            for method in ("_select_model_and_thinking", "_restore_minimized_window", "_clear_overlays"):
                monkeypatch.setattr(manager, method, AsyncMock())
            click = manager._click_send_once

            async def fast_confirm(button, data):
                return await click(button, data, confirm_timeout_ms=300)

            monkeypatch.setattr(manager, "_click_send_once", fast_confirm)
            claim, release, bind = AsyncMock(), AsyncMock(), AsyncMock()
            request = dict(gem_id=None, chat_url=URL, browser_thinking="medium",
                           scope="fixture", session_key="fixture", before_send=claim,
                           on_not_sent=release, on_conversation=bind)
            with pytest.raises(BrowserSendUncertainError):
                await manager._send_in_browser(prompt=PROMPT, **request)
            assert loads == [URL] * 2  # receipt reconciliation saw the hydrated old turn
            assert await page.locator("user-query").all_inner_texts() == ["history"]
            assert await page.locator(".ql-editor").inner_text() == PROMPT
            assert await page.get_by_role("button", name="Send").is_enabled()

            if failure != "healthy":
                await page.locator("#history").evaluate("el => el.replaceChildren()")
            if failure == "reload":
                await page.locator("#sidebar").click()
                assert await page.get_by_role("alert").inner_text() == TOAST
            elif failure == "slow":
                await page.locator("#history").evaluate("(el, html) => { setTimeout(() => el.innerHTML = html, 750); }", HISTORY)

            with pytest.raises(BrowserBusyError):
                await manager._send_in_browser(prompt="next eligible request", **request)
            assert loads == [URL] * (3 if failure in {"reload", "persistent"} else 2)
            assert await page.evaluate("sessionStorage.clicks") == "1"
            claim.assert_awaited_once()
            release.assert_not_awaited()
            bind.assert_not_awaited()

            monkeypatch.setattr(manager, "_uses_local_windows_chrome", lambda: True)
            monkeypatch.setattr(manager, "_inspect_dedicated_browser", AsyncMock(return_value={
                "pid": 42, "processes": 6, "workingMiB": 600, "freeMiB": 8000, "totalMiB": 16000,
            }))
            manager._last_restart = time.monotonic() - 301

            # Intercept the PID-verified graceful lifecycle boundary in the test browser.
            async def restart(pid):
                assert pid == 42
                await manager._navigate(page, URL, wait_until="domcontentloaded", timeout=5000)
                return True

            restart_browser = AsyncMock(side_effect=restart)
            monkeypatch.setattr(manager, "_restart_dedicated_browser", restart_browser)
            if failure == "persistent":
                with pytest.raises(BrowserBusyError):
                    await manager._send_in_browser(prompt="another request while unavailable", **request)
                assert loads == [URL] * 3
                assert await page.evaluate("sessionStorage.clicks") == "1"
                box = page.locator(".ql-editor")
                await box.fill("operator's new draft")
                await manager.maintain(lambda: True)
                restart_browser.assert_not_awaited()
                await box.fill(PROMPT)
                other = await page.context.new_page()
                other_url = "https://gemini.google.com/app/other-fixture"
                await other.route(other_url, lambda r: r.fulfill(
                    content_type="text/html",
                    body='<div class="ql-editor" contenteditable="true">unrelated draft</div>',
                ))
                await other.goto(other_url)
                await manager.maintain(lambda: True)
                restart_browser.assert_not_awaited()
                await other.close()

            await manager.maintain(lambda: True)
            await manager.maintain(lambda: True)
            if failure == "persistent":
                restart_browser.assert_awaited_once_with(42)
                assert loads == [URL] * 4
            else:
                restart_browser.assert_not_awaited()
            assert await page.locator("user-query").all_inner_texts() == ["history"]
            assert await page.evaluate("sessionStorage.clicks") == "1"

            if failure in {"reload", "persistent"}:
                # The receipt's 120-second cooldown still applies to the ambiguous send.
                manager._uncertain_since[URL] -= 121
                reply, url = await manager._send_in_browser(prompt="next eligible request", **request)
                assert (reply, url) == ("new reply", URL)
                assert await page.locator("user-query").all_inner_texts() == ["history", "next eligible request"]
                assert await page.evaluate("sessionStorage.clicks") == "2"
        finally:
            await browser.close()
