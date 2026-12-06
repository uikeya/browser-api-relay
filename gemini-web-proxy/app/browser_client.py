"""BrowserGeminiManager：通过 CDP 接管本机真实 Chrome 驱动 Gemini 网页版与 Gem。

优势：
- 走本机真实 Chrome 登录态与 TLS/HTTP2 指纹，不受非浏览器 Cookie 风控（UNAUTHENTICATED）限制；
- 支持直接使用 Pro 订阅模型、思考模式与网页端 Gem；
- 对外保持与 GeminiClientManager 完全一致的接口。
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from collections.abc import Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import logging
import inspect
import json
import os
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

from gemini_webapi.exceptions import AuthError
from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError

from .config import GeminiConfig, ModelRouteConfig
from .session_store import normalize_browser_conversation_url
from .windows_browser import restore_window_behind as _restore_window_behind

logger = logging.getLogger("gemini_web_proxy.browser")

_active_page: ContextVar[Any] = ContextVar("gemini_browser_active_page", default=None)
_log_salt = secrets.token_bytes(16)


def _log_key(value: str) -> str:
    return hashlib.blake2s(value.encode(), key=_log_salt, digest_size=8).hexdigest()


_active_stage: ContextVar[str] = ContextVar("gemini_browser_active_stage", default="start")


def _is_page_failure(error: BaseException) -> bool:
    seen: set[int] = set()
    pending = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if type(current).__name__ == "TargetClosedError":
            return True
        if isinstance(current, PlaywrightError) and not isinstance(current, PlaywrightTimeoutError):
            if re.search(r"\bpage (?:has )?crashed\b", str(current), re.IGNORECASE):
                return True
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if current.__context__ is not None:
            pending.append(current.__context__)
    return False

_INPUT_SELECTORS = [
    'rich-textarea div.ql-editor[contenteditable="true"]',
    'div.ql-editor[contenteditable="true"]',
    'rich-textarea [contenteditable="true"]',
    '[role="textbox"][contenteditable="true"]',
]

_BOUND_LOAD_WAIT = 12.0
_BOUND_LOAD_STATE_JS = r"""({input, stop, upload, preview, prompt}) => {
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
    const normalize = text => text.replace(/[\ufeff\u200b]/g, '').replace(/\s+/g, ' ').trim();
    const boxes = [...document.querySelectorAll(input)].filter(visible);
    const drafts = boxes.map(el => normalize(el.innerText || el.textContent || '')).filter(Boolean);
    const toast = [...document.querySelectorAll('[role="alert"], [role="status"], [aria-live], snack-bar-container, mat-snack-bar-container')]
        .some(el => visible(el) && !el.closest('user-query, model-response, message-content, [contenteditable]') &&
            normalize(el.innerText || '') === '无法加载完整对话。请尝试重新加载此页面。');
    const history = !!document.querySelector('user-query, user-query-content, model-response');
    const idle = ![...document.querySelectorAll(stop + ', ' + upload + ', ' + preview)].some(visible);
    return {url: location.href, history, toast, empty: !history && (boxes.length > 0 || toast),
            safe: idle && drafts.length <= 1 && drafts.every(draft => draft === normalize(prompt))};
}"""

_SEND_ANY_SELECTORS = [
    'gem-icon-button.send-button.submit > button',
    'gem-icon-button.send-button > button',
    'button.send-button',
    'button[aria-label*="Send"]',
    'button[aria-label*="发送"]',
    'button[mattooltip*="Send"]',
    'button[mattooltip*="发送"]',
]

_SEND_SELECTORS = [
    'gem-icon-button.send-button.submit > button:not([disabled])',
    'button.send-button:not([disabled])',
    'button[aria-label*="Send"]:not([disabled])',
    'button[aria-label*="发送"]:not([disabled])',
    'button[mattooltip*="Send"]:not([disabled])',
    'button[mattooltip*="发送"]:not([disabled])',
]

_STOP_SELECTORS = [
    'gem-icon-button.send-button.stop > button',
    'button[aria-label*="Stop"]',
    'button[aria-label*="停止"]',
    'button.stop-button',
]

_UPLOAD_TRIGGER_SELECTORS = [
    'button[aria-label="上传和工具"]',
    'button[aria-label*="上传"]',
    'button[aria-label*="Upload"]',
    '[data-test-id="uploader-images-files-button-advanced"] button',
]

_COMPOSER_DOM = {
    "previews": "uploader-file-preview, "
                ".file-preview-container > gem-media-attachment.gem-attachment-tile:not(uploader-file-preview *)",
    "remove": "gem-icon-button.gem-attachment-close-button > button, "
              'button[aria-label*="remove" i], button[aria-label*="移除"], '
              'button[aria-label*="删除"], button[aria-label*="刪除"]',
    "progress": 'mat-spinner, mat-progress-spinner, [role="progressbar"]',
    "stop": ', '.join(_STOP_SELECTORS + ['model-response .markdown[aria-busy="true"]']),
}

_COMPOSER_STATE_JS = r"""(box, selectors) => {
    const root = box.closest('input-area-v2, input-area');
    const previews = root ? [...root.querySelectorAll(selectors.previews)] : [];
    const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible';
    const generating = [...document.querySelectorAll(selectors.stop)].some(visible);
    const uploading = !!root && [...root.querySelectorAll(selectors.progress)].some(visible);
    if (selectors.clear && !generating) {
        for (const preview of previews) {
            const button = [...preview.querySelectorAll(selectors.remove)].find(button =>
                visible(button) && !button.disabled && button.getAttribute('aria-disabled') !== 'true');
            if (button) button.click();
        }
    }
    return {previews: previews.length, generating, uploading};
}"""

_NATIVE_IMAGE_STATE_JS = r"""response => {
    const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible';
    const signal = [...response.querySelectorAll('thinking-overlay .thinking-container .animated-thinking-content')]
        .some(el => visible(el) && /^(正在创建您的图片|Creating your image)[。.…]*$/i
            .test((el.innerText || el.textContent || '').trim()));
    const landed = [...response.querySelectorAll('generated-image img, .generated-image img')]
        .some(el => visible(el) && Boolean(el.getAttribute('src')));
    return {signal, landed};
}"""

_CLICK_SEND_JS = r"""(el, data) => {
    const valid = () => {
    if (!el.isConnected || el.disabled || el.getAttribute('aria-disabled') === 'true' || !el.getClientRects().length ||
        !data.box?.isConnected ||
        location.href.split(/[?#]/)[0].replace(/\/$/, '') !== data.expected) return false;
    if (data.isNew && document.querySelector('user-query, user-query-content, model-response')) return false;
    if (data.previousDrawRequest) {
        const prior = window.__relayPriorDraw;
        if (prior?.request !== data.previousDrawRequest ||
            [...document.querySelectorAll('user-query')].pop() !== prior.user ||
            [...document.querySelectorAll('model-response')].pop() !== prior.response) return false;
        const image = (NATIVE_IMAGE_STATE)(prior.response);
        if (image.signal || image.landed) return false;
    }
    const state = (COMPOSER_STATE)(data.box, data.selectors);
    if (state.generating || state.uploading || state.previews !== data.files) return false;
    return true;
    };
    if (!valid()) return false;
    el.__geminiProxySendBlocked = false;
    el.__geminiProxySendGuard = event => {
        if (!el.contains(event.target)) return;
        window.removeEventListener('click', el.__geminiProxySendGuard, true);
        if (!valid()) {
            el.__geminiProxySendBlocked = true;
            event.preventDefault();
            event.stopImmediatePropagation();
        }
    };
    window.addEventListener('click', el.__geminiProxySendGuard, true);
    return true;
}""".replace("COMPOSER_STATE", _COMPOSER_STATE_JS).replace("NATIVE_IMAGE_STATE", _NATIVE_IMAGE_STATE_JS)

_PASTE_TEXT_JS = r"""(el, text) => {
    try {
        el.focus();
        const sel = window.getSelection();
        if (sel && (sel.rangeCount === 0 || !el.contains(sel.anchorNode))) {
            const range = document.createRange();
            range.selectNodeContents(el);
            range.collapse(false);
            sel.removeAllRanges();
            sel.addRange(range);
        }
        const dt = new DataTransfer();
        dt.setData('text/plain', text);
        const evt = new ClipboardEvent('paste', {
            clipboardData: dt,
            bubbles: true,
            cancelable: true,
        });
        if (!evt.clipboardData || evt.clipboardData.getData('text/plain') !== text) {
            return { dispatched: false, defaultPrevented: false, error: 'clipboardData_unavailable' };
        }
        el.dispatchEvent(evt);
        return { dispatched: true, defaultPrevented: Boolean(evt.defaultPrevented) };
    } catch (err) {
        return { dispatched: false, defaultPrevented: false, error: String(err) };
    }
}"""

_TURN_STATE_JS = r"""arg => {
    const users = [...document.querySelectorAll('user-query')];
    const normalize = text => (text || '').replace(/[\ufeff\u200b]/g, '').replace(/\s+/g, ' ').trim();
    const textOf = el => {
        const text = el.querySelector('.query-text') || el.querySelector('user-query-content') || el;
        const clone = text.cloneNode(true);
        clone.querySelectorAll('[data-at-mention-chip], [data-doc-chip-title], button').forEach(node => node.remove());
        const lines = [...clone.querySelectorAll('.query-text-line')];
        return normalize(lines.length ? lines.map(line => line.textContent).join(' ') : clone.textContent);
    };
    const prefix = users.slice(0, arg.count ?? users.length);
    // Keep an opaque fingerprint of the ordered history prefix across reloads.
    let hash = 2166136261;
    for (const unit of JSON.stringify(prefix.map(textOf))) {
        hash = Math.imul(hash ^ unit.codePointAt(0), 16777619) >>> 0;
    }
    if (arg.count === undefined) return {count: users.length, hash};
    if (prefix.length !== arg.count || hash !== arg.hash) return {};
    const user = users[arg.count];
    const turn = user?.closest('.conversation-container');
    if (!user || !arg.prompt || textOf(user) !== normalize(arg.prompt) ||
        (turn && turn.querySelectorAll('user-query').length !== 1)) return {};
    const images = user.querySelectorAll('.preview-image-button img, img.preview-image');
    if (images.length !== arg.files) return {};
    const models = [...document.querySelectorAll('model-response')];
    const owned = turn ? [...turn.querySelectorAll('model-response')] : [];
    if (arg.turnId && turn?.id !== arg.turnId) return {};
    return {matched: true, turnId: turn?.id || "", response: owned.length === 1 ? models.indexOf(owned[0]) : -1,
            latest: user === users.at(-1)};
}"""

_COLLECT_SEND_DIAGNOSTICS_JS = r"""arg => {
    const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible';
    const boxes = [...document.querySelectorAll(arg.inputSelector)];
    const box = boxes.find(visible) || boxes[0] || document.querySelector('[contenteditable="true"]');
    const boxText = box ? (box.innerText || box.textContent || '').replace(/[\ufeff\u200b]/g, '').trim() : '';
    const sendCandidates = [...document.querySelectorAll(arg.sendAnySelector)];
    const sendBtn = sendCandidates.find(visible) || sendCandidates[0] || null;
    const sendDisabled = sendBtn
        ? Boolean(sendBtn.disabled || sendBtn.getAttribute('aria-disabled') === 'true')
        : null;
    const generating = [...document.querySelectorAll(arg.stopSelector)].some(visible);
    return {
        box_text_len: box ? boxText.length : -1,
        send_btn_exists: Boolean(sendBtn),
        send_btn_disabled: sendDisabled,
        send_btn_visible: sendBtn ? visible(sendBtn) : false,
        user_query_count: document.querySelectorAll('user-query, user-query-content').length,
        model_response_count: document.querySelectorAll('model-response').length,
        generating,
    };
}"""


def _standalone_draw_block(raw: str) -> str | None:
    if "```" in raw or "|||" in raw:
        return None
    tags = re.findall(r"\[\[\s*/?\s*draw\b[^\n]*?\]\]|<\s*/?\s*draw\b[^>]*>", raw, re.I)
    if [tag.lower() for tag in tags] != ["[[draw]]", "[[/draw]]"]:
        return None
    match = re.search(r"(?im)^[ \t]*(\[\[draw\]\][^\r\n]*?\[\[/draw\]\])[ \t]*$", raw)
    if not match:
        return None
    block = match[1]
    inner = block[len("[[draw]]") : -len("[[/draw]]")].strip()
    if not inner or len(inner) > 2000 or any(tok in inner for tok in ("<", ">", "[[", "]]")) or re.fullmatch(r"K2:\s*", inner, re.I):
        return None
    return block


def _normalize_input_text(text: str) -> str:
    cleaned = (
        (text or "")
        .replace("\ufeff", "")
        .replace("\u200b", "")
        .replace("\u00a0", " ")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )
    return " ".join(cleaned.split())


def _verify_inserted_text(entered: str, prompt: str, *, suffix_only: bool = False) -> bool:
    expected_norm = _normalize_input_text(prompt)
    actual_norm = _normalize_input_text(entered)
    if not expected_norm:
        return True if not prompt else bool(entered)
    if not actual_norm:
        return False
    if suffix_only:
        return actual_norm.endswith(expected_norm)
    return actual_norm == expected_norm

_SIDEBAR_TOGGLE_SELECTORS = [
    'button[data-test-id="side-nav-menu-button"]',
    'button[aria-label*="主菜单"]',
    'button[aria-label*="Main menu"]',
]

_RESPONSE_JS = r"""
(index) => {
  const BLOCK_TAGS = new Set([
    'ADDRESS', 'ARTICLE', 'ASIDE', 'BLOCKQUOTE', 'CAPTION', 'DD', 'DETAILS',
    'DIALOG', 'DIV', 'DL', 'DT', 'FIELDSET', 'FIGCAPTION', 'FIGURE', 'FOOTER',
    'FORM', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'HEADER', 'HGROUP', 'HR',
    'LI', 'MAIN', 'NAV', 'OL', 'P', 'PRE', 'SECTION', 'SUMMARY', 'TABLE',
    'TBODY', 'TFOOT', 'THEAD', 'TR', 'UL'
  ]);
  const CELL_TAGS = new Set(['TD', 'TH']);

  const extractText = (root) => {
    const parts = [];
    let pendingBreak = false;
    let pendingTab = false;
    let inPre = false;

    const trimInlineTrailingSpaces = () => {
      while (parts.length > 0) {
        const last = parts[parts.length - 1];
        const trimmed = last.replace(/[ \t]+$/, '');
        if (trimmed !== last) {
          if (trimmed) {
            parts[parts.length - 1] = trimmed;
            break;
          }
          parts.pop();
        } else {
          break;
        }
      }
    };

    const flushSeparator = () => {
      if (pendingBreak) {
        if (parts.length > 0) {
          trimInlineTrailingSpaces();
          if (parts.length > 0 && !parts[parts.length - 1].endsWith('\n')) {
            parts.push('\n');
          }
        }
        pendingBreak = false;
        pendingTab = false;
      } else if (pendingTab) {
        if (parts.length > 0) {
          trimInlineTrailingSpaces();
          if (parts.length > 0 && !parts[parts.length - 1].endsWith('\n') && !parts[parts.length - 1].endsWith('\t')) {
            parts.push('\t');
          }
        }
        pendingTab = false;
      }
    };

    const visit = (node) => {
      if (node.nodeType === 3) {
        const raw = (node.nodeValue || '').replace(/\r\n?/g, '\n');
        if (!raw) return;
        if (inPre) {
          flushSeparator();
          parts.push(raw);
          return;
        }
        if (/^[ \t\n\f\v]+$/.test(raw)) {
          if (!pendingBreak && !pendingTab && parts.length > 0) {
            const last = parts[parts.length - 1];
            if (!/[ \t\n]$/.test(last)) {
              parts.push(' ');
            }
          }
          return;
        }
        const lines = raw.split('\n');
        let wroteLine = false;
        for (let i = 0; i < lines.length; i++) {
          const collapsed = lines[i].replace(/[ \t\f\v]+/g, ' ');
          const stripLeading = i > 0 || pendingBreak || pendingTab || parts.length === 0 || /[ \t\n]$/.test(parts[parts.length - 1]);
          const line = stripLeading ? collapsed.replace(/^ +/, '') : collapsed;
          const cleaned = i < lines.length - 1 ? line.replace(/ +$/, '') : line;
          if (cleaned) {
            if (wroteLine) {
              pendingBreak = true;
            }
            flushSeparator();
            parts.push(cleaned);
            wroteLine = true;
          } else if (i < lines.length - 1 && (wroteLine || parts.length > 0)) {
            pendingBreak = true;
          }
        }
        return;
      }
      if (node.nodeType !== 1) return;
      if (node.hidden || (node.style && node.style.display === 'none')) return;
      const tag = node.tagName;
      if (tag === 'BR') {
        if (inPre) {
          flushSeparator();
          parts.push('\n');
        } else if (parts.length > 0) {
          pendingBreak = true;
        }
        return;
      }
      const isBlock = BLOCK_TAGS.has(tag);
      const isCell = CELL_TAGS.has(tag);
      const prevInPre = inPre;
      if (isBlock && parts.length > 0) {
        pendingBreak = true;
      } else if (isCell && parts.length > 0 && !pendingBreak) {
        pendingTab = true;
      }
      if (tag === 'PRE') {
        inPre = true;
      }
      for (const child of node.childNodes) {
        visit(child);
      }
      inPre = prevInPre;
      if (isBlock && parts.length > 0) {
        pendingBreak = true;
      }
    };

    visit(root);
    return parts.join('').trim();
  };

  const nodes = Array.from(document.querySelectorAll('model-response, message-content'));
  // 过滤嵌套：优先取最外层 model-response
  const top = document.querySelectorAll('model-response').length > 0
    ? Array.from(document.querySelectorAll('model-response'))
    : nodes;
  const selected = Number.isInteger(index) ? top.slice(index, index + 1) : top;
  return selected.map((el) => {
    // 先克隆最外层节点并剔除思考过程折叠块与按钮，再从中找正文容器，
    // 避免 querySelector('.markdown, ...') 优先命中 <model-thoughts> 内部的 .markdown。
    const rootClone = el.cloneNode(true);
    rootClone.querySelectorAll('model-thoughts, .thoughts-container, thinking-overlay, button, mat-icon, generated-image, .generated-image, elicitations, .elicitations-container, script, style, noscript, template').forEach(n => n.remove());
    const md = rootClone.querySelector('.markdown, .model-response-text, message-content');
    const clone = md || rootClone;
    clone.querySelectorAll('code-block').forEach(block => {
      const code = Array.from(block.querySelectorAll('pre, code'))
        .filter(node => !node.parentElement.closest('pre, code'));
      if (code.length) {
        const pre = document.createElement('pre');
        pre.textContent = code.map(node => node.textContent || '').join('\n');
        block.replaceWith(pre);
      }
    });
    return {text: extractText(clone), generatedImage: Boolean(el.querySelector('generated-image, .generated-image'))};
  });
}
"""


_OWNED_RESPONSE_JS = f"""anchor => {{
    const state = ({_TURN_STATE_JS})(anchor);
    const reply = state.response >= 0 ? ({_RESPONSE_JS})(state.response)[0] : null;
    return {{...state, reply}};
}}"""


_NATIVE_DRAW_DOM_JS = r"""
({action, url, request, prompt, suffix, stopSelector}) => {
    const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible';
    const enabled = el => visible(el) && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
    const norm = text => (text || '').replace(/[\u200b\ufeff]/g, '').replace(/\s+/g, ' ').trim();
    const textOf = el => norm(el?.innerText || el?.textContent);
    const users = [...document.querySelectorAll('user-query')].filter(visible);
    const responses = [...document.querySelectorAll('model-response')].filter(visible);
    const user = users.at(-1);
    const response = responses.at(-1);
    const turnOf = el => el?.closest('.conversation-container');
    const turn = turnOf(user);
    const unique = (list, predicate) => {
        const items = [...(list || [])].filter(predicate);
        return items.length === 1 ? items[0] : null;
    };
    if (url !== location.href.split(/[?#]/)[0].replace(/\/$/, '')) return {};
    if (action === 'arm') {
        window.__relayDrawTurn = {request, users: users.length, responses: responses.length,
            priorUsers: new Set(users), priorResponses: new Set(responses), prompt: norm(prompt)};
        return {armed: true};
    }
    const watch = window.__relayDrawTurn;
    if (!watch || watch.request !== request || !turn || !user) return {};
    if (action === 'click-result') {
        const click = watch.click;
        if (!click) return {};
        window.removeEventListener('click', click.listener, true);
        click.button.removeAttribute('data-relay-native-button');
        delete watch.click;
        return {clicked: click.accepted};
    }
    const attachments = el => [...el.querySelectorAll('.preview-image-button img, img.preview-image')]
        .map(img => img.getAttribute('src'));
    const chips = el => [...el.querySelectorAll('[data-at-mention-chip="true"], [data-doc-chip-title]')]
        .map(chip => chip.getAttribute('data-doc-chip-title') || textOf(chip));
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
    const editor = unique(user.querySelectorAll('rich-textarea .ql-editor[contenteditable="true"]'), visible);
    if (action === 'edited') {
        const edit = watch.edit;
        if (!edit || editor || edit.user.isConnected || edit.response.isConnected ||
            users.length !== watch.users + 1 || !textOf(user).includes(edit.expected) ||
            !same(attachments(user), edit.attachments)) return {};
        watch.user = user;
        watch.response = null;
        watch.prompt = edit.expected;
        delete watch.edit;
        return {confirmed: true};
    }
    if (users.length !== watch.users + 1 ||
        (watch.user ? watch.user !== user : watch.priorUsers.has(user)) ||
        !textOf(user).includes(watch.prompt)) return {};
    if (!response || turnOf(response) !== turn || responses.length !== watch.responses + 1 ||
        watch.priorResponses.has(response) || (watch.response && watch.response !== response)) return {};
    watch.user = user;
    watch.response = response;

    const imageState = () => (NATIVE_IMAGE_STATE)(response);
    const {signal, landed} = imageState();

    const composer = unique(document.querySelectorAll('input-area-v2, input-area'), el =>
        visible(el) && [...el.querySelectorAll('rich-textarea [contenteditable="true"]')].some(visible));
    const stop = unique(composer?.querySelectorAll(stopSelector), enabled);
    const isIdle = () => !!composer && composer.isConnected &&
        ![...composer.querySelectorAll(stopSelector)].some(visible) &&
        ![...response.querySelectorAll('.markdown[aria-busy="true"]')].some(visible);
    const state = {owned: true, signal, landed, idle: isIdle()};
    const prepareClick = (button, verify) => {
        if (watch.click) {
            window.removeEventListener('click', watch.click.listener, true);
            watch.click.button.removeAttribute('data-relay-native-button');
        }
        const click = {button, accepted: false, listener: event => {
            if (!button.contains(event.target)) return;
            window.removeEventListener('click', click.listener, true);
            const queries = [...document.querySelectorAll('user-query')].filter(visible);
            const replies = [...document.querySelectorAll('model-response')].filter(visible);
            click.accepted = button.isConnected && enabled(button) && queries.at(-1) === user &&
                replies.at(-1) === response && window.__relayDrawTurn === watch &&
                url === location.href.split(/[?#]/)[0].replace(/\/$/, '') && verify();
            if (!click.accepted) {
                event.preventDefault();
                event.stopImmediatePropagation();
            }
        }};
        window.addEventListener('click', click.listener, true);
        watch.click = click;
        button.setAttribute('data-relay-native-button', '');
        state.button = true;
    };
    const hasImage = () => imageState().landed;
    if (action === 'stop' && signal && !landed && stop) {
        prepareClick(stop, () => composer.contains(stop) && !hasImage());
    }
    if (landed || !state.idle) return state;
    if (action === 'pin' && !signal && !editor) {
        window.__relayPriorDraw = {request, user, response};
        state.pinned = true;
    }

    const namedButton = (selector, pattern) => unique(user.querySelectorAll(selector), el =>
        enabled(el) && pattern.test(norm(el.getAttribute('aria-label') || el.innerText)));
    if (action === 'open' && !editor) {
        const edit = namedButton('button[aria-label]', /^修改$/);
        if (edit) {
            watch.edit = {user, response, attachments: attachments(user), chips: chips(user)};
            prepareClick(edit, () => user.contains(edit) && isIdle() && !hasImage());
        }
    }
    if (action === 'editor' && editor && watch.edit && textOf(editor).includes(watch.prompt) &&
        !textOf(editor).includes(norm(suffix)) && same(attachments(user), watch.edit.attachments) &&
        same(chips(editor), watch.edit.chips)) {
        watch.edit.expected = norm(textOf(editor) + ' ' + suffix);
        editor.setAttribute('data-relay-native-edit', '');
        const range = document.createRange();
        editor.focus();
        range.selectNodeContents(editor);
        range.collapse(false);
        window.getSelection().removeAllRanges();
        window.getSelection().addRange(range);
        state.editor = true;
    }
    const canSubmit = editor && watch.edit?.expected === textOf(editor) &&
        same(attachments(user), watch.edit.attachments) && same(chips(editor), watch.edit.chips);
    if (action === 'edit-ready') state.ready = !!canSubmit;
    if (action === 'submit' && canSubmit) {
        const submit = namedButton('button', /^更新$/);
        if (submit) {
            prepareClick(submit, () => isIdle() && !hasImage() && user.contains(editor) &&
                watch.edit.expected === textOf(editor) &&
                same(attachments(user), watch.edit.attachments) && same(chips(editor), watch.edit.chips));
        }
    }
    if (action === 'cancel') {
        if (editor) {
            const cancel = namedButton('button', /^取消$/);
            if (cancel) cancel.click();
        }
        state.clean = !unique(user.querySelectorAll('rich-textarea .ql-editor[contenteditable="true"]'), visible);
    }
    return state;
}
""".replace("NATIVE_IMAGE_STATE", _NATIVE_IMAGE_STATE_JS)

_HAS_CONVERSATION_MESSAGES_JS = r"""
() => Boolean(document.querySelector('user-query, user-query-content, model-response'))
"""


_FIND_GEMS_JS = r"""
() => {
  const out = [];
  const seen = new Set();
  for (const a of document.querySelectorAll('a[href*="/gem/"]')) {
    const href = a.getAttribute('href') || '';
    const m = href.match(/\/gem\/([^/?#]+)/);
    if (!m) continue;
    const id = m[1];
    if (seen.has(id)) continue;
    seen.add(id);
    const label = (a.innerText || a.getAttribute('aria-label') || a.textContent || '').trim().replace(/\s+/g, ' ');
    out.push({ id, name: label, href });
  }
  return out;
}
"""


class BrowserReplyMissingError(TimeoutError):
    """The submitted turn is still present but unanswered after one reload."""


class BrowserSendUncertainError(TimeoutError):
    """A click was attempted, but there is no evidence that it landed."""


class BrowserInputError(RuntimeError):
    """Composer failed before a send was claimed; one refresh is safe."""


class BrowserBusyError(RuntimeError):
    pass


@dataclass
class _BoundLoadRecovery:
    page: Any
    prompt: str
    reload_attempted: bool = False
    reload_failed: bool = False
    restart_attempted: bool = False


class BrowserConversationMissingError(RuntimeError):
    def __init__(self, session_key: str, url: str) -> None:
        self.session_key = session_key
        self.url = url
        super().__init__(f"网页对话不存在 session={session_key!r} expected_url={url!r}")


class BrowserConnectionError(RuntimeError):
    pass


class _DedicatedCdpRefused(BrowserConnectionError):
    pass


class BrowserLimitError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _skill_for_chat(route: ModelRouteConfig | None, cid: str) -> str:
    """返回本轮需要 @ 的技能名。

    first_turn 模式下只在「新对话起点」注入一次：
      ① 全新会话（cid 为空）；
      ② 双阈值归档重启后的首轮（session_store 已清空 cid）；
      ③ BrowserConversationMissingError 重建后的首轮（prepare_missing_browser_rebind 已清空 cid）。
    正常续聊 cid 非空，一律不再 @skill。
    """
    if route is None or not route.browser_skill.strip():
        return ""
    if route.skill_inject_mode == "every_turn":
        return route.browser_skill.strip()
    return route.browser_skill.strip() if not (cid or "").strip() else ""


class BrowserChatSession:
    """兼容 gemini_webapi.ChatSession 的最小会话对象。"""

    def __init__(
        self,
        manager: "BrowserGeminiManager",
        *,
        gem: str | None = None,
        model: str | None = None,
        cid: str = "",
        rid: str = "",
        rcid: str = "",
        browser_thinking: str = "",
        browser_model: str = "hydrogen",
        browser_skill: str = "",
        before_send: Any = None,
        on_conversation: Any = None,
        scope: str = "",
        queue_timeout: float | None = None,
        request_deadline: float | None = None,
        session_key: str = "",
        on_not_sent: Any = None,
        request_id: str = "",
        reference: tuple[str, str] | None = None,
        watch_native_draw: bool = False,
        edit_recovery: tuple[str, Callable, Callable] | None = None,
        previous_draw_request: str = "",
    ) -> None:
        self.manager = manager
        self.gem = gem
        self.model = model
        self.cid = cid  # 存完整会话 URL，方便下次直接续聊
        self.rid = rid
        self.rcid = rcid
        self.browser_model = browser_model
        self.browser_thinking = browser_thinking
        self.browser_skill = browser_skill
        self.before_send = before_send
        self.on_conversation = on_conversation
        self.scope = scope
        self.queue_timeout = queue_timeout
        self.request_deadline = request_deadline
        self.session_key = session_key
        self.on_not_sent = on_not_sent
        self.request_id = request_id
        self.reference = reference
        self.watch_native_draw = watch_native_draw
        self.edit_recovery = edit_recovery
        self.previous_draw_request = previous_draw_request

    async def send_message(
        self,
        prompt: str,
        files: list[str] | None = None,
        *,
        reply_ready: Callable[[str], bool] | None = None,
        **kwargs: Any,
    ):
        claimed = False

        async def before_send(target_id=""):
            nonlocal claimed
            if self.before_send is not None:
                if "target_id" in inspect.signature(self.before_send).parameters:
                    await self.before_send(target_id=target_id)
                else:
                    await self.before_send()
                claimed = True

        async def on_not_sent():
            nonlocal claimed
            if self.on_not_sent:
                await self.on_not_sent()
                claimed = False

        reply_meta: dict[str, Any] = {}
        supports_reply_meta = "reply_meta" in inspect.signature(self.manager._send_in_browser).parameters
        for attempt in range(2):
            reply_meta.clear()
            try:
                send_kwargs: dict[str, Any] = {
                    "prompt": prompt, "gem_id": self.gem, "chat_url": self.cid, "files": files,
                    "browser_thinking": self.browser_thinking, "browser_model": self.browser_model,
                    "browser_skill": self.browser_skill,
                    "before_send": before_send if self.before_send else None,
                    "on_conversation": self.on_conversation, "scope": self.scope,
                    "queue_timeout": self.queue_timeout, "session_key": self.session_key,
                    "on_not_sent": on_not_sent if self.on_not_sent else None, "request_id": self.request_id,
                }
                if self.request_deadline is not None:
                    send_kwargs["request_deadline"] = self.request_deadline
                if supports_reply_meta:
                    send_kwargs["reply_meta"] = reply_meta
                if self.reference:
                    send_kwargs["reference"] = self.reference
                if self.watch_native_draw:
                    send_kwargs["watch_native_draw"] = True
                if self.edit_recovery:
                    send_kwargs["edit_recovery"] = self.edit_recovery
                if self.previous_draw_request:
                    send_kwargs["previous_draw_request"] = self.previous_draw_request
                if reply_ready is not None:
                    send_kwargs["reply_ready"] = reply_ready
                text, new_url = await self.manager._send_in_browser(**send_kwargs)
                break
            except Exception as exc:
                retryable_input = isinstance(exc, BrowserInputError) or (
                    self.before_send is not None and isinstance(exc, (PlaywrightTimeoutError, TimeoutError)))
                if retryable_input and not claimed and not attempt:
                    logger.warning("网页输入尚未发送，刷新原对话后重试一次")
                    continue
                closed = _is_page_failure(exc)
                disconnected = self.manager._browser is not None and not self.manager._browser.is_connected()
                if not (closed or disconnected):
                    raise
                self.manager.client = None
                if claimed or attempt:
                    try:
                        await self.manager.start()
                    except BrowserConnectionError:
                        pass
                    raise BrowserConnectionError("Chrome CDP 连接已断开，发送状态需恢复") from exc
                logger.warning("发送前 CDP 连接失效，正在重连")
                await self.manager.start()
        if new_url:
            self.cid = new_url
            self.rid = new_url
            self.rcid = new_url
        return SimpleNamespace(
            text=text, images=[], generated_image=bool(reply_meta.get("generated_image")),
            native_draw=reply_meta.get("native_draw"), sent_prompt=reply_meta.get("sent_prompt", prompt),
        )


class BrowserGeminiManager:
    """通过 Playwright CDP 复用本机 Chrome 的 Gemini 页面。"""

    def __init__(self, cfg: GeminiConfig) -> None:
        self.cfg = cfg
        self._pw: Any = None
        self._browser: Any = None
        self._default_page: Any = None
        self._context: Any = None
        self._scope_pages: dict[str, Any] = {}
        self._pool_condition = asyncio.Condition()
        self._active_sessions: set[str] = set()
        self._page_used: dict[str, float] = {}
        self._page_targets: dict[str, str] = {}
        self._pending_sessions: dict[str, float] = {}
        self._reload_sessions: set[str] = set()
        self._quarantined_pages: set[Any] = set()
        self._maintenance = False
        self._last_refresh = self._last_restart = time.monotonic()
        self._pressure_samples = 0
        self._browser_metrics: dict[str, int] = {}
        self._stalled_turns: dict[str, tuple[str, dict[str, Any], float]] = {}
        self._recent_rebuilds: dict[str, float] = {}
        self._restart_requested = False
        self._selection_lock = asyncio.Lock()
        self._guarded_dialog_pages: set[Any] = set()
        self._verified_modes: dict[Any, tuple[str, Any, str, str]] = {}
        self._uncertain_urls: set[str] = set()
        self._uncertain_since: dict[str, float] = {}
        self._bound_load_recovery: dict[str, _BoundLoadRecovery] = {}
        self.client: Any = None  # 非 None 表示已连上 CDP 浏览器（供 /health 判断）
        self.gem: str | None = None
        self.route_gems: dict[str, str] = {}
        self.route_prompts: dict[str, str] = {}
        self.discovered_gems: list[dict[str, str]] = []
        self._init_lock = asyncio.Lock()
        self._page_lock = asyncio.Lock()
        self._unkeyed_page: Any = None
        self._closed = False
        self._last_browser_launch = float("-inf")
        self._load_route_prompts()

    @property
    def _page(self) -> Any:
        return _active_page.get() or self._default_page

    @_page.setter
    def _page(self, value: Any) -> None:
        self._default_page = value

    @property
    def gem_id(self) -> str:
        return (self.cfg.gem_id or "").strip()

    def _load_route_prompts(self) -> None:
        self.route_prompts = {}
        for name, route in self.cfg.model_routes.items():
            pf = (route.prompt_file or "").strip()
            if not pf:
                continue
            p = Path(pf)
            if p.exists():
                try:
                    self.route_prompts[name] = p.read_text(encoding="utf-8").strip()
                except Exception as e:
                    logger.warning("读取路由 %s 的人设文件 %s 失败：%s", name, p, e)

    async def start(self) -> Any:
        async with self._init_lock:
            if self._browser is not None and self._page is not None:
                try:
                    if self._browser.is_connected() and not self._page.is_closed():
                        self.client = self._browser
                        return self._browser
                except Exception:
                    pass
            error = None
            launch_attempted = False
            for attempt in range(3):
                try:
                    await self._connect_cdp()
                    break
                except Exception as exc:
                    error = exc
                    self._browser = self._context = self.client = None
                    if (isinstance(exc, _DedicatedCdpRefused) and not launch_attempted and
                            attempt < 2 and time.monotonic() - self._last_browser_launch >= 30):
                        launch_attempted = True
                        self._last_browser_launch = time.monotonic()
                        await self._launch_dedicated_browser()
                    if attempt < 2:
                        await asyncio.sleep(0.5 * (attempt + 1))
            else:
                logger.error("专用 Chrome CDP 连接失败，可运行 deploy/run-at-logon.ps1 -Component Browser 重新启动")
                raise BrowserConnectionError("Chrome 未启动或 CDP 断开，重连失败") from error
            await self._resolve_gems_from_browser()
            return self._browser

    def _uses_local_windows_chrome(self, cdp_url: str | None = None) -> bool:
        cdp_url = cdp_url or (self.cfg.cdp_url or "http://127.0.0.1:9222").strip()
        parts = urlsplit(cdp_url)
        return (os.name == "nt" and parts.scheme == "http" and
                parts.netloc.lower() in ("127.0.0.1:9222", "localhost:9222") and
                parts.path in ("", "/") and not parts.query and not parts.fragment)

    def _is_dedicated_cdp_refused(self, error: Exception, cdp_url: str) -> bool:
        return (isinstance(error, PlaywrightError) and self._uses_local_windows_chrome(cdp_url)
                and bool(re.search(r"\bECONNREFUSED\b|\bWinError\s+10061\b", str(error), re.IGNORECASE)))

    async def _launch_dedicated_browser(self) -> None:
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        powershell = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        runner = Path(__file__).resolve().parent.parent / "deploy" / "run-at-logon.ps1"
        logger.warning("专用 Chrome CDP 连接被拒绝，尝试重新启动浏览器")
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(runner), "-Component", "Browser", "-WaitForNetworkSec", "10",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=25)
            if process.returncode:
                detail = (stderr or stdout).decode(errors="replace").strip()
                logger.error("专用 Chrome 自动启动失败 (exit=%s): %s；可运行 deploy/run-at-logon.ps1 -Component Browser",
                             process.returncode, detail[:1000])
            else:
                logger.info("专用 Chrome 启动脚本已完成，准备重新连接 CDP")
        except (TimeoutError, asyncio.CancelledError) as error:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
            if isinstance(error, asyncio.CancelledError):
                raise
            logger.error("专用 Chrome 自动启动超时；可运行 deploy/run-at-logon.ps1 -Component Browser")
        except Exception:
            logger.exception("专用 Chrome 自动启动失败；可运行 deploy/run-at-logon.ps1 -Component Browser")

    async def _connect_cdp(self) -> None:
        from playwright.async_api import async_playwright

        cdp_url = (self.cfg.cdp_url or "http://127.0.0.1:9222").strip()
        if self._pw is None:
            self._pw = await async_playwright().start()
        try:
            self._browser = await self._pw.chromium.connect_over_cdp(cdp_url, timeout=15000)
        except Exception as exc:
            if self._is_dedicated_cdp_refused(exc, cdp_url):
                raise _DedicatedCdpRefused("专用 Chrome CDP 连接被拒绝") from exc
            raise
        contexts = self._browser.contexts
        ctx = contexts[0] if contexts else await self._browser.new_context()
        self._context = ctx
        previous_targets = dict(self._page_targets)
        self._scope_pages.clear()
        self._page_targets.clear()
        if previous_targets:
            for candidate in ctx.pages:
                try:
                    target_id = await self._target_id(candidate)
                except Exception:
                    continue
                for key, previous_id in previous_targets.items():
                    if target_id == previous_id:
                        self._scope_pages[key] = candidate
                        self._page_targets[key] = target_id
                        break
        # 优先复用已打开的 gemini.google.com 标签页
        page = None
        for p in ctx.pages:
            if "gemini.google.com" in (p.url or ""):
                page = p
                break
        if page is None:
            page, _ = await self._create_background_page()
            await self._restore_minimized_window(page)
            await self._navigate(page, "https://gemini.google.com/app", wait_until="domcontentloaded", timeout=30000)
        else:
            await self._set_unload_guard(page, True)
        self._page = page
        self.client = self._browser
        logger.info("已连接本机 Chrome CDP (%s)，当前页面：%s", cdp_url, page.url)

    async def _resolve_gems_from_browser(self) -> None:
        self.route_gems = {}
        if self.gem_id:
            self.gem = self.gem_id
        need_discover = bool((self.cfg.gem_name or "").strip())
        for mname, route in self.cfg.model_routes.items():
            if route.browser_skill.strip():
                continue
            rgid = (route.gem_id or "").strip()
            if rgid:
                self.route_gems[mname] = rgid
            elif (route.gem_name or "").strip():
                need_discover = True
        if not need_discover or self._page is None:
            return
        try:
            async with self._page_lock:
                await self._navigate(self._page,
                    "https://gemini.google.com/gems/view",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                await asyncio.sleep(2.5)
                if "accounts.google.com" in (self._page.url or ""):
                    logger.warning("专用 Chrome 尚未登录 Google，请先在浏览器窗口中登录 Gemini")
                    return
                gems = await self._page.evaluate(_FIND_GEMS_JS)
                self.discovered_gems = gems or []
                logger.info("从浏览器发现 %d 个 Gem：%s", len(self.discovered_gems), [(g["id"], g["name"]) for g in self.discovered_gems])
                self._match_gem_names()
        except Exception as e:
            logger.warning("从浏览器扫描 Gem 列表失败：%s", e)

    def _match_gem_names(self) -> None:
        def find_by_name(target: str) -> str | None:
            t = target.strip().lower()
            for g in self.discovered_gems:
                if g["name"].strip().lower() == t:
                    return g["id"]
            for g in self.discovered_gems:
                if t in g["name"].strip().lower():
                    return g["id"]
            return None

        if not self.gem and (self.cfg.gem_name or "").strip():
            gid = find_by_name(self.cfg.gem_name)
            if gid:
                self.gem = gid
        for mname, route in self.cfg.model_routes.items():
            if route.browser_skill.strip():
                continue
            if mname in self.route_gems:
                continue
            rname = (route.gem_name or "").strip()
            if not rname:
                continue
            gid = find_by_name(rname)
            if gid:
                self.route_gems[mname] = gid
                logger.info("浏览器路由 %s 匹配到 Gem：%s (%s)", mname, rname, gid)

    def resolve_route(self, model_name: str | None) -> tuple[str | None, str, str | None]:
        m = (model_name or "").strip()
        route = self.cfg.model_routes.get(m)
        if route is not None:
            if route.browser_skill.strip():
                return None, "", (route.model or "").strip() or None
            rgem = self.route_gems.get(m) or (route.gem_id or "").strip() or None
            upstream = (route.model or "").strip() or None
            if rgem is not None:
                return rgem, "", upstream
            return None, self.route_prompts.get(m, ""), upstream
        return self.gem, "", None

    def route_status(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for name, route in self.cfg.model_routes.items():
            rgem = None if route.browser_skill.strip() else (
                self.route_gems.get(name) or (route.gem_id or "").strip() or None
            )
            out[name] = {
                "gem_id": rgem or "",
                "gem_bound": rgem is not None,
                "prompt_file_loaded": bool(self.route_prompts.get(name)),
                "browser_model": route.browser_model,
                "browser_thinking": route.browser_thinking,
                "browser_skill": route.browser_skill.strip(),
                "skill_bound": bool(route.browser_skill.strip()),
                "skill_inject_mode": route.skill_inject_mode,
            }
        return out

    async def start_chat(self, model_name: str | None = None, **kwargs: Any) -> BrowserChatSession:
        if self._browser is None or not self._browser.is_connected() or self._page is None or self._page.is_closed():
            await self.start()
        rgem, _, upstream = self.resolve_route(model_name)
        route = self.cfg.model_routes.get(model_name)
        return BrowserChatSession(
            self,
            gem=kwargs.get("gem") or rgem,
            model=kwargs.get("model") or upstream,
            cid=str(kwargs.get("cid") or ""),
            rid=str(kwargs.get("rid") or ""),
            rcid=str(kwargs.get("rcid") or ""),
            browser_thinking=route.browser_thinking if route else "",
            browser_model=route.browser_model if route else "hydrogen",
            browser_skill=_skill_for_chat(route, str(kwargs.get("cid") or "")),
            before_send=kwargs.get("before_send"),
            on_conversation=kwargs.get("on_conversation"),
            scope=str(kwargs.get("scope") or ""),
            queue_timeout=kwargs.get("queue_timeout"),
            request_deadline=kwargs.get("request_deadline"),
            session_key=kwargs.get("session_key", ""),
            on_not_sent=kwargs.get("on_not_sent"),
            request_id=kwargs.get("request_id", ""),
            reference=kwargs.get("reference"),
            watch_native_draw=kwargs.get("watch_native_draw", False),
            edit_recovery=kwargs.get("edit_recovery"),
            previous_draw_request=kwargs.get("previous_draw_request", ""),
        )

    async def _find_first(self, selectors: list[str], timeout_ms: int = 8000):
        assert self._page is not None
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            for sel in selectors:
                loc = self._page.locator(sel).first
                try:
                    if await loc.count() > 0 and await loc.is_visible():
                        return loc
                except Exception as exc:
                    if _is_page_failure(exc) or (self._browser is not None and not self._browser.is_connected()):
                        raise
                    continue
            await asyncio.sleep(0.25)
        return None

    async def _read_box_text(self, box: Any, *, timeout_ms: int = 10000) -> str:
        raw = await box.inner_text(timeout=timeout_ms)
        return (raw or "").replace("\ufeff", "").replace("\u200b", "")

    async def _collect_send_diagnostics(self, *, prompt_len: int = -1, box: Any = None) -> dict[str, Any]:
        diag: dict[str, Any] = {
            "prompt_len": prompt_len,
            "box_text_len": -1,
            "send_btn_exists": None,
            "send_btn_disabled": None,
            "send_btn_visible": None,
            "user_query_count": -1,
            "model_response_count": -1,
            "generating": None,
        }
        page = self._page
        if page is not None and callable(getattr(page, "evaluate", None)):
            try:
                raw = await asyncio.wait_for(
                    page.evaluate(
                        _COLLECT_SEND_DIAGNOSTICS_JS,
                        {
                            "inputSelector": ", ".join(_INPUT_SELECTORS),
                            "sendAnySelector": ", ".join(_SEND_ANY_SELECTORS),
                            "stopSelector": _COMPOSER_DOM["stop"],
                        },
                    ),
                    2,
                )
                if isinstance(raw, dict) and "user_query_count" in raw:
                    diag.update(raw)
            except Exception:
                pass
        if diag["box_text_len"] == -1 and box is not None and callable(getattr(box, "inner_text", None)):
            try:
                text = await asyncio.wait_for(self._read_box_text(box, timeout_ms=2000), 2)
                diag["box_text_len"] = len(text.strip())
            except Exception:
                pass
        return diag

    async def _log_stage_diagnostics(
        self,
        stage: str,
        *,
        prompt_len: int = -1,
        box: Any = None,
        reason: str = "",
    ) -> str:
        diag = await self._collect_send_diagnostics(prompt_len=prompt_len, box=box)
        summary = (
            f"stage={stage} prompt_len={diag['prompt_len']} box_text_len={diag['box_text_len']} "
            f"send_btn_exists={diag['send_btn_exists']} send_btn_disabled={diag['send_btn_disabled']} "
            f"send_btn_visible={diag['send_btn_visible']} user_query_count={diag['user_query_count']} "
            f"model_response_count={diag['model_response_count']} generating={diag['generating']} "
        )
        if reason:
            logger.error("Gemini 发送阶段失败 %s reason=%s", summary, reason)
        else:
            logger.error("Gemini 发送阶段失败 %s", summary)
        return summary

    async def _input_prompt_text(
        self,
        box: Any,
        prompt: str,
        *,
        suffix_only: bool = False,
        stage: str = "plain-input",
    ) -> None:
        baseline_norm = ""
        if suffix_only and callable(getattr(box, "inner_text", None)):
            try:
                baseline_norm = _normalize_input_text(await self._read_box_text(box, timeout_ms=5000))
            except Exception:
                baseline_norm = ""

        pasted = False
        paste_eval = getattr(box, "evaluate", None)
        if callable(paste_eval):
            try:
                paste_res = await asyncio.wait_for(paste_eval(_PASTE_TEXT_JS, prompt), 5)
            except Exception as exc:
                if _is_page_failure(exc) or (self._browser is not None and not self._browser.is_connected()):
                    raise
                paste_res = {"dispatched": False, "defaultPrevented": False, "error": str(exc)}
            if isinstance(paste_res, dict) and paste_res.get("dispatched"):
                entered = await self._read_box_text(box)
                entered_norm = _normalize_input_text(entered)
                if entered_norm != baseline_norm:
                    pasted = True
                elif paste_res.get("defaultPrevented"):
                    # Quill / rich editors may apply pasted text asynchronously.
                    deadline = time.monotonic() + 1.5
                    while time.monotonic() < deadline:
                        await asyncio.sleep(0.05)
                        entered = await self._read_box_text(box)
                        entered_norm = _normalize_input_text(entered)
                        if entered_norm != baseline_norm:
                            pasted = True
                            if _verify_inserted_text(entered, prompt, suffix_only=suffix_only):
                                break
                            await asyncio.sleep(0.1)
                            entered = await self._read_box_text(box)
                            break

        # Gemini may turn pasted Markdown bullets into list nodes. Their
        # markers are absent from innerText. Re-enter plain text once and
        # keep the same full-text check, including after the native input.
        reenter_list = (
            pasted and not suffix_only and not _verify_inserted_text(entered, prompt)
            and await asyncio.wait_for(
                paste_eval("el => Boolean(el.querySelector('ul > li'))"), 2
            ) is True
        )
        if reenter_list:
            await box.fill("")
            await box.focus()
            logger.info("Gemini paste converted plain text to a list; re-entering text stage=%s prompt_len=%d",
                        stage, len(prompt))

        if not pasted or reenter_list:
            if not reenter_list and callable(paste_eval):
                logger.info("Gemini paste 未写入正文，降级使用 keyboard.insert_text stage=%s prompt_len=%d", stage, len(prompt))
            fallback_timeout = max(20.0, min(60.0, 20.0 + len(prompt) / 500.0))
            try:
                await asyncio.wait_for(self._page.keyboard.insert_text(prompt), fallback_timeout)
            except Exception as exc:
                await self._log_stage_diagnostics(stage, prompt_len=len(prompt), box=box, reason=f"insert_text_error:{type(exc).__name__}")
                raise
            entered = await self._read_box_text(box)

        if not _verify_inserted_text(entered, prompt, suffix_only=suffix_only):
            actual_norm = _normalize_input_text(entered)
            expected_norm = _normalize_input_text(prompt)
            reason = (
                f"text_mismatch pasted={pasted} actual_norm_len={len(actual_norm)} "
                f"expected_norm_len={len(expected_norm)} "
                "content_check=failed"
            )
            diag_str = await self._log_stage_diagnostics(stage, prompt_len=len(prompt), box=box, reason=reason)
            if suffix_only:
                raise RuntimeError(f"无法确认 Gemini 输入内容 ({diag_str})")
            raise BrowserInputError(f"无法确认 Gemini 输入内容完整 ({diag_str})")

    async def _insert_plain_prompt(self, box: Any, prompt: str) -> None:
        try:
            await box.focus()
            await self._input_prompt_text(box, prompt, suffix_only=False, stage="plain-input")
        except BrowserInputError:
            raise
        except Exception as exc:
            await self._log_stage_diagnostics("plain-input", prompt_len=len(prompt), box=box, reason=f"plain_input_error:{exc}")
            raise

    async def _wait_send_button(self, timeout_ms: int = 15000):
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            button = await asyncio.wait_for(self._find_first(
                _SEND_SELECTORS, timeout_ms=min(500, max(1, int((deadline - time.monotonic()) * 1000)))), 2)
            if button is not None and await button.is_enabled():
                get_attr = getattr(button, "get_attribute", None)
                aria_disabled = await get_attr("aria-disabled", timeout=1000) if callable(get_attr) else None
                if aria_disabled != "true":
                    return button
            await asyncio.sleep(0.25)
        return None

    async def _turn_state(self, anchor: dict[str, Any] | None = None, *, read_reply: bool = False) -> dict[str, Any]:
        script = _OWNED_RESPONSE_JS if read_reply else _TURN_STATE_JS
        state = await asyncio.wait_for(self._page.evaluate(script, anchor or {}), 3)
        return state if isinstance(state, dict) else {}

    async def _recover_submission(self, expected: str, anchor: dict[str, Any], is_new: bool) -> bool:
        current = self._conversation_url(self._page.url, None)
        if not current or (not is_new and current != self._conversation_url(expected, None)):
            return False
        if (await self._turn_state(anchor)).get("matched"):
            return True
        await self._check_limit_notice()
        if await self._is_generating():
            return False
        await self._navigate(self._page, current, wait_until="domcontentloaded", timeout=5000)
        until = time.monotonic() + 2
        while time.monotonic() < until and self._conversation_url(self._page.url, None) == current:
            if (await self._turn_state(anchor)).get("matched"):
                return True
            await asyncio.sleep(0.2)
        return False

    async def _is_generating(self) -> bool:
        for selector in (*_STOP_SELECTORS, 'model-response .markdown[aria-busy="true"]'):
            if await self._page.locator(selector).first.is_visible():
                return True
        return False

    async def _click_send_once(self, button: Any, data: dict[str, Any], *, confirm_timeout_ms: int = 10000) -> bool:
        prompt_len = int(data.get("promptLen", -1))
        box_handle = data.get("box")
        handle = await button.element_handle()
        if handle is None:
            await self._log_stage_diagnostics("send-click", prompt_len=prompt_len, box=box_handle, reason="send_button_handle_missing")
            return False
        scroll = getattr(handle, "scroll_into_view_if_needed", None)
        if callable(scroll):
            try:
                await scroll(timeout=5000)
            except Exception as exc:
                if _is_page_failure(exc) or (self._browser is not None and not self._browser.is_connected()):
                    raise
                await self._log_stage_diagnostics("send-click", prompt_len=prompt_len, box=box_handle, reason=f"scroll_into_view_failed:{type(exc).__name__}")
                return False
        if not await handle.evaluate(_CLICK_SEND_JS, data):
            await self._log_stage_diagnostics("send-click", prompt_len=prompt_len, box=box_handle, reason="pre_click_guard_rejected")
            return False
        before_state = await self._turn_state()
        if "count" not in before_state or "hash" not in before_state:
            return False
        anchor = {**before_state, "prompt": data["prompt"], "files": data["files"]}
        # A DOM el.click() can return normally while Gemini ignores the untrusted
        # event. Dispatch one native pointer event after checking the bound page.
        # Any failure here is uncertain: the caller must retain its send receipt.
        try:
            try:
                await handle.click(timeout=5000)
            except Exception as exc:
                await self._log_stage_diagnostics("send-click", prompt_len=prompt_len, box=box_handle, reason=f"click_error:{type(exc).__name__}")
                raise
            if not await handle.evaluate("el => !el.__geminiProxySendBlocked"):
                await self._log_stage_diagnostics("send-click", prompt_len=prompt_len, box=box_handle, reason="capture_guard_blocked")
                return False
            # Keep focus emulation alive until Gemini accepts the async submit.
            # Releasing it immediately after click can strand an enabled draft
            # in an inactive tab without ever creating a user query.
            _active_stage.set("send-confirm")
            deadline = time.monotonic() + confirm_timeout_ms / 1000
            while time.monotonic() < deadline:
                current = (self._page.url or "").split("?")[0].split("#")[0].rstrip("/")
                expected = data["expected"]
                valid = current == expected or (data["isNew"] and bool(self._conversation_url(current, None)))
                state = await self._turn_state(anchor) if valid else {}
                if state.get("matched"):
                    anchor["turnId"] = state.get("turnId", "")
                    break
                await asyncio.sleep(0.1)
            else:
                recovered = False
                if data.get("recover"):
                    try:
                        async with asyncio.timeout(9):
                            recovered = await self._recover_submission(expected, anchor, data["isNew"])
                    except (TimeoutError, PlaywrightTimeoutError):
                        pass
                if not recovered:
                    bound = normalize_browser_conversation_url(expected)
                    if data.get("bound") and bound and before_state["count"]:
                        self._bound_load_recovery[bound] = _BoundLoadRecovery(self._page, data["prompt"])
                    await self._log_stage_diagnostics(
                        "send-confirm", prompt_len=prompt_len, box=box_handle, reason="submission_unconfirmed",
                    )
                    raise BrowserSendUncertainError("Gemini 点击发送后未确认提交")
                anchor["turnId"] = (await self._turn_state(anchor)).get("turnId", "")
                data["submissionReloaded"] = True
            data["turn"] = anchor
            return True
        finally:
            try:
                await asyncio.wait_for(handle.evaluate("""el => {
                    window.removeEventListener('click', el.__geminiProxySendGuard, true);
                    delete el.__geminiProxySendGuard;
                    delete el.__geminiProxySendBlocked;
                }"""), 2)
            except Exception:
                logger.debug("发送保护清理未确认；保留发送回执")

    @staticmethod
    def _conversation_url(url: str, gem_id: str | None) -> str:
        canonical = normalize_browser_conversation_url(url)
        if not canonical:
            return ""
        path = urlsplit(canonical).path
        if path.startswith("/app/"):
            return canonical
        gem = re.fullmatch(r"/gem/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)", path)
        return canonical if gem and gem_id and gem.group(1) == gem_id else ""

    async def _dom_click(self, locator: Any) -> None:
        result = await locator.evaluate("""el => {
            const rect = el.getBoundingClientRect();
            const state = {connected: el.isConnected, rect: [rect.x, rect.y, rect.width, rect.height],
                disabled: !!el.disabled, aria_disabled: el.getAttribute('aria-disabled'),
                html: el.outerHTML.slice(0, 800)};
            state.clicked = state.connected && rect.width > 0 && rect.height > 0 &&
                !state.disabled && state.aria_disabled !== 'true';
            if (state.clicked) el.click();
            return state;
        }""", timeout=5000)
        if isinstance(result, dict) and not result["clicked"]:
            logger.warning("Gemini 控件不可点击 %s", result)
            raise RuntimeError(f"Gemini 控件不可见或不可用: {result}")
        if result is False:
            raise RuntimeError("Gemini 控件不可见或不可用")

    async def _mode_time_origin(self, page: Any) -> Any:
        if not callable(getattr(page, "evaluate", None)):
            return None
        try:
            return await page.evaluate("() => performance.timeOrigin")
        except Exception as exc:
            if _is_page_failure(exc) or (self._browser is not None and not self._browser.is_connected()):
                raise
            return None

    async def _promote_verified_mode(self, page: Any, url: str) -> None:
        verified = self._verified_modes.get(page)
        canonical = normalize_browser_conversation_url(url)
        if not verified or verified[0] or not canonical:
            return
        origin = await self._mode_time_origin(page)
        if (origin is not None and origin == verified[1] and
                normalize_browser_conversation_url(page.url or "") == canonical):
            self._verified_modes[page] = (canonical, origin, verified[2], verified[3])

    async def _select_model_and_thinking(self, thinking: str, browser_model: str = "hydrogen") -> None:
        assert self._page is not None
        if thinking not in ("low", "medium"):
            raise RuntimeError("无效的 Gemini 思考档位")
        if browser_model not in ("hydrogen", "neon"):
            raise RuntimeError("无效的 Gemini 模型")
        model_pattern = r"\bHydrogen\b|氢" if browser_model == "hydrogen" else r"\bNeon\b|氖"
        level_labels = {"medium", "中", "中等"} if thinking == "medium" else {"low", "低", "轻量"}
        picker = self._page.locator('[data-test-id="bard-mode-menu-button"]').filter(visible=True)
        root_options = self._page.locator(
            '[role="menuitemradio"][data-test-id^="bard-mode-option-"]'
        ).filter(visible=True)
        submenu = self._page.locator('[role="menuitem"][value="thinking_level"]').filter(visible=True)

        async def find_option(options: Any, predicate: Any, timeout_ms: int = 5000) -> Any:
            await options.first.wait_for(state="visible", timeout=timeout_ms)
            matches = []
            read_all = getattr(options, "all_inner_texts", None)
            if callable(read_all):
                labels = await read_all()
                for index, label in enumerate(labels):
                    if predicate(label.strip()):
                        matches.append(options.nth(index))
            else:
                for index in range(await options.count()):
                    option = options.nth(index)
                    if predicate((await option.inner_text(timeout=5000)).strip()):
                        matches.append(option)
            if len(matches) != 1:
                raise RuntimeError("无法唯一确认 Gemini 菜单选项")
            return matches[0]

        async def open_root() -> None:
            if not await root_options.count() and await picker.get_attribute("aria-expanded", timeout=5000) != "true":
                await self._dom_click(picker)

        async def find_model() -> Any:
            for attempt in range(3):
                try:
                    await open_root()
                    return await find_option(
                        root_options,
                        lambda text: bool(re.search(model_pattern, text, re.I)),
                        timeout_ms=1500,
                    )
                except PlaywrightTimeoutError:
                    if attempt == 2:
                        raise
                    if await picker.get_attribute("aria-expanded", timeout=5000) == "true":
                        await self._dom_click(picker)
                    await asyncio.sleep(0.3)
            raise RuntimeError("无法找到 Gemini 模型菜单")

        async def find_level_once() -> Any:
            await submenu.wait_for(state="visible", timeout=5000)
            if await submenu.get_attribute("aria-expanded", timeout=5000) != "true":
                await self._dom_click(submenu)
            menu_id = await submenu.get_attribute("aria-controls", timeout=5000)
            if menu_id and re.fullmatch(r"[\w-]+", menu_id):
                menu = self._page.locator(f'[id="{menu_id}"]').filter(visible=True)
                await menu.wait_for(state="visible", timeout=5000)
                options = menu.locator('[role="menuitemradio"]').filter(visible=True)
            elif not menu_id and await submenu.get_attribute("aria-expanded", timeout=5000) == "true":
                options = submenu.locator('[role="menuitemradio"]').filter(visible=True)
            else:
                raise RuntimeError("无法确认 Gemini 思考等级菜单")
            return await find_option(
                options,
                lambda text: bool(text.splitlines()) and text.splitlines()[0].strip().lower() in level_labels,
            )

        async def find_level() -> Any:
            for attempt in range(3):
                try:
                    return await find_level_once()
                except (BrowserLimitError, AuthError):
                    raise
                except Exception as exc:
                    if _is_page_failure(exc) or attempt == 2:
                        raise
                    await self._clear_overlays()
                    await find_model()
                    await asyncio.sleep(0.2)

        try:
            await self._clear_overlays()
            await picker.wait_for(state="visible", timeout=20000)
            canonical_url = normalize_browser_conversation_url(getattr(self._page, "url", "") or "")
            origin = await self._mode_time_origin(self._page)
            cache_key = (
                (canonical_url, origin, browser_model, thinking)
                if origin is not None
                else None
            )
            if canonical_url and cache_key is not None and self._verified_modes.get(self._page) == cache_key:
                mismatch_pattern = (
                    r"\b(?:Neon|Fast|Flash|Auto|Automatic)\b|氖|快速|自动"
                    if browser_model == "hydrogen"
                    else r"\b(?:Hydrogen|Fast|Flash|Auto|Automatic)\b|氢|快速|自动"
                )
                picker_parts: list[str] = []
                try:
                    text = await picker.inner_text(timeout=2000)
                    if text:
                        picker_parts.append(text.strip())
                except Exception:
                    pass
                try:
                    aria = await picker.get_attribute("aria-label", timeout=2000)
                    if aria:
                        picker_parts.append(aria.strip())
                except Exception:
                    pass
                level_pattern = (
                    rf"(?:{model_pattern})[\s·:：-]+"
                    r"(medium|low|high|中等|轻量|高等|中|低|高)(?!\w)"
                )

                def conflicts(part: str) -> bool:
                    if re.search(mismatch_pattern, part, re.I) and not re.search(model_pattern, part, re.I):
                        return True
                    match = re.search(level_pattern, part, re.I)
                    return bool(match and match.group(1).lower() not in level_labels)

                if not any(conflicts(part) for part in picker_parts):
                    return
                self._verified_modes.pop(self._page, None)
            model = await find_model()
            if await model.get_attribute("aria-checked", timeout=5000) != "true":
                await self._dom_click(model)
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.3)
                    model = await find_model()
                    if await model.get_attribute("aria-checked", timeout=5000) == "true":
                        break
            if await model.get_attribute("aria-checked", timeout=5000) != "true":
                raise RuntimeError(f"无法验证 {browser_model} 已选中")
            level = await find_level()
            if await level.get_attribute("aria-checked", timeout=5000) != "true":
                await self._dom_click(level)
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                model = await find_model()
                if await model.get_attribute("aria-checked", timeout=5000) == "true":
                    level = await find_level()
                    if await level.get_attribute("aria-checked", timeout=5000) == "true":
                        break
                await asyncio.sleep(0.3)
            else:
                raise RuntimeError("无法同时验证 Gemini 模型与思考档位")
            await self._clear_overlays()
            if cache_key is not None:
                self._verified_modes[self._page] = cache_key
            else:
                self._verified_modes.pop(self._page, None)
        except (BrowserLimitError, AuthError):
            self._verified_modes.pop(self._page, None)
            raise
        except Exception as exc:
            self._verified_modes.pop(self._page, None)
            raise RuntimeError(f"无法验证 {browser_model} 与思考档位：{exc}") from exc

    async def _insert_skill_prompt(self, box: Any, skill: str, prompt: str, thinking: str = "", browser_model: str = "hydrogen") -> None:
        assert self._page is not None
        try:
            await self._clear_overlays()
            candidates = []
            match_count = 0
            panel_exists = False
            selected = False
            for attempt in range(2):
                await self._page.keyboard.type("@")
                await self._page.keyboard.insert_text(skill)
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    result = await self._page.evaluate(r"""skill => {
                        const visible = el => !!el.getClientRects().length &&
                            getComputedStyle(el).visibility !== 'hidden';
                        const panels = [...document.querySelectorAll('.at-mentions-menu-redesign-panel')].filter(visible);
                        const items = panels.flatMap(panel => [...panel.querySelectorAll('[role="menuitem"]')]).filter(visible);
                        const candidates = items.map(el => {
                            const text = (el.innerText || el.textContent || '').trim();
                            const aria = (el.getAttribute('aria-label') || '').trim();
                            const titleNode = el.querySelector('[data-doc-chip-title], [data-test-id*="title"], .title');
                            const title = (titleNode && (titleNode.getAttribute('data-doc-chip-title') || titleNode.innerText) ||
                                el.getAttribute('data-doc-chip-title') || text.split('\n')[0] ||
                                aria.split(/[,，]/)[0] || '').trim();
                            return {el, text: text || aria, title};
                        });
                        const matches = candidates.filter(item => item.title === skill &&
                            item.el.getAttribute('aria-disabled') !== 'true' && !item.el.disabled);
                        if (matches.length === 1) matches[0].el.click();
                        return {panel: panels.length > 0, candidates: candidates.map(item => item.text),
                                matches: matches.length, selected: matches.length === 1};
                    }""", skill)
                    panel_exists = result["panel"]
                    candidates = result["candidates"]
                    match_count = result["matches"]
                    selected = result["selected"]
                    if selected or match_count > 1:
                        break
                    await asyncio.sleep(0.2)
                if selected or panel_exists or attempt:
                    break
                await box.fill("")
                await self._navigate(self._page, None, wait_until="domcontentloaded")
                if thinking:
                    await self._select_model_and_thinking(thinking, browser_model)
                box = await self._find_first(_INPUT_SELECTORS, timeout_ms=15000)
                if box is None:
                    raise RuntimeError("刷新后找不到 Gemini 输入框")
                await box.fill("")
                await box.focus()
            if not selected:
                diagnostic = (f"无法确认唯一的 Gemini 技能 skill={skill!r} panel_exists={panel_exists} "
                              f"match_count={match_count} candidates={candidates!r} url={self._page.url!r}")
                logger.error(diagnostic)
                raise RuntimeError(diagnostic)
            try:
                chips = box.locator('[data-at-mention-chip="true"]')
                if await chips.count() != 1 or await chips.first.get_attribute("data-doc-chip-title", timeout=5000) != skill:
                    raise RuntimeError("无法确认已选中的 Gemini 技能")
                await box.press("End")
                await self._input_prompt_text(box, prompt, suffix_only=True, stage="skill-input")
                if await chips.count() != 1 or await chips.first.get_attribute("data-doc-chip-title", timeout=5000) != skill:
                    raise RuntimeError("输入消息后 Gemini 技能标签丢失")
            except Exception as exc:
                diagnostic = (f"Gemini 技能验证失败 skill={skill!r} panel_exists={panel_exists} "
                              f"match_count={match_count} candidates={candidates!r} url={self._page.url!r}: {exc}")
                logger.error(diagnostic)
                raise RuntimeError(diagnostic) from exc

        except BaseException:
            try:
                if box is not None:
                    await box.fill("")
            except Exception:
                logger.warning("清理 Gemini 输入框失败", exc_info=True)
            raise

    @asynccontextmanager
    async def _focus_emulation(self, page: Any):
        session = await self._context.new_cdp_session(page)
        try:
            await session.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
            yield
        finally:
            await session.detach()

    async def _restore_minimized_window(self, page: Any) -> None:
        if not self._uses_local_windows_chrome():
            return
        session = await self._context.new_cdp_session(page)
        try:
            window = await session.send("Browser.getWindowForTarget")
            if window.get("bounds", {}).get("windowState") != "minimized" or self._browser is None:
                return
            browser_session = await self._browser.new_browser_cdp_session()
            try:
                processes = await browser_session.send("SystemInfo.getProcessInfo")
            finally:
                await browser_session.detach()
            pid = next((p["id"] for p in processes["processInfo"] if p["type"] == "browser"), None)
            if pid is None or not _restore_window_behind(pid):
                logger.debug("未找到可安全恢复的专用 Chrome 窗口，继续尝试后台操作")
                return
            for _ in range(10):
                await asyncio.sleep(0.1)
                window = await session.send("Browser.getWindowForTarget")
                if window.get("bounds", {}).get("windowState") != "minimized":
                    logger.info("已在后台恢复最小化的专用 Chrome 窗口")
                    return
        finally:
            await session.detach()

    async def _set_unload_guard(self, page: Any, enabled: bool) -> None:
        if urlsplit(page.url or "").hostname != "gemini.google.com":
            return
        if page not in self._guarded_dialog_pages and callable(getattr(page, "on", None)):
            def handle_dialog(dialog: Any) -> None:
                if dialog.type != "beforeunload":
                    asyncio.create_task(dialog.dismiss())

            page.on("dialog", handle_dialog)
            page.on("close", lambda _: (self._guarded_dialog_pages.discard(page), self._verified_modes.pop(page, None)))
            self._guarded_dialog_pages.add(page)
        await page.evaluate("""enabled => {
            if (location.hostname !== 'gemini.google.com') return;
            if (!window.__geminiProxyUnloadGuard) {
                window.__geminiProxyUnloadGuard = event => {
                    if (!window.__geminiProxyGuardEnabled) return;
                    event.preventDefault();
                    event.returnValue = '';
                };
                window.addEventListener('beforeunload', window.__geminiProxyUnloadGuard);
            }
            window.__geminiProxyGuardEnabled = enabled;
        }""", enabled)

    async def _navigate(self, page: Any, url: str | None, **kwargs: Any) -> Any:
        await self._set_unload_guard(page, False)
        try:
            if url is None:
                return await page.reload(**kwargs)
            return await page.goto(url, **kwargs)
        finally:
            await self._set_unload_guard(page, True)

    async def _target_id(self, page: Any) -> str:
        session = await self._context.new_cdp_session(page)
        try:
            result = await session.send("Target.getTargetInfo")
            return result["targetInfo"]["targetId"]
        finally:
            await session.detach()

    async def _create_background_page(self) -> tuple[Any, str]:
        session = await self._browser.new_browser_cdp_session()
        try:
            options = {"url": "about:blank", "background": True}
            if self._uses_local_windows_chrome() and not self._context.pages:
                options.update(newWindow=True, windowState="minimized", width=1280, height=900)
            result = await session.send("Target.createTarget", options)
            target = result["targetId"]
            for _ in range(100):
                for page in self._context.pages:
                    if await self._target_id(page) == target:
                        return page, target
                await asyncio.sleep(0.05)
            raise BrowserConnectionError("后台 Chrome 标签页未能绑定")
        finally:
            await session.detach()

    async def _clear_overlays(self) -> None:
        page = self._page
        if page is None or page.is_closed():
            return
        for _ in range(3):
            overlay = page.locator('.cdk-overlay-backdrop:visible, .at-mentions-menu-redesign-panel:visible, .cdk-overlay-pane [role="menu"]:visible')
            if not await overlay.count():
                return
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.15)
        if await overlay.count():
            backdrop = page.locator('.cdk-overlay-backdrop:visible').first
            if await backdrop.count():
                await backdrop.evaluate("(el) => el.click()")
                await asyncio.sleep(0.15)
        if await overlay.count():
            raise RuntimeError("Gemini 菜单遮罩无法关闭")

    async def _recover_page(self, page: Any) -> None:
        try:
            if not page.is_closed():
                await self._clear_overlays()
        except Exception:
            logger.warning("Gemini 页面菜单复位失败", exc_info=True)

    async def _deduplicate_conversation(self, canonical_chat: str, key: str, preferred: Any = None) -> Any:
        matches = [page for page in self._context.pages if page not in self._quarantined_pages and not page.is_closed() and
                   normalize_browser_conversation_url(page.url or "") == canonical_chat]
        if not matches:
            return None
        protected = {page for name, page in self._scope_pages.items()
                     if name != key and (name in self._active_sessions or name in self._pending_sessions)}
        if key and self._unkeyed_page is not None:
            protected.add(self._unkeyed_page)
        available = [page for page in matches if page not in protected]
        if not available:
            return None
        bound = self._scope_pages.get(key)
        selected = preferred if preferred in available else bound if bound in available else available[0]
        for name, candidate in list(self._scope_pages.items()):
            if name != key and candidate is selected:
                self._scope_pages.pop(name, None)
                self._page_targets.pop(name, None)
                self._page_used.pop(name, None)
        for page in available:
            if page is selected:
                continue
            for name, candidate in list(self._scope_pages.items()):
                if candidate is page:
                    self._scope_pages.pop(name, None)
                    self._page_targets.pop(name, None)
                    self._page_used.pop(name, None)
            if self._default_page is page:
                self._default_page = selected
            await page.close()
        return selected

    @asynccontextmanager
    async def _use_page(self, scope: str, queue_timeout: float | None, session_key: str = "", canonical_chat: str = ""):
        key = session_key or scope
        if not key:
            async with self._page_lock:
                deadline = time.monotonic() + (queue_timeout if queue_timeout is not None else 5)
                async with self._pool_condition:
                    while True:
                        matches = [candidate for candidate in self._context.pages
                                   if not candidate.is_closed() and
                                   normalize_browser_conversation_url(candidate.url or "") == canonical_chat] if canonical_chat else []
                        targets = matches or [self._default_page]
                        busy = any((name in self._active_sessions or name in self._pending_sessions) and
                                   candidate in targets for name, candidate in self._scope_pages.items())
                        if not busy:
                            break
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("browser_queue_timeout")
                        try:
                            await asyncio.wait_for(self._pool_condition.wait(), min(remaining, 1.0))
                        except asyncio.TimeoutError:
                            pass
                    page = await self._deduplicate_conversation(canonical_chat, "") if canonical_chat else None
                    self._unkeyed_page = page or self._default_page
                    for name, candidate in list(self._scope_pages.items()):
                        if candidate is self._unkeyed_page and name not in self._pending_sessions:
                            self._scope_pages.pop(name, None)
                            self._page_targets.pop(name, None)
                            self._page_used.pop(name, None)
                token = _active_page.set(self._unkeyed_page)
                try:
                    yield
                finally:
                    _active_page.reset(token)
                    async with self._pool_condition:
                        self._unkeyed_page = None
                        self._pool_condition.notify_all()
            return
        deadline = time.monotonic() + (queue_timeout if queue_timeout is not None else 5)
        page = None
        token = None
        async with self._pool_condition:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("browser_queue_timeout")
                if key not in self._active_sessions:
                    page = self._scope_pages.get(key)
                    if page is not None and page is self._unkeyed_page:
                        try:
                            await asyncio.wait_for(self._pool_condition.wait(), min(remaining, 1.0))
                        except asyncio.TimeoutError:
                            pass
                        continue
                    if canonical_chat:
                        busy = any(name != key and (name in self._active_sessions or name in self._pending_sessions) and
                                   not candidate.is_closed() and
                                   normalize_browser_conversation_url(candidate.url or "") == canonical_chat
                                   for name, candidate in self._scope_pages.items())
                        if (self._unkeyed_page is not None and not self._unkeyed_page.is_closed() and
                                normalize_browser_conversation_url(self._unkeyed_page.url or "") == canonical_chat):
                            busy = True
                        if busy:
                            try:
                                await asyncio.wait_for(self._pool_condition.wait(), min(remaining, 1.0))
                            except asyncio.TimeoutError:
                                pass
                            continue
                        existing = await self._deduplicate_conversation(canonical_chat, key)
                        if existing is not None:
                            page = existing
                    if page is not None and page.is_closed():
                        self._scope_pages.pop(key, None)
                        self._page_targets.pop(key, None)
                        page = None
                    occupied = set(self._scope_pages) | self._active_sessions
                    if key in self._scope_pages or len(occupied) < self.cfg.browser_tab_limit:
                        if page is not None and self._scope_pages.get(key) is not page:
                            target = await self._target_id(page)
                            self._scope_pages[key] = page
                            self._page_targets[key] = target
                        self._active_sessions.add(key)
                        break
                    idle = [name for name in self._scope_pages
                            if name not in self._active_sessions and self._scope_pages[name] is not self._unkeyed_page and
                            (name not in self._pending_sessions or time.monotonic() - self._pending_sessions[name] >= 120)]
                    if idle:
                        victim = min(idle, key=lambda name: self._page_used.get(name, 0))
                        old = self._scope_pages.pop(victim)
                        self._page_targets.pop(victim, None)
                        self._page_used.pop(victim, None)
                        self._pending_sessions.pop(victim, None)
                        if not old.is_closed():
                            await old.close()
                        if page is not None:
                            target = await self._target_id(page)
                            self._scope_pages[key] = page
                            self._page_targets[key] = target
                        self._active_sessions.add(key)
                        break
                try:
                    await asyncio.wait_for(self._pool_condition.wait(), min(remaining, 1.0))
                except asyncio.TimeoutError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("browser_queue_timeout") from exc
        try:
            if page is None:
                page, target = await self._create_background_page()
                self._scope_pages[key] = page
                self._page_targets[key] = target
            token = _active_page.set(page)
            yield
        except BaseException as exc:
            logger.warning("Gemini 页面操作失败 stage=%s error=%s", _active_stage.get(), type(exc).__name__)
            if page is not None:
                disconnected = self._browser is not None and not self._browser.is_connected()
                failed_page = page.is_closed() or _is_page_failure(exc)
                if isinstance(exc, (BrowserInputError, PlaywrightTimeoutError, TimeoutError, asyncio.CancelledError)) and not failed_page:
                    # A normal locator timeout is not a renderer crash. Probe the renderer
                    # independently, with a bound that cannot strand the request cleanup.
                    try:
                        await asyncio.shield(asyncio.wait_for(page.evaluate("() => 1"), 2))
                    except Exception:
                        failed_page = True
                    self._reload_sessions.add(key)
                if disconnected or failed_page:
                    self._quarantined_pages.add(page)
                    self._scope_pages.pop(key, None)
                    self._page_targets.pop(key, None)
                    if failed_page:
                        self._pending_sessions.pop(key, None)
                        try:
                            if not page.is_closed():
                                await asyncio.wait_for(page.close(), 2)
                        except Exception:
                            logger.warning("关闭失效 Gemini 标签失败", exc_info=True)
                    if disconnected:
                        self.client = None
                else:
                    try:
                        await asyncio.wait_for(self._recover_page(page), 2)
                    except TimeoutError:
                        logger.warning("Gemini 页面菜单复位超时")
            raise
        finally:
            if token is not None:
                _active_page.reset(token)
            async with self._pool_condition:
                self._active_sessions.discard(key)
                self._page_used[key] = time.monotonic()
                self._pool_condition.notify_all()

    async def _pending_evidence(self, page: Any, session_key: str, request_id: str) -> bool:
        return bool(await page.evaluate(r"""([session, request]) => {
            const marker = window.__geminiProxyPending;
            const messages = [...document.querySelectorAll('user-query, user-query-content')];
            const normalize = s => s.replace(/\s+/g, ' ').trim();
            return !!marker && marker.session === session && marker.request === request &&
                messages.length > marker.count &&
                messages.slice(marker.count).some(el => normalize(el.innerText || el.textContent || '').includes(normalize(marker.prompt)));
        }""", [session_key, request_id]))

    async def recover_pending(self, session_key: str, target_id: str, request_id: str) -> str:
        if not target_id:
            return ""
        await self.start()
        for page in self._context.pages:
            if await self._target_id(page) != target_id:
                continue
            url = self._conversation_url(page.url, None)
            if url and await self._pending_evidence(page, session_key, request_id):
                async with self._pool_condition:
                    self._pending_sessions.pop(session_key, None)
                    owned_elsewhere = any(name != session_key and candidate is page and name in self._active_sessions
                                          for name, candidate in self._scope_pages.items())
                    if (session_key not in self._active_sessions and not owned_elsewhere and
                            page is not self._unkeyed_page and
                            (session_key in self._scope_pages or len(self._scope_pages) < self.cfg.browser_tab_limit)):
                        await self._deduplicate_conversation(url, session_key, preferred=page)
                        self._scope_pages[session_key] = page
                        self._page_targets[session_key] = target_id
                        self._page_used[session_key] = time.monotonic()
                    self._pool_condition.notify_all()
                logger.info("恢复未确认的 Gemini 会话 session=%s url=%s", session_key, url)
                return url
        return ""

    async def abandon_pending(self, session_key: str, target_id: str) -> None:
        async with self._pool_condition:
            page = None
            if self._page_targets.get(session_key) == target_id and session_key not in self._active_sessions:
                page = self._scope_pages.pop(session_key, None)
                self._page_targets.pop(session_key, None)
                self._page_used.pop(session_key, None)
            self._pending_sessions.pop(session_key, None)
            if page is not None and not page.is_closed():
                await page.close()
            self._pool_condition.notify_all()

    async def _check_limit_notice(self) -> None:
        result = await self._page.evaluate(r'''() => {
          const nodes = document.querySelectorAll('[role="dialog"], [role="alertdialog"], [role="alert"]');
          for (const node of nodes) {
            if (!node.getClientRects().length ||
                node.closest('model-response, message-content, [contenteditable="true"]')) continue;
            const clone = node.cloneNode(true);
            clone.querySelectorAll('model-response, message-content, [contenteditable="true"]').forEach(el => el.remove());
            const label = (clone.innerText || clone.textContent || '').replace(/\s+/g, ' ').trim();
            if (/^(?:limit reached|usage limit reached|you(?:'|’)ve reached your (?:usage )?limit|已达到使用量上限|已达到使用上限|已达到限额)[.!。！]?$/i.test(label)) return 'browser_quota_exhausted';
            if (/^(?:too many requests|rate limit reached|请求过于频繁|请求次数过多)[.!。！]?$/i.test(label)) return 'browser_rate_limit';
          }
          return '';
        }''')
        if result:
            raise BrowserLimitError(result)

    async def _bound_load_state(self, url: str, recovery: _BoundLoadRecovery) -> dict[str, Any]:
        page = recovery.page
        if page.is_closed() or normalize_browser_conversation_url(page.url) != url:
            return {}
        state = await asyncio.wait_for(page.evaluate(
            _BOUND_LOAD_STATE_JS,
            {"input": ", ".join(_INPUT_SELECTORS), "stop": _COMPOSER_DOM["stop"],
             "upload": _COMPOSER_DOM["progress"], "preview": _COMPOSER_DOM["previews"],
             "prompt": recovery.prompt},
        ), 3)
        return state if normalize_browser_conversation_url(state["url"]) == url else {}

    async def _repair_bound_load(self, url: str, key: str) -> None:
        recovery = self._bound_load_recovery.get(url)
        if not recovery or recovery.page is not self._page:
            return
        state = await self._bound_load_state(url, recovery)
        if not state.get("empty"):
            if recovery.reload_attempted and state.get("history"):
                self._bound_load_recovery.pop(url, None)
                self._reload_sessions.discard(key)
            return
        if recovery.reload_attempted or not state["safe"]:
            raise BrowserBusyError("Gemini bound conversation history is still unavailable")

        async def wait_for_history(state: dict[str, Any], *, allow_toast: bool = False) -> dict[str, Any]:
            until = time.monotonic() + _BOUND_LOAD_WAIT
            while state.get("empty") and state["safe"] and time.monotonic() < until:
                if allow_toast and state["toast"]:
                    break
                await asyncio.sleep(0.25)
                state = await self._bound_load_state(url, recovery)
            return state

        state = await wait_for_history(state, allow_toast=True)
        if state.get("history"):
            self._reload_sessions.discard(key)
        if not (state.get("empty") and state["safe"]):
            if state.get("empty"):
                raise BrowserBusyError("Gemini bound conversation history is still unavailable")
            return
        await self._check_limit_notice()
        recovery.reload_attempted = True
        logger.warning("Gemini bound history action=reload load_toast=%s", state["toast"])
        response = await self._navigate(recovery.page, url, wait_until="domcontentloaded", timeout=15000)
        if response is not None and response.status == 429:
            raise BrowserLimitError("browser_rate_limit")
        state = await wait_for_history(await self._bound_load_state(url, recovery))
        await self._check_limit_notice()
        if state.get("history"):
            self._bound_load_recovery.pop(url, None)
            self._reload_sessions.discard(key)
            logger.info("Gemini bound history status=restored")
        elif state.get("empty") and state["safe"] and response is not None and 200 <= response.status < 400:
            recovery.reload_failed = True
            logger.warning("Gemini bound history status=unavailable_after_reload")
            raise BrowserBusyError("Gemini bound conversation history is still unavailable")
        else:
            raise BrowserBusyError("Gemini bound conversation reload could not be verified")

    async def _repair_idle_bound_load(self) -> None:
        for url, recovery in list(self._bound_load_recovery.items()):
            if recovery.page.is_closed() or normalize_browser_conversation_url(recovery.page.url) != url:
                self._bound_load_recovery.pop(url, None)
                continue
            if recovery.reload_attempted:
                continue
            key = next((key for key, page in self._scope_pages.items() if page is recovery.page), None)
            if key is None:
                continue
            state = await self._bound_load_state(url, recovery)
            if state.get("empty") and state["safe"]:
                token = _active_page.set(recovery.page)
                try:
                    await self._repair_bound_load(url, key)
                except BrowserBusyError:
                    pass  # A verified persistent failure is handled by the restart checks below.
                finally:
                    _active_page.reset(token)
                return  # Bound one repair per idle cycle.

    async def _restore_bound_conversation(self, expected: str, gem_id: str | None,
                                          session_key: str, *, force_reload: bool = False) -> None:
        page = self._page
        snapshot = """() => ({
            url: location.href,
            users: document.querySelectorAll('user-query, user-query-content').length,
            responses: document.querySelectorAll('model-response').length,
            composer: [...document.querySelectorAll('rich-textarea [contenteditable="true"], div.ql-editor[contenteditable="true"], [role="textbox"][contenteditable="true"]')].some(el => el.getClientRects().length)
        })"""

        async def observe(timeout_sec: float) -> tuple[bool, float | None, dict[str, Any]]:
            deadline = time.monotonic() + timeout_sec
            previous = None
            stable_since = None
            root_since = None
            while time.monotonic() < deadline:
                current = page.url or ""
                parts = urlsplit(current)
                if parts.netloc == "accounts.google.com":
                    raise AuthError("专用 Chrome 尚未登录 Google 账号")
                if parts.netloc == "www.google.com" and (parts.path == "/sorry" or parts.path.startswith("/sorry/")):
                    raise BrowserLimitError("browser_rate_limit")
                await self._check_limit_notice()
                state = await asyncio.wait_for(page.evaluate(snapshot), 3)
                current = state["url"]
                parts = urlsplit(current)
                if parts.netloc == "accounts.google.com":
                    raise AuthError("专用 Chrome 尚未登录 Google 账号")
                if parts.netloc == "www.google.com" and (parts.path == "/sorry" or parts.path.startswith("/sorry/")):
                    raise BrowserLimitError("browser_rate_limit")
                canonical = self._conversation_url(current, gem_id)
                counts = (state["users"], state["responses"])
                now = time.monotonic()
                if canonical == expected and sum(counts) and state["composer"]:
                    if stable_since is None or counts != previous:
                        stable_since = now
                    elif stable_since is not None and now - stable_since >= 0.8:
                        return True, root_since, state
                else:
                    stable_since = None
                previous = counts
                root = (parts.scheme == "https" and parts.netloc == "gemini.google.com" and
                        parts.path.rstrip("/") == "/app" and not sum(counts) and state["composer"])
                root_since = (root_since or now) if root else None
                await asyncio.sleep(0.25)
            await self._check_limit_notice()
            final = await asyncio.wait_for(page.evaluate(snapshot), 3)
            final_parts = urlsplit(final["url"])
            if final_parts.netloc == "accounts.google.com":
                raise AuthError("专用 Chrome 尚未登录 Google 账号")
            if final_parts.netloc == "www.google.com" and (final_parts.path == "/sorry" or final_parts.path.startswith("/sorry/")):
                raise BrowserLimitError("browser_rate_limit")
            return False, root_since, final

        # 1) 若当前标签页已停留在目标会话地址，先静默等待 DOM 渲染，避免无谓刷新；
        #    若用户在网页端刚删掉/关闭了该对话导致当前页 DOM 为空，不直接判错，而是进入下方重载二次确认流程。
        if not force_reload and self._conversation_url(page.url or "", gem_id) == expected:
            recovered, _, _ = await observe(5.0)
            if recovered:
                return
            logger.warning("当前标签页未检测到原对话消息，准备重载确认 session=%s expected_url=%s", session_key, expected)

        # 2) 重载确认：需要连续 2 次完整空 /app 观测才确认对话缺失；偶发单次加载异常会再重载一次兜底。
        empty_observations = 0
        ambiguous_failures = 0
        while empty_observations < 2 and ambiguous_failures < 2:
            response = await self._navigate(page, expected, wait_until="domcontentloaded", timeout=15000)
            if response is not None and response.status == 429:
                raise BrowserLimitError("browser_rate_limit")
            status_ok = response is not None and 200 <= response.status < 400
            if response is not None and not status_ok:
                raise RuntimeError(f"网页会话加载失败 status={response.status} expected_url={expected!r} actual_url={page.url!r}")
            recovered, root_since, final = await observe(12.0)
            if recovered:
                return
            final_parts = urlsplit(final["url"])
            final_empty = (final_parts.scheme == "https" and final_parts.netloc == "gemini.google.com" and
                           final_parts.path.rstrip("/") == "/app" and not final["users"] and
                           not final["responses"] and final["composer"])
            if (root_since is not None and time.monotonic() - root_since >= 1 and status_ok and
                    final_empty and expected.startswith("https://gemini.google.com/app/")):
                empty_observations += 1
            else:
                ambiguous_failures += 1
        if empty_observations >= 2:
            raise BrowserConversationMissingError(session_key, expected)
        raise RuntimeError(f"无法确认恢复原网页对话 expected_url={expected!r} recorded_url='' actual_url={page.url!r}")

    async def _clear_uploaded_previews(self, box: Any) -> None:
        generation_deadline = time.monotonic() + 10.0
        cleanup_deadline: float | None = None
        while True:
            state = await box.evaluate(_COMPOSER_STATE_JS, {**_COMPOSER_DOM, "clear": True}, timeout=2000)
            now = time.monotonic()
            if state["generating"]:
                if now >= generation_deadline:
                    raise BrowserBusyError("网页回复仍在生成")
            else:
                if not state["previews"] and not state["uploading"]:
                    return
                if cleanup_deadline is None:
                    cleanup_deadline = now + 2.0
                if now >= cleanup_deadline:
                    raise RuntimeError("Gemini 输入区还有残留附件或附件正在上传，已停止发送")
            await asyncio.sleep(0.1)

    async def _upload_files(self, box: Any, files: list[str], *, strict: bool = False) -> int:
        assert self._page is not None
        valid_files = [str(Path(f)) for f in files if f and Path(f).is_file()]
        if not valid_files:
            raise RuntimeError("没有可上传的有效图片文件")
        page = self._page
        file_input = page.locator('input[type="file"][accept*="image"]').first
        if not await file_input.count():
            trigger = await self._find_first(_UPLOAD_TRIGGER_SELECTORS, timeout_ms=5000)
            if trigger is None:
                raise RuntimeError("找不到 Gemini 图片上传入口按钮")
            await self._dom_click(trigger)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if await file_input.count() > 0:
                    break
                fallback_input = page.locator('input[type="file"]').first
                if await fallback_input.count() > 0:
                    file_input = fallback_input
                    break
                await asyncio.sleep(0.15)
        if not await file_input.count():
            raise RuntimeError("找不到 Gemini 文件上传控件")
        await file_input.set_input_files(valid_files)
        await asyncio.sleep(0.2)
        await self._clear_overlays()
        expected = len(valid_files)
        deadline = time.monotonic() + 25.0
        while True:
            if strict:
                await self._check_limit_notice()
            state = await box.evaluate(_COMPOSER_STATE_JS, _COMPOSER_DOM, timeout=2000)
            if state["generating"]:
                raise BrowserBusyError("网页回复仍在生成")
            if state["previews"] > expected:
                raise RuntimeError("Gemini 输入区出现额外附件，已停止发送")
            if state["previews"] == expected and not state["uploading"]:
                return expected
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Gemini 网页图片上传超时 expected={expected} actual={state['previews']}")
            await asyncio.sleep(0.25)

    async def _prepare_composer(
        self,
        box: Any,
        prompt: str,
        files: list[str] | None,
        *,
        strict: bool,
        reference: tuple[str, str] | None,
        browser_skill: str,
        browser_thinking: str,
        browser_model: str,
    ) -> tuple[str, int]:
        async def compose(text: str) -> None:
            await box.fill("")
            await box.focus()
            if browser_skill:
                _active_stage.set("skill-input")
                if not strict:
                    raise RuntimeError("技能路由缺少严格会话保护")
                try:
                    await self._insert_skill_prompt(box, browser_skill, text, browser_thinking, browser_model)
                except RuntimeError as exc:
                    raise BrowserInputError(str(exc)) from exc
            else:
                _active_stage.set("plain-input")
                await self._insert_plain_prompt(box, text)

        user_files = files or []
        if reference:
            path, note = reference
            try:
                with Path(path).open("rb") as source:
                    if not source.read(1):
                        raise OSError("empty reference")
            except (OSError, ValueError):
                logger.warning("Gemini first-turn character sheet is unavailable")
            else:
                # Selecting a skill can rebuild Gemini's composer and drop existing previews.
                # Finish inserting the skill and text before uploading either attachment.
                noted_prompt = note + "\n\n" + prompt
                await compose(noted_prompt)
                try:
                    total = await self._upload_files(box, [*user_files, path], strict=True)
                    if total != len(user_files) + 1:
                        raise RuntimeError("reference or user attachment missing")
                    return noted_prompt, total
                except (BrowserBusyError, BrowserLimitError):
                    raise
                except Exception as exc:
                    if _is_page_failure(exc):
                        raise
                    logger.warning("Gemini character sheet upload failed stage=prepare error=%s", type(exc).__name__)
                    await self._clear_uploaded_previews(box)

        await compose(prompt)
        count = await self._upload_files(box, user_files, strict=strict) if user_files else 0
        if reference and count != len(user_files):
            raise RuntimeError("Gemini user attachments could not be restored")
        return prompt, count

    async def _native_draw_dom(self, action: str, url: str, request: str, *, prompt="", suffix="") -> dict:
        return await self._page.evaluate(_NATIVE_DRAW_DOM_JS, {
            "action": action, "url": url, "request": request, "prompt": prompt,
            "suffix": suffix, "stopSelector": ", ".join(_STOP_SELECTORS),
        })

    async def _click_native_draw(self, action: str, url: str, request: str) -> dict:
        state = await self._native_draw_dom(action, url, request)
        if not state.get("button"):
            return state
        # Gemini's Stop requires a trusted click. The page-side capture guard
        # rechecks the active turn and URL at the event itself.
        button = self._page.locator("button[data-relay-native-button]")
        try:
            await button.click(timeout=2500)
        finally:
            outcome = await self._native_draw_dom("click-result", url, request)
        if "clicked" not in outcome:
            raise BrowserBusyError("Gemini click outcome could not be confirmed")
        return {**state, **outcome}

    async def _stop_native_draw(self, url: str, request: str) -> str:
        try:
            state = await self._click_native_draw("stop", url, request)
        except (PlaywrightTimeoutError, BrowserBusyError):
            return "stop_unconfirmed"
        if not state.get("clicked"):
            return "landed" if state.get("landed") else "stop_unconfirmed"
        idle_since = None
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            state = await self._native_draw_dom("scan", url, request)
            if not state.get("owned"):
                return "stop_unconfirmed"
            if state.get("landed"):
                return "landed"
            now = time.monotonic()
            if state.get("idle"):
                if idle_since is None:
                    idle_since = now
                elif now - idle_since >= 0.75:
                    return "stopped"
            else:
                idle_since = None
            await asyncio.sleep(0.15)
        return "stop_unconfirmed"

    async def _edit_native_draw(self, url: str, request: str, edit_recovery: tuple[str, Callable, Callable]) -> str:
        suffix, reserve_edit, release_edit = edit_recovery
        try:
            async with self._selection_lock, self._focus_emulation(self._page):
                opened = await self._click_native_draw("open", url, request)
                if opened.get("clicked"):
                    for _ in range(10):
                        editor = await self._native_draw_dom("editor", url, request, suffix=suffix)
                        if editor.get("editor"):
                            break
                        await asyncio.sleep(0.1)
                    else:
                        return await self._cancel_native_edit(url, request)
                    box = self._page.locator("user-query [data-relay-native-edit]")
                    await box.evaluate(_PASTE_TEXT_JS, "\n\n" + suffix, timeout=2000)
                    for _ in range(10):
                        ready = await self._native_draw_dom("edit-ready", url, request)
                        if ready.get("ready"):
                            break
                        await asyncio.sleep(0.1)
                    else:
                        return await self._cancel_native_edit(url, request)
                    if not await reserve_edit():
                        return await self._cancel_native_edit(url, request)
                    # From the moment dispatch starts, any exception leaves the claim intact.
                    try:
                        submitted = await self._click_native_draw("submit", url, request)
                        if not submitted.get("clicked"):
                            await release_edit()
                            return await self._cancel_native_edit(url, request)
                        for _ in range(30):
                            result = await self._native_draw_dom("edited", url, request)
                            if result.get("confirmed"):
                                return "edited"
                            await asyncio.sleep(0.15)
                    except Exception as exc:
                        logger.warning("Gemini native draw edit confirmation error=%s", type(exc).__name__)
                    return "edit_uncertain"
        except Exception as exc:
            if _is_page_failure(exc):
                raise
            logger.warning("Gemini native draw edit preparation error=%s", type(exc).__name__)
        return await self._cancel_native_edit(url, request)

    async def _cancel_native_edit(self, url: str, request: str) -> str:
        state = await self._native_draw_dom("cancel", url, request)
        if state.get("landed"):
            return "landed"
        if state.get("owned") and state.get("idle") and state.get("clean"):
            return "stopped"
        return "stop_unconfirmed"

    async def _inspect_dedicated_browser(self) -> dict[str, int]:
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        powershell = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        runner = Path(__file__).resolve().parent.parent / "deploy" / "run-at-logon.ps1"
        process = await asyncio.create_subprocess_exec(
            str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", str(runner), "-Component", "InspectBrowser",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), 8)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        return json.loads(stdout) if process.returncode == 0 else {}

    async def _maintenance_pages(self, *, allow_stalled: bool = False,
                                 failed_load_pages: set[Any] | None = None) -> list[Any] | None:
        pages = [page for page in self._context.pages if not page.is_closed()]
        for page in pages:
            if urlsplit(page.url or "").netloc != "gemini.google.com":
                return None
            activity = await asyncio.wait_for(page.evaluate(
                """({input, stop, upload, preview}) => {
                    const visible = e => e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
                    return {
                        generating: [...document.querySelectorAll(stop)].some(visible),
                        composing: [...document.querySelectorAll(upload + ', ' + preview)].some(visible)
                            || [...document.querySelectorAll(input)].some(e => visible(e) && e.innerText.trim())
                    };
                }""",
                {"input": ", ".join(_INPUT_SELECTORS), "stop": _COMPOSER_DOM["stop"],
                 "upload": _COMPOSER_DOM["progress"], "preview": _COMPOSER_DOM["previews"]},
            ), 2)
            if activity["composing"]:
                if not failed_load_pages or page not in failed_load_pages:
                    return None
                url = normalize_browser_conversation_url(page.url)
                recovery = self._bound_load_recovery.get(url)
                if not recovery or recovery.page is not page:
                    return None
                state = await self._bound_load_state(url, recovery)
                if not (state.get("empty") and state["safe"]):
                    return None
            if activity["generating"]:
                url = self._conversation_url(page.url, None)
                stalled = next((item for item in self._stalled_turns.values() if item[0] == url), None)
                if not allow_stalled or not stalled or time.monotonic() - stalled[2] < 15:
                    return None
                state = await asyncio.wait_for(page.evaluate(_OWNED_RESPONSE_JS, stalled[1]), 2)
                reply = state.get("reply") or {}
                if not state.get("matched") or not state.get("latest") or reply.get("text") or reply.get("generatedImage"):
                    return None
        return pages

    async def _restart_dedicated_browser(self, pid: int) -> bool:
        browser = self._browser
        session = await browser.new_browser_cdp_session()
        processes = await session.send("SystemInfo.getProcessInfo")
        if not any(item["type"] == "browser" and item["id"] == pid for item in processes["processInfo"]):
            await session.detach()
            return False
        try:
            await asyncio.wait_for(session.send("Browser.close"), 5)
        except PlaywrightError:
            if browser.is_connected():
                raise
        for _ in range(20):
            if not browser.is_connected():
                break
            await asyncio.sleep(0.25)
        if browser.is_connected():
            await session.detach()
            return False
        self.client = self._browser = self._context = self._page = None
        self._last_browser_launch = time.monotonic()
        await self._launch_dedicated_browser()
        await self.start()
        return True

    async def maintain(self, quiet: Callable[[], bool]) -> None:
        if not self._uses_local_windows_chrome() or not self._browser or not self._browser.is_connected():
            return
        metrics = await self._inspect_dedicated_browser()
        if not metrics:
            return
        self._browser_metrics = metrics
        now = time.monotonic()
        under_pressure = metrics["freeMiB"] < metrics["totalMiB"] * 0.05 and metrics["workingMiB"] > metrics["totalMiB"] * 0.15
        self._pressure_samples = self._pressure_samples + 1 if under_pressure else 0
        logger.info("Gemini browser processes=%d work_mib=%d free_mib=%d total_mib=%d pressure_samples=%d",
                    metrics["processes"], metrics["workingMiB"], metrics["freeMiB"],
                    metrics["totalMiB"], self._pressure_samples)
        restart_interval = self.cfg.browser_idle_restart_sec
        refresh_interval = self.cfg.browser_idle_refresh_sec
        restart = ((restart_interval and now - self._last_restart >= restart_interval)
                   or self._restart_requested or self._pressure_samples >= 3)
        refresh = refresh_interval and now - self._last_refresh >= refresh_interval
        if not (restart or refresh or self._bound_load_recovery) or not quiet():
            return
        async with self._pool_condition:
            if not self.is_idle() or not quiet():
                return
            self._maintenance = True
        try:
            await self._repair_idle_bound_load()
            if not quiet():
                return
            verified_loads = {}
            for url, recovery in self._bound_load_recovery.items():
                if not recovery.reload_failed or recovery.restart_attempted:
                    continue
                state = await self._bound_load_state(url, recovery)
                if state.get("empty") and state["safe"]:
                    verified_loads[url] = recovery
            restart_for_load = bool(verified_loads) and now - self._last_restart >= 300
            if not (restart or refresh or restart_for_load):
                return
            confirmed_stalled = {url for url, _, failed_at in self._stalled_turns.values() if now - failed_at >= 15}
            if any(now - since < 240 and not (restart_for_load and url in verified_loads)
                   and (not self._restart_requested or url not in confirmed_stalled)
                   for url, since in self._uncertain_since.items()):
                return
            pages = await self._maintenance_pages(
                allow_stalled=self._restart_requested,
                failed_load_pages={item.page for item in verified_loads.values()} if restart_for_load else None,
            )
            if pages is None or not quiet():
                return
            if restart_for_load:
                for url, recovery in verified_loads.items():
                    state = await self._bound_load_state(url, recovery)
                    if recovery.page not in pages or not (state.get("empty") and state["safe"]):
                        return
                if not quiet():
                    return
            if (restart or restart_for_load) and now - self._last_restart >= 300:
                self._last_restart = self._last_refresh = now
                self._restart_requested = False
                self._pressure_samples = 0
                for recovery in verified_loads.values():
                    recovery.restart_attempted = True
                async with asyncio.timeout(45):
                    restarted = await self._restart_dedicated_browser(metrics["pid"])
                logger.info("Gemini browser maintenance action=restart connected=%s", restarted)
            elif refresh:
                self._last_refresh = now
                managed = set(self._scope_pages.values())
                async with asyncio.timeout(30):
                    for page in pages:
                        if not quiet():
                            break
                        if page in managed and self._conversation_url(page.url, None):
                            await self._navigate(page, page.url, wait_until="domcontentloaded", timeout=5000)
                logger.info("Gemini browser maintenance action=refresh")
        finally:
            async with self._pool_condition:
                self._maintenance = False
                self._pool_condition.notify_all()

    def is_idle(self) -> bool:
        """当前浏览器是否完全空闲（无活跃会话、无未确认首轮、无非严格页占用）。"""
        return (
            not self._maintenance
            and not self._active_sessions
            and not self._pending_sessions
            and self._unkeyed_page is None
        )

    @staticmethod
    def _extract_app_conversation_id(cid: str) -> str:
        canonical = normalize_browser_conversation_url(cid)
        if not canonical:
            return ""
        match = re.fullmatch(r"/app/([A-Za-z0-9_-]+)", urlsplit(canonical).path)
        return match.group(1) if match else ""

    async def rename_conversation(self, cid: str, new_title: str) -> bool:
        """在浏览器空闲时为侧边栏中的指定 Gemini 对话窗口改名。

        返回 True 表示已改名（或原名已一致）；返回 False 表示当前非空闲或暂未连接（留待下次闲时再试）；
        DOM 异常或找不到对话时抛出异常由上层计次退避。
        """
        title = " ".join((new_title or "").split()).strip()[:120]
        conv_id = self._extract_app_conversation_id(cid)
        if not conv_id or not title:
            raise ValueError(f"无效的改名参数 cid={cid!r} title={new_title!r}")
        if not self.is_idle():
            return False
        if self._browser is None or not self._browser.is_connected() or self._context is None:
            try:
                async with self._init_lock:
                    if self._browser is None or not self._browser.is_connected() or self._context is None:
                        await self._connect_cdp()
            except Exception:
                return False
        if not self.is_idle():
            return False

        async with self._selection_lock:
            if not self.is_idle():
                return False
            page = None
            for candidate in getattr(self._context, "pages", []) or []:
                if not candidate.is_closed() and "gemini.google.com" in (candidate.url or ""):
                    page = candidate
                    break
            if page is None:
                if self._default_page is not None and not self._default_page.is_closed():
                    page = self._default_page
                else:
                    return False

            token = _active_page.set(page)
            try:
                await self._restore_minimized_window(page)
                async with self._focus_emulation(page):
                    await self._clear_overlays()
                    item_sel = f'gem-nav-list-item[data-conversation-id="c_{conv_id}"]'
                    fallback_sel = f'gem-nav-list-item:has(a[href="/app/{conv_id}"])'

                    async def find_item():
                        loc = page.locator(item_sel).first
                        if await loc.count() > 0:
                            return loc
                        loc = page.locator(fallback_sel).first
                        if await loc.count() > 0:
                            return loc
                        return None

                    item = await find_item()
                    if item is None or not await item.is_visible():
                        toggle = await self._find_first(_SIDEBAR_TOGGLE_SELECTORS, timeout_ms=2000)
                        if toggle is not None:
                            await self._dom_click(toggle)
                            await asyncio.sleep(0.4)
                        item = await find_item()
                    if item is None:
                        # 尝试向下滚动侧边栏对话列表以加载更早的历史项
                        for _ in range(5):
                            scrolled = await page.evaluate(r"""() => {
                                const list = document.querySelector('conversations-list, .conversations-container, mat-sidenav');
                                if (!list) return false;
                                const prev = list.scrollTop;
                                list.scrollTop = list.scrollHeight;
                                return list.scrollTop !== prev;
                            }""")
                            if not scrolled:
                                break
                            await asyncio.sleep(0.4)
                            item = await find_item()
                            if item is not None:
                                break
                    if item is None:
                        raise RuntimeError(f"侧边栏未找到对话项 c_{conv_id}")

                    current_title = await item.evaluate(r"""el => {
                        const t = el.querySelector('.title-text');
                        if (t && t.textContent) return t.textContent.trim();
                        const a = el.querySelector('a[aria-label]');
                        return a ? (a.getAttribute('aria-label') || '').trim() : '';
                    }""")
                    if current_title == title:
                        return True

                    menu_btn = item.locator('[data-test-id="actions-menu-button"] button').first
                    if not await menu_btn.count():
                        menu_btn = item.locator('[data-test-id="actions-menu-button"]').first
                    if not await menu_btn.count():
                        raise RuntimeError(f"对话项 c_{conv_id} 缺少操作菜单按钮")
                    await menu_btn.evaluate("el => el.click()")

                    rename_btn = page.locator('[data-test-id="rename-button"]').first
                    await rename_btn.wait_for(state="visible", timeout=5000)
                    await rename_btn.evaluate("el => el.click()")

                    dialog = page.locator("edit-title-dialog").first
                    await dialog.wait_for(state="visible", timeout=5000)

                    title_input = dialog.locator('[data-test-id="edit-title-input"] input').first
                    if not await title_input.count():
                        title_input = dialog.locator('input[type="text"], input').first
                    await title_input.wait_for(state="visible", timeout=5000)
                    await title_input.fill(title)
                    await asyncio.sleep(0.15)

                    save_btn = dialog.locator('[data-test-id="save-button"] button:not([disabled])').first
                    if not await save_btn.count():
                        save_btn = dialog.locator('button:not([disabled])').last
                    await save_btn.wait_for(state="visible", timeout=5000)
                    await save_btn.evaluate("el => el.click()")

                    await dialog.wait_for(state="hidden", timeout=5000)
                    await asyncio.sleep(0.3)

                    updated_title = await item.evaluate(r"""el => {
                        const t = el.querySelector('.title-text');
                        if (t && t.textContent) return t.textContent.trim();
                        const a = el.querySelector('a[aria-label]');
                        return a ? (a.getAttribute('aria-label') || '').trim() : '';
                    }""")
                    if updated_title != title:
                        raise RuntimeError(f"改名后标题未生效 expected={title!r} actual={updated_title!r}")
                    return True
            finally:
                try:
                    await self._clear_overlays()
                except Exception:
                    pass
                _active_page.reset(token)

    async def _send_in_browser(
        self,
        *,
        prompt: str,
        gem_id: str | None,
        chat_url: str,
        files: list[str] | None = None,
        browser_thinking: str = "",
        browser_model: str = "hydrogen",
        browser_skill: str = "",
        before_send: Any = None,
        on_conversation: Any = None,
        scope: str = "",
        queue_timeout: float | None = None,
        request_deadline: float | None = None,
        session_key: str = "",
        on_not_sent: Any = None,
        request_id: str = "",
        reply_meta: dict[str, Any] | None = None,
        reply_ready: Callable[[str], bool] | None = None,
        reference: tuple[str, str] | None = None,
        watch_native_draw: bool = False,
        edit_recovery: tuple[str, Callable, Callable] | None = None,
        previous_draw_request: str = "",
    ) -> tuple[str, str]:
        budget = self.cfg.request_timeout
        started = time.monotonic()
        deadline = min(started + budget, request_deadline or float("inf")) - min(2, budget / 10)
        async with self._pool_condition:
            async with asyncio.timeout(queue_timeout if queue_timeout is not None else 5):
                await self._pool_condition.wait_for(lambda: not self._maintenance)
        if self._page is None or self._page.is_closed() or (self._browser is not None and not self._browser.is_connected()):
            await self.start()
        assert self._page is not None

        canonical_chat = self._conversation_url(chat_url, gem_id)
        _active_stage.set("page-restore")
        async with self._use_page(scope, queue_timeout, session_key, canonical_chat=canonical_chat):
            strict = bool(browser_thinking)
            if strict and chat_url and not self._conversation_url(chat_url, gem_id):
                raise RuntimeError("网页会话链接无效")
            stalled = self._stalled_turns.get(session_key) if self.cfg.rebind_missing_conversation else None
            if strict and canonical_chat in self._bound_load_recovery:
                await self._repair_bound_load(canonical_chat, session_key or scope)
            if strict and canonical_chat in self._uncertain_urls and (not stalled or stalled[0] != canonical_chat):
                since = self._uncertain_since.get(canonical_chat, time.monotonic())
                if time.monotonic() - since < 120:
                    raise BrowserBusyError(f"网页请求尚未结束 expected_url={canonical_chat!r} recorded_url={canonical_chat!r} actual_url={self._page.url!r}")
            await self._restore_minimized_window(self._page)
            target_url = ""
            if chat_url and chat_url.startswith("https://gemini.google.com/"):
                target_url = chat_url
            elif gem_id:
                target_url = (
                    gem_id
                    if gem_id.startswith("http")
                    else f"https://gemini.google.com/gem/{gem_id}"
                )
            else:
                target_url = "https://gemini.google.com/app"

            cur = self._page.url or ""
            # 已有会话：如果当前就在同一会话 URL 上就不刷新页面
            response = None
            if strict and chat_url:
                reload = (session_key or scope) in self._reload_sessions
                self._reload_sessions.discard(session_key or scope)
                await self._restore_bound_conversation(canonical_chat, gem_id, session_key, force_reload=reload)
            elif not (chat_url and self._conversation_url(cur, gem_id) == canonical_chat):
                self._reload_sessions.discard(session_key or scope)
                response = await self._navigate(self._page, target_url, wait_until="domcontentloaded", timeout=30000)
                if strict and response is not None and response.status == 429:
                    raise BrowserLimitError("browser_rate_limit")
                if strict:
                    parts = urlsplit(self._page.url or "")
                    if parts.scheme == "https" and parts.netloc == "www.google.com" and (
                        parts.path == "/sorry" or parts.path.startswith("/sorry/")
                    ):
                        raise BrowserLimitError("browser_rate_limit")
                await asyncio.sleep(1.5)

            if "accounts.google.com" in (self._page.url or ""):
                raise AuthError("专用 Chrome 尚未登录 Google 账号，请先在弹出的 Chrome 窗口登录 Gemini 网页版")
            if strict and chat_url and self._conversation_url(self._page.url, gem_id) != self._conversation_url(chat_url, gem_id):
                raise RuntimeError(f"无法确认恢复原网页对话 expected_url={canonical_chat!r} recorded_url='' actual_url={self._page.url!r}")
            if strict and stalled and stalled[0] == canonical_chat:
                state = await self._turn_state(stalled[1], read_reply=True)
                reply = state.get("reply") or {}
                if state.get("matched") and state.get("latest") and not (reply.get("text") or reply.get("generatedImage")):
                    if time.monotonic() - stalled[2] < 15 and await self._is_generating():
                        raise BrowserBusyError("Gemini previous generation is active")
                    self._recent_rebuilds[session_key] = time.monotonic()
                    self._stalled_turns.pop(session_key, None)
                    raise BrowserConversationMissingError(session_key, canonical_chat)
                self._stalled_turns.pop(session_key, None)
            if strict and canonical_chat in self._uncertain_urls:
                generating = False
                for selector in _STOP_SELECTORS:
                    if await self._page.locator(selector).first.is_visible():
                        generating = True
                        break
                since = self._uncertain_since.get(canonical_chat, time.monotonic())
                if generating and time.monotonic() - since >= 240:
                    try:
                        await self._restore_bound_conversation(canonical_chat, gem_id, session_key, force_reload=True)
                    except (BrowserConversationMissingError, PlaywrightTimeoutError) as exc:
                        raise BrowserBusyError(f"网页恢复未确认 expected_url={canonical_chat!r} recorded_url={canonical_chat!r} actual_url={self._page.url!r}") from exc
                    generating = any([await self._page.locator(selector).first.is_visible() for selector in _STOP_SELECTORS])
                if generating:
                    raise BrowserBusyError(f"网页回复仍在生成 expected_url={canonical_chat!r} recorded_url={canonical_chat!r} actual_url={self._page.url!r}")
                self._uncertain_urls.discard(canonical_chat)
                self._uncertain_since.pop(canonical_chat, None)
                self._bound_load_recovery.pop(canonical_chat, None)
            if strict and not chat_url:
                expected_path = f"/gem/{gem_id}" if gem_id else "/app"
                parts = urlsplit(self._page.url)
                if parts.scheme != "https" or parts.netloc != "gemini.google.com" or parts.path.rstrip("/") != expected_path:
                    raise RuntimeError("无法确认新对话入口")
                if await self._page.evaluate(_HAS_CONVERSATION_MESSAGES_JS):
                    raise RuntimeError("新对话入口含已有对话消息")
            turn_anchor = None
            submission_reloaded = False
            async with self._selection_lock, self._focus_emulation(self._page):
                _active_stage.set("composer-guard")
                await self._set_unload_guard(self._page, True)
                if strict:
                    await self._check_limit_notice()
                box = await self._find_first(_INPUT_SELECTORS, timeout_ms=15000)
                if box is None:
                    raise BrowserInputError("找不到 Gemini 输入框")
                await self._clear_uploaded_previews(box)
                if previous_draw_request:
                    prior = await self._native_draw_dom("pin", canonical_chat, previous_draw_request)
                    if not prior.get("pinned"):
                        raise BrowserBusyError("Gemini interrupted turn could not be verified before correction")
                if strict:
                    trace = _log_key(f"{session_key}:{request_id}")
                    page_ref = _log_key(self._page_targets.get(session_key or scope, ""))
                    logger.info("Gemini send ref=%s page=%s stage=input pages=%d free_mib=%s chrome_mib=%s",
                                trace, page_ref, len(self._scope_pages), self._browser_metrics.get("freeMiB"),
                                self._browser_metrics.get("workingMiB"))
                    _active_stage.set("model-selection")
                    await self._select_model_and_thinking(browser_thinking, browser_model)

                before_list: list[dict[str, Any]] = await self._page.evaluate(_RESPONSE_JS)
                before_count = len(before_list)

                upload_attempted = bool(files or reference)
                try:
                    prompt, expected_files = await self._prepare_composer(
                        box, prompt, files, strict=strict, reference=reference if strict and not chat_url else None,
                        browser_skill=browser_skill, browser_thinking=browser_thinking, browser_model=browser_model,
                    )
                    if reply_meta is not None:
                        reply_meta["sent_prompt"] = prompt
                    _active_stage.set("send-ready")
                    try:
                        send_btn = await self._wait_send_button()
                    except Exception as exc:
                        await self._log_stage_diagnostics("send-ready", prompt_len=len(prompt), box=box, reason=f"wait_send_error:{type(exc).__name__}")
                        raise
                    if strict and send_btn is None:
                        diag_str = await self._log_stage_diagnostics("send-ready", prompt_len=len(prompt), box=box, reason="send_button_not_ready")
                        raise BrowserInputError(f"无法确认 Gemini 发送按钮就绪 ({diag_str})")
                    if strict:
                        _active_stage.set("send-identity")
                        current = self._page.url or ""
                        if "accounts.google.com" in current:
                            raise AuthError("专用 Chrome 尚未登录 Google 账号")
                        if chat_url:
                            valid_target = self._conversation_url(current, gem_id) == self._conversation_url(chat_url, gem_id)
                        else:
                            parts = urlsplit(current)
                            expected_path = f"/gem/{gem_id}" if gem_id else "/app"
                            valid_target = parts.scheme == "https" and parts.netloc == "gemini.google.com" and parts.path.rstrip("/") == expected_path
                        if not valid_target:
                            raise RuntimeError(f"发送前网页对话位置发生变化 expected_url={canonical_chat!r} recorded_url='' actual_url={current!r}")
                        if not chat_url and await self._page.evaluate(_HAS_CONVERSATION_MESSAGES_JS):
                            raise RuntimeError("发送前新对话入口含已有对话消息")
                        if before_send is None or on_conversation is None:
                            raise RuntimeError("缺少会话发送状态回调")
                        key = session_key or scope
                        target_id = self._page_targets.get(key, "")
                        send_expected = current.split("?")[0].split("#")[0].rstrip("/")
                        if not chat_url and session_key:
                            await self._page.evaluate("""([session, request, prompt]) => {
                                window.__geminiProxyPending = {session, request, prompt,
                                    count: document.querySelectorAll('user-query, user-query-content').length};
                            }""", [session_key, request_id, prompt])
                        if watch_native_draw:
                            await self._native_draw_dom("arm", send_expected, request_id, prompt=prompt)
                        if "target_id" in inspect.signature(before_send).parameters:
                            _active_stage.set("send-claim")
                            await before_send(target_id=target_id)
                        else:
                            await before_send()
                        if not chat_url and session_key:
                            self._pending_sessions[session_key] = time.monotonic()
                        if chat_url:
                            self._uncertain_urls.add(canonical_chat)
                            self._uncertain_since[canonical_chat] = time.monotonic()
                    if send_btn is not None:
                        _active_stage.set("send-click")
                        # The async CDP call may disconnect after the page has received the click.
                        # Only resume cleanup after a definite no-send result.
                        cleanup_if_rejected = upload_attempted
                        upload_attempted = False
                        send_data = {
                            "expected": send_expected if strict else (self._page.url or "").split("?")[0].split("#")[0].rstrip("/"),
                            "isNew": bool(strict and not chat_url),
                            "bound": bool(strict and chat_url),
                            "box": await box.element_handle(),
                            "selectors": _COMPOSER_DOM,
                            "files": expected_files,
                            "promptLen": len(prompt),
                            "prompt": prompt,
                            "recover": strict and deadline - time.monotonic() >= 20,
                            "previousDrawRequest": previous_draw_request,
                        }
                        if strict:
                            logger.info("Gemini send ref=%s page=%s stage=click chars=%d files=%d",
                                        trace, page_ref, len(prompt), expected_files)
                        try:
                            sent = await self._click_send_once(send_btn, send_data)
                        except Exception as exc:
                            if strict:
                                logger.info("Gemini send ref=%s page=%s stage=submit status=uncertain error=%s",
                                            trace, page_ref, type(exc).__name__)
                            raise
                        if strict:
                            logger.info("Gemini send ref=%s page=%s stage=submit status=%s",
                                        trace, page_ref, "confirmed" if sent else "blocked")
                        turn_anchor = send_data.get("turn")
                        submission_reloaded = bool(send_data.get("submissionReloaded"))
                        if not sent:
                            upload_attempted = cleanup_if_rejected
                            if strict and on_not_sent:
                                await on_not_sent()
                            self._pending_sessions.pop(session_key, None)
                            if chat_url:
                                self._uncertain_urls.discard(canonical_chat)
                                self._uncertain_since.pop(canonical_chat, None)
                            raise BrowserInputError("Gemini 发送前页面、附件或按钮发生变化")
                    else:
                        state = await box.evaluate(_COMPOSER_STATE_JS, _COMPOSER_DOM, timeout=2000)
                        if state["generating"] or state["uploading"] or state["previews"] != expected_files:
                            raise RuntimeError("Gemini 发送前输入区发生变化，已停止发送")
                        upload_attempted = False
                        await self._page.keyboard.press("Enter")
                except BaseException:
                    if upload_attempted:
                        try:
                            await self._clear_uploaded_previews(box)
                        except Exception:
                            logger.debug("清理未发送的附件失败", exc_info=True)
                    raise

            # 等待新回复出现并稳定（支持思考模式的长耗时）
            _active_stage.set("wait-reply")
            if not strict:
                deadline = time.monotonic() + max(60.0, float(self.cfg.request_timeout))
            refresh_at = deadline - min(15, max(4, budget / 6))
            quiet_window = min(35, max(2, budget / 4))
            last_progress = time.monotonic()
            observed_reply = ("", False)
            refreshed = False
            last_text = ""
            last_image = False
            stable_since: float | None = None
            recorded_url = ""
            interruption = ""

            while time.monotonic() < deadline:
                await asyncio.sleep(0.5)
                if strict:
                    await self._check_limit_notice()
                    current_url = self._conversation_url(self._page.url, gem_id)
                    if chat_url and current_url != self._conversation_url(chat_url, gem_id):
                        raise RuntimeError(f"网页对话发生跳转 expected_url={canonical_chat!r} recorded_url={recorded_url!r} actual_url={self._page.url!r}")
                    if current_url and current_url != recorded_url:
                        if recorded_url:
                            raise RuntimeError(f"网页对话发生跳转 expected_url={canonical_chat!r} recorded_url={recorded_url!r} actual_url={self._page.url!r}")
                        if not chat_url and session_key and not (
                            turn_anchor and (await self._turn_state(turn_anchor)).get("matched")
                        ):
                            continue
                        if not chat_url and not session_key and not await self._page.evaluate(_HAS_CONVERSATION_MESSAGES_JS):
                            continue
                        self._uncertain_urls.add(current_url)
                        self._uncertain_since[current_url] = time.monotonic()
                        await on_conversation(current_url)
                        if not chat_url:
                            await self._promote_verified_mode(self._page, current_url)
                        self._pending_sessions.pop(session_key, None)
                        recorded_url = current_url
                if strict:
                    if not turn_anchor:
                        raise RuntimeError("Gemini reply has no confirmed user turn")
                    state = await self._turn_state(turn_anchor, read_reply=True)
                    current = state.get("reply") or {}
                    signature = ((current.get("text") or "").strip(), bool(current.get("generatedImage")))
                    now = time.monotonic()
                    if signature != observed_reply:
                        observed_reply = signature
                        last_progress = now
                    if (recorded_url and not refreshed and now >= refresh_at and now - last_progress >= quiet_window
                            and state.get("matched") and state.get("latest")
                            and (not any(signature) or await self._is_generating())):
                        native = (await self._native_draw_dom("scan", recorded_url, request_id)
                                  if current and watch_native_draw and not submission_reloaded else {})
                        if not (native.get("signal") or native.get("landed")):
                            refreshed = True
                            logger.info("Gemini send ref=%s page=%s stage=reply action=refresh quiet_sec=%.1f",
                                        trace, page_ref, now - last_progress)
                            response = await self._navigate(self._page, recorded_url, wait_until="domcontentloaded", timeout=5000)
                            if response is not None and response.status == 429:
                                raise BrowserLimitError("browser_rate_limit")
                            continue
                    if not (signature[0] or signature[1]) and (
                            not current or not watch_native_draw or refreshed or submission_reloaded):
                        continue
                else:
                    cur_list = await self._page.evaluate(_RESPONSE_JS)
                    if len(cur_list) <= before_count:
                        continue
                    current = cur_list[-1]
                cur_text = (current.get("text") or "").strip()
                cur_image = bool(current.get("generatedImage"))
                if strict and watch_native_draw and not (refreshed or submission_reloaded):
                    url = (self._page.url or "").split("?")[0].split("#")[0].rstrip("/")
                    if recorded_url and url != recorded_url:
                        raise BrowserBusyError("Gemini conversation changed during native draw monitoring")
                    if not recorded_url and url != send_expected:
                        continue
                    native = await self._native_draw_dom("scan", url, request_id)
                    if not native.get("owned"):
                        # A fresh response by itself does not prove that it belongs to this send.
                        continue
                    cur_image = bool(native.get("landed"))
                    if native.get("signal") or cur_image or interruption:
                        if cur_image:
                            interruption = "landed"
                        elif not interruption:
                            interruption = await self._stop_native_draw(url, request_id)
                            logger.warning(
                                "Gemini native draw signal=thinking_overlay stop=%s", interruption,
                            )
                        if not recorded_url:
                            continue
                        if self._conversation_url(self._page.url, gem_id) != recorded_url:
                            raise BrowserBusyError("Gemini conversation changed during native draw recovery")
                        if interruption == "stopped":
                            # Re-read after stopping: the last text delta may contain the closing tag.
                            latest = await self._page.evaluate(_RESPONSE_JS)
                            cur_text = (latest[-1].get("text") or "").strip() if latest else ""
                            verified = await self._native_draw_dom("scan", recorded_url, request_id)
                            if verified.get("landed"):
                                interruption = "landed"
                            elif not (verified.get("owned") and verified.get("idle")):
                                interruption = "stop_unconfirmed"
                            else:
                                block = _standalone_draw_block(cur_text)
                                if block:
                                    cur_text = block
                                    interruption = "local"
                                elif edit_recovery:
                                    edit_recovery_suffix = edit_recovery[0]
                                    interruption = await self._edit_native_draw(recorded_url, request_id, edit_recovery)
                                    edit_recovery = None
                                    if interruption == "edited":
                                        turn_anchor["prompt"] += "\n\n" + edit_recovery_suffix
                                        turn_anchor.pop("turnId", None)
                                        logger.info("Gemini native draw branch=edited")
                                        interruption = ""
                                        last_text = ""
                                        last_image = False
                                        stable_since = None
                                        continue
                        if reply_meta is not None:
                            reply_meta["native_draw"] = interruption
                            reply_meta["generated_image"] = interruption == "landed"
                        if interruption in ("local", "stopped", "landed"):
                            self._uncertain_urls.discard(recorded_url)
                            self._uncertain_since.pop(recorded_url, None)
                        return cur_text, recorded_url
                # 检查是否还在生成（有停止按钮）
                generating = False
                for sel in _STOP_SELECTORS:
                    try:
                        if await self._page.locator(sel).first.is_visible():
                            generating = True
                            break
                    except Exception as exc:
                        if _is_page_failure(exc) or (self._browser is not None and not self._browser.is_connected()):
                            raise
                ready_text = bool(strict and not watch_native_draw and reply_ready and cur_text and reply_ready(cur_text))
                settled = (cur_text or (strict and cur_image)) and cur_image == last_image and not generating
                if cur_text == last_text and (ready_text or settled):
                    if stable_since is None:
                        stable_since = time.monotonic()
                    elif time.monotonic() - stable_since >= 1.5:
                        if strict and watch_native_draw and (refreshed or submission_reloaded) and cur_image:
                            raise BrowserBusyError("Gemini native image appeared during reply recovery")
                        if strict and watch_native_draw and not (refreshed or submission_reloaded):
                            final_native = await self._native_draw_dom("scan", recorded_url, request_id)
                            if not final_native.get("owned") or final_native.get("signal") or final_native.get("landed"):
                                continue
                        if strict:
                            current_url = self._conversation_url(self._page.url, gem_id)
                            if not recorded_url or current_url != recorded_url:
                                raise RuntimeError(f"网页回复缺少已确认的对话地址 expected_url={canonical_chat!r} recorded_url={recorded_url!r} actual_url={self._page.url!r}")
                            self._uncertain_urls.discard(recorded_url)
                            self._uncertain_since.pop(recorded_url, None)
                            if cur_image:
                                if reply_meta is not None:
                                    reply_meta["generated_image"] = True
                                if not cur_text:
                                    logger.warning("网页原生生图已检测 session_key=%s url=%s", session_key, current_url)
                            logger.info("Gemini send ref=%s page=%s stage=reply status=matched refreshed=%s",
                                        trace, page_ref, refreshed)
                            return cur_text, recorded_url
                        return cur_text, self._page.url or target_url
                else:
                    last_text = cur_text
                    last_image = cur_image
                    stable_since = None

            if strict:
                logger.info("Gemini send ref=%s page=%s stage=reply status=timeout refreshed=%s", trace, page_ref, refreshed)
                if refreshed and recorded_url and turn_anchor:
                    state = await self._turn_state(turn_anchor, read_reply=True)
                    reply = state.get("reply") or {}
                    if state.get("matched") and state.get("latest") and not (reply.get("text") or reply.get("generatedImage")):
                        self._stalled_turns[session_key] = (recorded_url, turn_anchor, time.monotonic())
                        if time.monotonic() - self._recent_rebuilds.get(session_key, -float("inf")) < 600:
                            self._restart_requested = True
                        raise BrowserReplyMissingError("Gemini confirmed conversation failed to return this turn")
            if last_text and not strict:
                return last_text, self._page.url or target_url
            raise TimeoutError("等待 Gemini 网页版回复超时")

    async def reconfigure(self, cfg: GeminiConfig) -> None:
        self.cfg = cfg
        self._load_route_prompts()
        await self._resolve_gems_from_browser()

    def persist_now(self) -> None:
        return None

    async def close(self) -> None:
        self._closed = True
        try:
            for page in self._scope_pages.values():
                if not page.is_closed():
                    await page.close()
            self._scope_pages.clear()
            if self._pw is not None:
                await self._pw.stop()
        except Exception:
            pass
        self._pw = None
        self._browser = None
        self._page = None
        self.client = None

    @staticmethod
    def is_auth_error(e: BaseException) -> bool:
        if isinstance(e, AuthError):
            return True
        return "登录" in str(e) or "auth" in str(e).lower()
