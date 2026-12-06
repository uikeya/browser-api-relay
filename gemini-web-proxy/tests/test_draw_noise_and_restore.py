"""回归测试：图片编码噪声清理与消息排序、删除会话后的重载检测与改名取消、可选参考图上传。"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from app.browser_client import BrowserConversationMissingError, BrowserGeminiManager
from app.config import GeminiConfig
from app.incremental import prepare_browser_user_text, strip_image_metadata_noise


def test_strip_image_metadata_noise_removes_client_handles_and_base64_blobs():
    raw = (
        "【私聊】[11:20] [用户] 用户(10001)：看看这张图 [图片]\n"
        'Image "img-10001-99-1" (sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08); '
        "request preview 512x512px.\n"
        r"Normalized copy: X:\client\attachments\9f86d081884c7d659a2feaa0c55ad015.webp"
        "\nImage sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa; request preview 256x256px.\n"
        r"[image omitted to fit request image limits; Normalized copy: X:\client\x.png]" + "\n"
        "data:image/png;base64," + "A" * 120
    )
    cleaned = strip_image_metadata_noise(raw)
    assert "看看这张图" in cleaned
    assert "sha256:" not in cleaned
    assert "request preview" not in cleaned
    assert "Normalized copy" not in cleaned
    assert "image omitted" not in cleaned
    assert "data:image/png;base64" not in cleaned


def test_prepare_browser_user_text_reorders_history_before_draw_and_current_message():
    draw_first = (
        "【纯文本 Danbooru 词条编码任务】请将下面这段中文场景描述转为逗号分隔的英文标签：「猫耳少女」。\n\n"
        "[刚才] 之前一直在聊游戏和工作流。\n\n"
        "【历史备忘 · 最近3天】昨天一起测试了语音功能。\n\n"
        "【同一人格、同一聊天的对话资料】\n近期原话：测试\n【对话资料结束】"
    )
    ordered_draw = prepare_browser_user_text(draw_first)
    assert ordered_draw.index("[刚才]") < ordered_draw.index("【纯文本 Danbooru 词条编码任务】")
    assert ordered_draw.index("【历史备忘") < ordered_draw.index("【纯文本 Danbooru 词条编码任务】")
    assert ordered_draw.index("【同一人格、同一聊天的对话资料") < ordered_draw.index("【纯文本 Danbooru 词条编码任务】")
    assert ordered_draw.rstrip().endswith("猫耳少女」。")

    chat_middle = (
        "[印象] 用户喜欢星空元素。\n\n"
        "【私聊】[11:20] 用户：晚安呀\n\n"
        "【历史备忘 · 最近3天】昨天熬夜写代码。"
    )
    ordered_chat = prepare_browser_user_text(chat_middle)
    assert ordered_chat.index("[印象]") < ordered_chat.index("晚安呀")
    assert ordered_chat.index("【历史备忘") < ordered_chat.index("晚安呀")
    assert "[本轮需要回复的最新消息]" in ordered_chat
    assert ordered_chat.index("[本轮需要回复的最新消息]") < ordered_chat.index("晚安呀")

    plain = "【私聊】[11:20] 用户：早安"
    assert prepare_browser_user_text(plain) == plain


@pytest.mark.asyncio
async def test_restore_bound_conversation_reloads_when_same_url_dom_is_empty(monkeypatch):
    clock = [0.0]

    async def fake_sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    expected = "https://gemini.google.com/app/deleted-conv"

    class Page:
        def __init__(self) -> None:
            self.url = expected
            self.navigations = 0

        async def goto(self, url, **kwargs):
            self.navigations += 1
            self.url = "https://gemini.google.com/app"
            return SimpleNamespace(status=200)

        async def evaluate(self, script, *args):
            if args:
                return None
            return {"url": self.url, "users": 0, "responses": 0, "composer": True}

    manager = BrowserGeminiManager(GeminiConfig())
    manager._page = Page()

    async def no_limit():
        pass

    manager._check_limit_notice = no_limit

    with pytest.raises(BrowserConversationMissingError):
        await manager._restore_bound_conversation(expected, None, "sess:group:s-1")
    assert manager._page.navigations == 2


@pytest.mark.asyncio
async def test_prepare_missing_rebind_skips_pending_rename_task(tmp_path):
    from app.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions.sqlite")
    old_url = "https://gemini.google.com/app/deleted-1"
    session_key = "sess:group:s-1"
    rec = await store.get(session_key)
    await store.record_browser_send(session_key, "m-1", awaiting_url=True)
    assert await store.bind_strict_browser_url(rec, old_url, "m-1")
    task = await store.enqueue_rename(old_url, session_key, "测试会话")
    assert task is not None and task.status == "pending"

    assert await store.prepare_missing_browser_rebind(rec, old_url)
    assert await store.next_pending_rename() is None
    tasks = await store.list_rename_tasks()
    assert tasks[0].status == "skipped"
    store.close()


def test_image_message_strips_client_handle_and_keeps_image_upload(app_client, cfg, manager):
    cfg.gemini.backend = "browser"
    seen_prompts: list[str] = []
    seen_files: list[list[str]] = []
    cid = "https://gemini.google.com/app/imgclean"

    async def start_chat(**kwargs):
        async def send(prompt, files=None):
            seen_prompts.append(prompt)
            seen_files.append(list(files or []))
            return SimpleNamespace(text="收到图片", images=[])

        return SimpleNamespace(cid=cid, rid=cid, rcid=cid, send_message=send)

    manager.start_chat = start_chat
    png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    body = {
        "model": "gemini-web-pro",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            'Image "img-10001-1-1" (sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08); '
                            "request preview 512x512px.\n"
                            r"Normalized copy: X:\client\attachments\9f86d081884c7d65.webp"
                        ),
                    },
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png_b64}"}},
                ],
            }
        ],
    }
    resp = app_client.post("/v1/chat/completions", json=body, headers={"X-Session-Key": "img-clean-1"})
    assert resp.status_code == 200
    assert len(seen_prompts) == 1 and seen_prompts[0] == "请看图片"
    assert len(seen_files) == 1 and len(seen_files[0]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "empty", "not_readable", "upload", "none"])
async def test_optional_reference_preserves_user_upload(monkeypatch, tmp_path, failure):
    manager = BrowserGeminiManager(GeminiConfig())
    user = tmp_path / "user.png"
    user.write_bytes(b"user attachment")
    reference = tmp_path / "reference.jpg"
    if failure in ("upload", "none"):
        reference.write_bytes(b"reference image")
    if failure == "not_readable":
        reference.mkdir()
    events = []

    async def upload(box, paths, *, strict):
        events.append(("upload", paths))
        if len(paths) == 2 and failure == "upload":
            raise RuntimeError("prepared reference failed")
        return len(paths)

    async def clear(box):
        events.append(("clear", None))

    async def insert_skill(box, skill, text, thinking, model):
        events.append(("compose", text))

    async def noop(*args):
        pass

    monkeypatch.setattr(manager, "_upload_files", upload)
    monkeypatch.setattr(manager, "_clear_uploaded_previews", clear)
    monkeypatch.setattr(manager, "_insert_skill_prompt", insert_skill)
    box = SimpleNamespace(fill=noop, focus=noop)
    note = "Reference attachment note"
    prompt = "User request"
    with_note = f"{note}\n\n{prompt}"
    result = await manager._prepare_composer(
        box, prompt, [str(user)], strict=True,
        reference=("" if failure == "empty" else str(reference), note),
        browser_skill="custom-skill", browser_thinking="medium", browser_model="neon",
    )
    if failure == "upload":
        assert result == (prompt, 1)
        assert events == [
            ("compose", with_note), ("upload", [str(user), str(reference)]), ("clear", None),
            ("compose", prompt), ("upload", [str(user)]),
        ]
        assert reference.read_bytes() == b"reference image"
    elif failure == "none":
        assert result == (with_note, 2)
        assert events == [("compose", with_note), ("upload", [str(user), str(reference)])]
    else:
        assert result == (prompt, 1)
        assert events == [("compose", prompt), ("upload", [str(user)])]
    assert user.read_bytes() == b"user attachment"
