"""增量消息提取 / session_key 解析 / prompt 组装。"""

import pytest

from app.api.schemas import ChatMessage, ImageURL, ContentPartImage, ContentPartText
from app.incremental import (
    build_prompt,
    extract_session_tag,
    last_user_message,
    resolve_session_key,
)


def _msgs(*pairs):
    return [ChatMessage(role=r, content=c) for r, c in pairs]


def test_last_user_message():
    ms = _msgs(("system", "sys"), ("user", "第一轮"), ("assistant", "回"), ("user", "第二轮"))
    assert last_user_message(ms).text_content() == "第二轮"


@pytest.mark.parametrize("separator", ["\n", "\r\n"])
@pytest.mark.parametrize(
    ("background", "speech", "brief"),
    [
        ("（你现在心情不错，因为合成原因。这会自然地影响你说话：慢慢说。）", "第一段\n第二段", "第一段\n第二段"),
        ("[想] 比较想要：休息", "想聊聊吗？", "想聊聊吗？"),
        ("[知识库] 参考资料\n资料第二行", "【群聊 测试群】新消息（1 条）\n[1] [08:30] [非主人] 测试成员：今晚有空吗？", "【群聊 测试群】新消息（1 条）\n今晚有空吗？"),
        ("[印象] 喜欢阅读", "【私聊】[08:30] [主人] 测试成员：新书好看吗？", "新书好看吗？"),
    ],
)
def test_single_newline_background_dedup_preserves_current_speech(background, speech, brief, separator):
    from app.incremental import brief_user_message, filter_conversation_context, prepare_browser_user_text

    combined = separator.join((background, speech))
    first, seen, mood = filter_conversation_context(combined, set(), "")
    assert speech in first
    assert first.startswith(background.split("，因为")[0])
    assert prepare_browser_user_text(first).endswith(speech)

    repeated, _, _ = filter_conversation_context(combined, seen, mood)
    assert repeated == speech
    assert filter_conversation_context(background, seen, mood)[0] == ""
    assert brief_user_message(ChatMessage(role="user", content=[{"type": "text", "text": combined}])) == brief


def test_multipart_background_paragraphs_do_not_become_current_speech():
    from app.incremental import brief_user_message

    message = ChatMessage(role="user", content=[
        {"type": "text", "text": "[知识库] 资料\n\n资料内部段落"},
        {"type": "text", "text": "本轮问题"},
    ])
    assert brief_user_message(message) == "本轮问题"


def test_historical_speaker_lines_still_deduplicate():
    from app.incremental import filter_conversation_context

    history = "【历史备忘】\n[08:30] [主人] 测试成员：已发生的事"
    first, seen, mood = filter_conversation_context(history, set(), "")
    assert first == history
    assert filter_conversation_context(history, seen, mood)[0] == ""


def test_context_archive_delta_and_current_speech_survive():
    from app.incremental import filter_conversation_context
    def prompt(lines):
        return '【同一人格、同一聊天的对话资料】\n近期原话（先新后旧）：\n' + '\n'.join(lines) + '\n【对话资料结束】\n\n本轮问题'
    first, seen, mood = filter_conversation_context(prompt(['旧事件甲', '旧事件乙']), set(), '')
    second, seen, mood = filter_conversation_context(prompt(['新事件丙', '旧事件甲', '旧事件乙']), seen, mood)
    assert '旧事件甲' in first
    assert '新事件丙' in second and '本轮问题' in second
    assert '旧事件甲' not in second and '旧事件乙' not in second
    fresh, _, _ = filter_conversation_context(prompt(['旧事件甲']), set(), '')
    assert '旧事件甲' in fresh


def test_cross_context_namespace_and_grouped_delta():
    from app.incremental import filter_conversation_context
    _, seen, mood = filter_conversation_context('[刚才] 同一事件', set(), '')
    out, seen, mood = filter_conversation_context('[别处] 同一事件', seen, mood)
    assert '同一事件' in out
    _, seen, mood = filter_conversation_context('[别处] 【甲群】[18:00] 主人：旧事；[19:00] 你：另一事', seen, mood)
    out, _, _ = filter_conversation_context('[别处] 【甲群】[18:00] 主人：旧事；[19:00] 你：另一事；[20:00] 主人：新事\n【乙群】[18:00] 主人：旧事', seen, mood)
    assert '【甲群】[20:00]' in out and '【乙群】' in out
    assert '另一事' not in out
    out, _, _ = filter_conversation_context('[别处] 【甲群】[21:00] 主人：旧事', seen, mood)
    assert '[21:00]' in out


def test_perception_tail_is_sent_but_never_real_speech():
    from app.incremental import brief_user_text, prepare_browser_user_text
    status = '【当前陪看状态】\n正在看测试视频\n\n已确认的画面细节'
    raw = '[印象] 旧印象\n\n问题\n\n' + status
    assert brief_user_text(raw) == '问题'
    assert prepare_browser_user_text(raw).endswith(status)


def test_last_user_skips_assistant_tail():
    ms = _msgs(("user", "你好"), ("assistant", "嗯"))
    assert last_user_message(ms).text_content() == "你好"


def test_extract_session_tag():
    text, tag = extract_session_tag("[session:group:123] 大家好")
    assert tag == "group:123"
    assert text.strip() == "大家好"
    text2, tag2 = extract_session_tag("没有标签")
    assert tag2 is None
    assert text2 == "没有标签"


def test_session_key_priority_header():
    ms = _msgs(("user", "hi"))
    key, src = resolve_session_key(
        headers={"X-Session-Key": "group:1"},
        user_field="other",
        messages=ms,
        header_names=["x-session-key"],
    )
    assert key == "group:1"
    assert src.startswith("header:")


def test_session_key_opencode_header():
    """支持通过 x-opencode-session 请求头隔离不同客户端会话。"""
    ms = _msgs(("system", "人设"), ("user", "hi"))
    key, src = resolve_session_key(
        headers={"x-opencode-session": "sess-abc"},
        user_field=None,
        messages=ms,
        header_names=["x-session-key", "x-opencode-session"],
    )
    assert key == "sess-abc"


def test_session_key_user_field():
    ms = _msgs(("user", "hi"))
    key, src = resolve_session_key(
        headers={},
        user_field="group:100000001",
        messages=ms,
        header_names=["x-session-key"],
    )
    assert key == "group:100000001"
    assert src == "body.user"


def test_session_key_from_tag():
    ms = _msgs(("user", "[session:bilibili:x] 弹幕"))
    key, src = resolve_session_key(
        headers={}, user_field=None, messages=ms, header_names=[]
    )
    assert key == "bilibili:x"
    assert src == "tag.session"


def test_session_key_fingerprint_stable():
    ms = _msgs(("system", "同一套系统提示"), ("user", "第一条"))
    k1, s1 = resolve_session_key(headers={}, user_field=None, messages=ms, header_names=[])
    ms2 = _msgs(("system", "同一套系统提示"), ("user", "第一条"), ("assistant", "好"), ("user", "第二条"))
    k2, s2 = resolve_session_key(headers={}, user_field=None, messages=ms2, header_names=[])
    assert k1 == k2
    assert s1 == s2 == "fingerprint"
    # 不同 system → 不同会话
    ms3 = _msgs(("system", "另一个人设"), ("user", "第一条"))
    k3, _ = resolve_session_key(headers={}, user_field=None, messages=ms3, header_names=[])
    assert k3 != k1


def test_build_prompt_new_with_memory():
    class FakeMem:
        def format_block(self, max_chars=4000):
            return "[全局长期记忆]\n- 记事\n[/全局长期记忆]"

    p = build_prompt(
        user_text="今天吃什么",
        is_new_session=True,
        shared_memory=FakeMem(),
        system_text="",
        inject_system="auto",
        gem_bound=True,
        inject_memory=True,
    )
    assert p.startswith("[全局长期记忆]")
    assert p.endswith("今天吃什么")


def test_build_prompt_existing_session_only_last():
    class FakeMem:
        def format_block(self, max_chars=4000):
            return "[全局长期记忆]\n- 不该出现\n[/全局长期记忆]"

    p = build_prompt(
        user_text="第二轮",
        is_new_session=False,
        shared_memory=FakeMem(),
        system_text="system",
        inject_system="always",
        gem_bound=False,
        inject_memory=True,
    )
    assert p == "第二轮"
    assert "不该出现" not in p


def test_build_prompt_no_gem_injects_system():
    p = build_prompt(
        user_text="hi",
        is_new_session=True,
        shared_memory=None,
        system_text="你是大肥鱼",
        inject_system="auto",
        gem_bound=False,
        inject_memory=False,
    )
    assert "你是大肥鱼" in p
    assert p.endswith("hi")


def test_build_prompt_gem_bound_no_system():
    p = build_prompt(
        user_text="hi",
        is_new_session=True,
        shared_memory=None,
        system_text="你是大肥鱼",
        inject_system="auto",
        gem_bound=True,
        inject_memory=False,
    )
    assert "你是大肥鱼" not in p
    assert p == "hi"


def test_vision_content_parts():
    msg = ChatMessage(
        role="user",
        content=[
            ContentPartText(type="text", text="这是什么"),
            ContentPartImage(
                type="image_url",
                image_url=ImageURL(url="data:image/png;base64,aGVsbG8="),
            ),
        ],
    )
    assert "这是什么" in msg.text_content()
def test_video_result_text_bypasses_background_and_session_tag_filtering():
    from app.incremental import video_result_text

    text = "[video-storyboard-sheet]\n\n[印象] 字幕\n[session:引用]\n"
    literal_subtitle = "Image sha256:literal; request preview 42x42px. 字幕原话"
    message = ChatMessage(role="user", content=[
        {"type": "text", "text": text},
        {"type": "text", "text": 'Image "frame.jpg" (sha256:abc); request preview 42x42px.\nNormalized copy: fixture.jpg'},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,YQ=="}},
        {"type": "text", "text": "[印象] 另一个合法文本块"},
        {"type": "text", "text": literal_subtitle},
    ])
    assert video_result_text(message) == text + "\n\n[印象] 另一个合法文本块\n\n" + literal_subtitle


def test_brief_user_text_skips_sticker_protocol_and_receipt():
    from app.incremental import brief_user_text

    raw = (
        "【群聊 测试群】新消息（1 条）\n"
        "[12:34] [非主人] 群友：[动画表情]\n\n"
        "【表情收藏协议】本轮有 1 张可收藏的候选表情（编号 1）。喜欢才收。"
    )
    assert "表情收藏协议" not in brief_user_text(raw)
    assert "[动画表情]" in brief_user_text(raw)
    assert brief_user_text("【表情收藏回执】\n表情收藏成功，已收入表情库。") == ""
