"""OpenAI Chat Completions 请求/响应模型。"""

from __future__ import annotations

import time
import uuid
from typing import Any, Literal, Union

from pydantic import BaseModel, Field, field_validator


class ImageURL(BaseModel):
    url: str
    detail: str | None = None


class ContentPartText(BaseModel):
    type: Literal["text"]
    text: str


class ContentPartImage(BaseModel):
    type: Literal["image_url"]
    image_url: ImageURL


ContentPart = Union[ContentPartText, ContentPartImage]


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: Union[str, list[ContentPart], None] = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[dict[str, Any]] | None = None

    def text_parts(self) -> list[str]:
        if self.content is None:
            return []
        if isinstance(self.content, str):
            return [self.content]
        parts: list[str] = []
        for p in self.content:
            if isinstance(p, ContentPartText):
                parts.append(p.text)
            elif isinstance(p, dict) and p.get("type") == "text":
                parts.append(str(p.get("text") or ""))
        return parts

    def text_content(self) -> str:
        return "\n\n".join(self.text_parts())


class ChatCompletionRequest(BaseModel):
    model: str = "gemini-web-pro"
    messages: list[ChatMessage] = Field(default_factory=list)
    stream: bool = False
    stream_options: dict[str, Any] | None = None
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    user: str | None = None
    tools: list[dict[str, Any]] | None = None  # 接收但忽略：Gemini 走 XML 协议
    tool_choice: Any = None
    # 兼容一些客户端多塞的字段
    stop: Any = None
    n: int | None = None

    model_config = {"extra": "ignore"}


class Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ChoiceMessage(BaseModel):
    role: Literal["assistant"] = "assistant"
    content: str = ""
    tool_calls: list[dict[str, Any]] | None = None


class Choice(BaseModel):
    index: int = 0
    message: ChoiceMessage
    finish_reason: Literal["stop", "length", "error", "tool_calls"] = "stop"


class ChatCompletionResponse(BaseModel):
    id: str = Field(default_factory=lambda: "chatcmpl-" + uuid.uuid4().hex)
    object: Literal["chat.completion"] = "chat.completion"
    created: int = Field(default_factory=lambda: int(time.time()))
    model: str
    choices: list[Choice]
    usage: Usage = Field(default_factory=Usage)
    # 调试用
    proxy_session: str | None = None
    proxy_turn: int | None = None
    proxy_cid: str | None = Field(default=None, exclude=True)


class ChunkDelta(BaseModel):
    role: Literal["assistant"] | None = None
    content: str | None = None
    tool_calls: list[dict[str, Any]] | None = None


class ChunkChoice(BaseModel):
    index: int = 0
    delta: ChunkDelta
    finish_reason: Literal["stop", "length", "error", "tool_calls"] | None = None


class ChatCompletionChunk(BaseModel):
    id: str
    object: Literal["chat.completion.chunk"] = "chat.completion.chunk"
    created: int = Field(default_factory=lambda: int(time.time()))
    model: str
    choices: list[ChunkChoice]
    usage: Usage | None = None


class ModelItem(BaseModel):
    id: str
    object: Literal["model"] = "model"
    owned_by: str = "gemini-web-proxy"


class ModelList(BaseModel):
    object: Literal["list"] = "list"
    data: list[ModelItem]
