"""增量消息提取：复用网页版会话时只发最后一轮新增用户消息，不重发历史数组。"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from .api.schemas import ChatMessage, ContentPartImage, ContentPartText
from .shared_memory import SharedMemory

SESSION_TAG_RE = re.compile(r"\[session:([^\]\s]+)\]", re.IGNORECASE)

# 客户端注入的图片句柄与本地归一化路径噪声，以及误混入正文的 base64 图片数据
_CLIENT_IMAGE_HANDLE_RE = re.compile(
    r'Image\s+(?:"[^"\n]*"\s*\(sha256:[^)\n]*\)|sha256:[^\s;)\n]*)'
    r'(?:\s*;\s*request preview\s+\d+x\d+px\.[^\n]*|[^\n]*)'
    r'(?:\n[ \t]*Normalized copy[^\n]*)?',
    re.IGNORECASE,
)
_NORMALIZED_COPY_LINE_RE = re.compile(r"(?im)^[ \t]*Normalized copy\s*:[^\n]*\n?")
_IMAGE_OMITTED_RE = re.compile(
    r"\[image omitted (?:to fit request image limits|because this model accepts text only)[^\]]*\]",
    re.IGNORECASE,
)
_INLINE_DATA_URL_RE = re.compile(
    r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\r\n]{64,}",
    re.IGNORECASE,
)
_INLINE_BASE64_URI_RE = re.compile(r"base64://[A-Za-z0-9+/=]{64,}", re.IGNORECASE)

_BACKGROUND_BLOCK_RE = re.compile(
    r"^(?:"
    r"\[(?:印象|别处|刚才|想|主动|知识库)\]"
    r"|【(?:历史备忘|同一人格、同一聊天的对话资料|你刚上线，先补看最近|相关资料|知识库|跨通道互动提示)"
    r"|（(?:你记得这些事|刚才聊到的|你最近在别的聊天里说过的话|你最近心里比较想要|下面是你最近在几个群里|你现在(?:超开心|心情不错|平平常常|有点低落|不太开心))"
    r")"
)
_DRAW_TASK_BLOCK_RE = re.compile(
    r"^【(?:纯文本\s*Danbooru\s*词条编码任务|纯文本标签转换请求)】"
)
_MULTILINE_FENCED_BLOCKS_RE = re.compile(
    r"(?:【同一人格、同一聊天的对话资料[^\n]*】[\s\S]*?【对话资料结束】"
    r"|【你刚上线，先补看最近[^\n]*】[\s\S]*?【补看结束，接着回下面这条】"
    r"|（下面是你最近在几个群里[\s\S]*?【以上是最近群里的情况】)"
    r"|【当前陪看状态】[\s\S]*$"
)
_MOOD_RE = re.compile(r"^(（你现在(?:超开心|心情不错|平平常常|有点低落|不太开心))(?:，(?:\d+\s*(?:分钟|小时|天)前|刚才)?因为(?:[\s\S]+(?=。这会自然地影响你说话：)|[^。]+))?")
_RECALL_HEADERS = (
    ("[刚才]", "（刚才聊到的"),
    ("[印象]", "（你记得这些事"),
    ("[别处]", "（你最近在别的聊天里说过的话"),
)
_CURRENT_HEADER = "[本轮需要回复的最新消息]"
_PERCEPTION_HEADER = "【当前陪看状态】"
_MEMORY_ID_RE = re.compile(r"^\[记忆#([a-f0-9]{12})\]\s*")
_PACKAGED_BACKGROUND_RE = re.compile(r"^\[以下为背景记忆[^\]\n]*(?:\]|$)")
_SPEAKER_RE = re.compile(r"^(?:【(?:私聊|群聊[^】\n]*)】\s*)?(?:\[\d+\]\s*)?\[\d{1,2}:\d{2}\]\s*(?:\[(?:主人|非主人)\]\s*)?[^：:\n]{1,60}[：:]\s*", re.M)
_BLOCK_BREAK_RE = re.compile(
    r"\n{2,}|\n(?=\[(?:刚才|印象|别处|想|主动|知识库|本轮需要回复的最新消息)\]"
    r"|【当前陪看状态】|（(?:你现在(?:超开心|心情不错|平平常常|有点低落|不太开心)|你记得这些事|刚才聊到的|你最近在别的聊天里说过的话|下面是你最近在几个群里))"
)
_BACKGROUND_SPEECH_BREAK_RE = re.compile(
    r"^(?:\[想\][^\n]*|（[^\n]*）)[ \t]*\n"
    r"|\n(?=[ \t]*(?:\[本轮需要回复的最新消息\]|【私聊】|【群聊[^】\n]*】新消息"
    r"|\[\d+\][ \t]*\[\d{1,2}:\d{2}\][ \t]*\[(?:主人|非主人)\]))"
)


def strip_image_metadata_noise(text: str) -> str:
    """剥离 客户端图片句柄（sha256 / request preview / Normalized copy）及正文中的大段图片编码。"""
    cleaned = str(text or "")
    if not cleaned:
        return ""
    cleaned = _CLIENT_IMAGE_HANDLE_RE.sub("", cleaned)
    cleaned = _NORMALIZED_COPY_LINE_RE.sub("", cleaned)
    cleaned = _IMAGE_OMITTED_RE.sub("", cleaned)
    cleaned = _INLINE_DATA_URL_RE.sub("", cleaned)
    cleaned = _INLINE_BASE64_URI_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def video_result_text(message: ChatMessage) -> str:
    """Keep the original video manifest, excluding only separate client image-handle blocks."""
    if not isinstance(message.content, list):
        return message.text_content()
    parts = []
    for index, block in enumerate(message.content):
        if not isinstance(block, ContentPartText):
            continue
        following = message.content[index + 1:index + 2]
        if (following and isinstance(following[0], ContentPartImage)
                and "; request preview " in block.text.lower() and _CLIENT_IMAGE_HANDLE_RE.fullmatch(block.text.strip())):
            continue
        parts.append(block.text)
    return "\n\n".join(parts)


def _background_speech_start(block: str) -> int:
    """定位附在背景后的正文，保留历史资料中的说话人行。"""
    boundary = _MULTILINE_FENCED_BLOCKS_RE.match(block) or _BACKGROUND_SPEECH_BREAK_RE.search(block)
    return boundary.end() if boundary else len(block)


def _split_logical_blocks(text: str) -> list[str]:
    """按段落和当前发言边界切分，保留带起止标记的多行历史资料。"""
    text = text.replace("\r\n", "\n")
    blocks: list[str] = []

    def append_unfenced(chunk: str) -> None:
        for part in _BLOCK_BREAK_RE.split(chunk):
            part = part.strip()
            if not part:
                continue
            if _BACKGROUND_BLOCK_RE.match(part):
                boundary = _background_speech_start(part)
                if boundary < len(part):
                    blocks.append(part[:boundary].rstrip())
                    part = part[boundary:].lstrip()
            blocks.append(part)

    pos = 0
    for match in _MULTILINE_FENCED_BLOCKS_RE.finditer(text):
        append_unfenced(text[pos:match.start()])
        blocks.append(match.group(0).strip())
        pos = match.end()
    append_unfenced(text[pos:])
    return blocks


def brief_user_message(message: ChatMessage) -> str:
    if not isinstance(message.content, list):
        return brief_user_text(message.text_content())
    kept = []
    for part in message.text_parts():
        part = part.lstrip().replace("\r\n", "\n")
        if _BACKGROUND_BLOCK_RE.match(part):
            part = part[_background_speech_start(part):]
        if speech := brief_user_text(part):
            kept.append(speech)
    return "\n\n".join(kept)


def brief_user_text(text: str) -> str:
    """提取真实发言；旧缓冲中已截断的背景前缀直接丢弃。"""
    blocks = _split_logical_blocks(strip_image_metadata_noise(text))
    explicitly_current = any(block.startswith(_CURRENT_HEADER) for block in blocks)
    in_background = False
    kept = []
    for block in blocks:
        if _PACKAGED_BACKGROUND_RE.match(block):
            in_background = explicitly_current
            continue
        if block.startswith(_CURRENT_HEADER):
            in_background = False
            block = block[len(_CURRENT_HEADER):].strip()
        if (in_background or block.startswith(_PERCEPTION_HEADER) or _BACKGROUND_BLOCK_RE.match(block) or _DRAW_TASK_BLOCK_RE.match(block)
                or block.startswith(("【工具执行回执】", "【表情收藏协议】", "【表情收藏回执】", "（空消息）", "[接续上一段对话"))):
            continue
        block = _SPEAKER_RE.sub("", block).strip()
        if block:
            kept.append(block)
    return "\n\n".join(kept)


def filter_conversation_context(
    text: str, seen: set[str], mood: str, memory_ids: dict[str, str] | None = None,
) -> tuple[str, set[str], str]:
    """计算当前网页会话的新条目，保留其余文本块的顺序。"""
    seen = set(seen)
    kept = []
    recent_items = []
    recent_index = None
    for block in _split_logical_blocks(strip_image_metadata_noise(text)):
        mood_match = _MOOD_RE.match(block)
        if mood_match:
            stage = mood_match.group(1)
            if stage != mood and (mood or not stage.endswith("平平常常")):
                kept.append(stage + block[mood_match.end():])
            mood = stage
            continue
        header = next(((tag, legacy) for tag, legacy in _RECALL_HEADERS
                       if block.startswith((tag, legacy))), None)
        if header is None:
            if _BACKGROUND_BLOCK_RE.match(block):
                lines = block.splitlines()
                title = lines[0]
                # Historical evidence is delivered by line, not as a changing full snapshot.
                if len(lines) > 1 and title.startswith(('【同一人格、同一聊天的对话资料', '【你刚上线，先补看最近', '【历史备忘', '（下面是你最近在几个群里')):
                    fresh = []
                    ending = ''
                    for line in lines[1:]:
                        if line.startswith(('【对话资料结束】', '【补看结束，接着回下面这条】', '【以上是最近群里的情况】')):
                            ending = line
                            continue
                        if not line.strip() or line in ('近期原话（先新后旧）：', '相关较早片段：'):
                            continue
                        key = hashlib.sha256(('archive:' + line.strip()).encode()).hexdigest()
                        if key not in seen:
                            seen.add(key)
                            fresh.append(line)
                    if fresh:
                        kept.append('\n'.join([title, *fresh, *([ending] if ending else [])]))
                    continue
                key = hashlib.sha256(('background:' + block).encode()).hexdigest()
                if key in seen:
                    continue
                seen.add(key)
            kept.append(block)
            continue
        tag, legacy = header
        if block.startswith(legacy):
            _, delimiter, body = block.partition("：")
            if not delimiter:
                kept.append(block)
                continue
            body = body.removesuffix("）")
        else:
            body = block[len(tag):]
        items = []
        source = ''
        emitted_source = ''
        for item in re.split(r"[；\n]", body):
            item = item.strip()
            group = re.match(r'^(【[^】\n]+】)(.*)$', item) if tag == '[别处]' else None
            if group:
                source, item = group.groups()
            identity = _MEMORY_ID_RE.match(item) if tag == "[印象]" else None
            id_key = "id:" + identity.group(1) if identity else ""
            if identity:
                item = item[identity.end():]
            elif tag == "[印象]" and memory_ids:
                marker = memory_ids.get(hashlib.sha256(item.encode()).hexdigest()[:24])
                if marker:
                    id_key = "id:" + marker
            normalized = item if tag == '[别处]' else re.sub(r"^(?:\[[^\]\n]+\]\s*)+", "", item)
            normalized = re.sub(r"[^\w]+", "", normalized.casefold())
            if not normalized:
                continue
            key = hashlib.sha256((tag + source + normalized).encode()).hexdigest()
            if key not in seen and id_key not in seen:
                seen.add(key)
                if id_key:
                    seen.add(id_key)
                items.append((source if source != emitted_source else '') + item)
                emitted_source = source
        if items and tag == "[刚才]":
            if recent_index is None:
                recent_index = len(kept)
                kept.append("")
            recent_items.extend(items)
        elif items:
            kept.append(tag + " " + "；".join(items))
    if recent_index is not None:
        kept[recent_index] = "[刚才] " + "；".join(recent_items)
    return "\n\n".join(kept), seen, mood


def prepare_browser_user_text(text: str) -> str:
    """清理图片编码噪声并规范发往 Gemini 网页端的消息顺序：背景/历史在前，本轮发言或画图任务在最后。"""
    cleaned = strip_image_metadata_noise(text)
    if not cleaned:
        return ""
    blocks = _split_logical_blocks(cleaned)
    status = [block for block in blocks if block.startswith(_PERCEPTION_HEADER)]
    if status:
        ordinary = '\n\n'.join(block for block in blocks if not block.startswith(_PERCEPTION_HEADER))
        return '\n\n'.join(filter(None, [prepare_browser_user_text(ordinary), *status]))
    if len(blocks) <= 1:
        return cleaned

    background: list[str] = []
    current: list[str] = []
    draw_tasks: list[str] = []
    for block in blocks:
        if _DRAW_TASK_BLOCK_RE.match(block):
            draw_tasks.append(block)
        elif _BACKGROUND_BLOCK_RE.match(block):
            background.append(block)
        else:
            current.append(block)

    if not background:
        if draw_tasks and current:
            return "\n\n".join(current + draw_tasks)
        return cleaned
    if not current and not draw_tasks:
        return cleaned

    sections: list[str] = []
    if draw_tasks:
        sections.append("[以下为背景记忆/历史参考，仅作画面细节补充]\n" + "\n\n".join(background))
        if current:
            sections.append("\n\n".join(current))
        sections.append("\n\n".join(draw_tasks))
    else:
        sections.append("[以下为背景记忆/历史参考，非本轮发言]\n" + "\n\n".join(background))
        sections.append("[本轮需要回复的最新消息]\n" + "\n\n".join(current))
    return "\n\n".join(sections)


def last_user_message(messages: list[ChatMessage]) -> ChatMessage | None:
    for m in reversed(messages):
        if m.role == "user":
            return m
    return None


def first_system_text(messages: list[ChatMessage]) -> str:
    for m in messages:
        if m.role == "system":
            t = m.text_content()
            if t.strip():
                return t
    return ""


def extract_session_tag(text: str) -> tuple[str, str | None]:
    """从正文提取 [session:xxx] 并剥离。返回 (干净正文, session 或 None)。"""
    m = SESSION_TAG_RE.search(text or "")
    if not m:
        return text, None
    session = m.group(1)
    cleaned = (text[: m.start()] + " " + text[m.end() :]).strip()
    return cleaned, session


def fingerprint_session(system_text: str, first_user_text: str) -> str:
    h = hashlib.sha1()
    h.update(system_text.encode("utf-8", "ignore"))
    h.update(b"\x00")
    h.update(first_user_text.encode("utf-8", "ignore"))
    return "fp-" + h.hexdigest()[:16]


def resolve_session_key(
    headers: dict[str, str],
    user_field: str | None,
    messages: list[ChatMessage],
    header_names: list[str],
) -> tuple[str, str]:
    """返回 (session_key, source)。

    优先级：
    1. 指定请求头（X-Session-Key / x-opencode-session / ...）
    2. OpenAI body.user
    3. 最新 user 消息里的 [session:xxx]（同时从正文剥离，由调用方使用返回的 clean text）
    4. system+首条 user 指纹
    5. default
    """
    lowered = {k.lower(): v for k, v in headers.items()}
    for name in header_names:
        val = (lowered.get(name.lower()) or "").strip()
        if val:
            return val, f"header:{name}"
    if user_field and str(user_field).strip():
        return str(user_field).strip(), "body.user"
    last = last_user_message(messages)
    if last is not None:
        _, tag = extract_session_tag(last.text_content())
        if tag:
            return tag, "tag.session"
    system = first_system_text(messages)
    first_user = ""
    for m in messages:
        if m.role == "user":
            first_user = m.text_content()
            break
    if system or first_user:
        return fingerprint_session(system, first_user), "fingerprint"
    return "default", "fallback"


def build_prompt(
    *,
    user_text: str,
    is_new_session: bool,
    shared_memory: SharedMemory | None,
    system_text: str,
    inject_system: str,  # auto / always / never
    gem_bound: bool,
    inject_memory: bool,
    system_max_chars: int = 4000,
    memory_max_chars: int = 4000,
    persona_prompt: str = "",
) -> str:
    """组装真正发给 Gemini 的 prompt。

    已有网页会话：只发本轮用户消息（网页版自带上下文）。
    新会话 / 重置后首轮：可前置本地人设文件（未绑 Gem 时）、共享记忆，必要时前置 system 摘录。
    """
    parts: list[str] = []
    if is_new_session:
        has_persona = bool(persona_prompt and persona_prompt.strip())
        if has_persona and not gem_bound:
            parts.append("[场景人设与规则]\n" + persona_prompt.strip())
        if inject_memory and shared_memory is not None:
            block = shared_memory.format_block(max_chars=memory_max_chars)
            if block:
                parts.append(block)
        want_system = inject_system == "always" or (
            inject_system == "auto" and not gem_bound and not has_persona
        )
        if want_system and system_text.strip():
            sys = system_text.strip()
            if len(sys) > system_max_chars:
                sys = sys[:system_max_chars] + "…"
            parts.append("[系统提示]\n" + sys)
    parts.append(user_text)
    return "\n\n".join(p for p in parts if p)


def prompt_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()[:16]
