"""容错 XML 工具标签解析与清洗。

支持换行、偶发未闭合（文末截断）、大小写、多余空白。
标签：<save_memory> <delete_memory> <draw>
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_TAGS = ("save_memory", "delete_memory", "draw")
_WELL_FORMED = re.compile(
    r"<(" + "|".join(_TAGS) + r")\s*>(.*?)</\1\s*>",
    re.DOTALL | re.IGNORECASE,
)
_UNCLOSED = re.compile(
    r"<(" + "|".join(_TAGS) + r")\s*>(.*?)$",
    re.DOTALL | re.IGNORECASE,
)
_BLANK_LINES = re.compile(r"\n{3,}")


@dataclass
class XmlHit:
    tag: str
    content: str


@dataclass
class XmlResult:
    text: str = ""
    hits: list[XmlHit] = field(default_factory=list)

    def by_tag(self, tag: str) -> list[XmlHit]:
        tag = tag.lower()
        return [h for h in self.hits if h.tag == tag]


def parse_xml_tools(raw: str) -> XmlResult:
    """提取所有已启用的工具标签，返回剥离后的正文。容错未闭合标签。"""
    text = raw or ""
    hits: list[XmlHit] = []

    def _well(m: re.Match) -> str:
        hits.append(XmlHit(tag=m.group(1).lower(), content=(m.group(2) or "").strip()))
        return ""

    text = _WELL_FORMED.sub(_well, text)

    # 未闭合：文末剩下的最后一个开标签，后面没有同名闭标签
    m = _UNCLOSED.search(text)
    if m:
        tag = m.group(1).lower()
        tail = m.group(2) or ""
        if f"</{tag}" not in tail.lower():
            hits.append(XmlHit(tag=tag, content=tail.strip()))
            text = text[: m.start()]

    # 清理多余空行 / 孤立空白
    text = _BLANK_LINES.sub("\n\n", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = text.strip()
    return XmlResult(text=text, hits=hits)


def clean_output(raw: str) -> str:
    """只清洗不提取（兜底用）。"""
    return parse_xml_tools(raw).text
