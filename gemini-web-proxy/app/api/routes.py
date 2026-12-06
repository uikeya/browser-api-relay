"""核心 HTTP 路由：/v1/models、/v1/chat/completions、健康检查与管理端点。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import logging
import time
from typing import Any, AsyncGenerator
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from ..api.schemas import (
    ChatCompletionChunk,
    ChatCompletionRequest,
    ChatCompletionResponse,
    Choice,
    ChoiceMessage,
    ChunkChoice,
    ChunkDelta,
    ModelItem,
    ModelList,
    Usage,
)
from ..browser_client import (
    BrowserBusyError,
    BrowserConnectionError,
    BrowserConversationMissingError,
    BrowserInputError,
    BrowserLimitError,
    BrowserReplyMissingError,
    BrowserSendUncertainError,
)
from ..config import ROOT, AppConfig
from ..debouncer import Debouncer
from ..gemini_client import GeminiClientManager
from ..incremental import (
    brief_user_text,
    build_prompt,
    extract_session_tag,
    first_system_text,
    last_user_message,
    prompt_hash,
    resolve_session_key,
    strip_image_metadata_noise,
)
from ..official_fallback import OfficialFallback
from ..session_store import (
    BrowserRebindCooldownError,
    SessionStore,
    normalize_browser_conversation_url,
    sanitize_chat_name,
)
from ..shared_memory import SharedMemory
from ..vision import cleanup_images, materialize_images
from ..webhooks import WebhookDispatcher
from ..xml_tools import parse_xml_tools

logger = logging.getLogger("gemini_web_proxy.api")

router = APIRouter()


def _state(request: Request) -> dict[str, Any]:
    return request.app.state.svc


def _check_auth(request: Request, cfg: AppConfig) -> None:
    keys = cfg.server.api_keys
    if not keys:
        return
    auth = request.headers.get("authorization") or ""
    key = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    key = key or (request.headers.get("x-api-key") or "").strip()
    if key not in keys:
        raise HTTPException(status_code=401, detail="Invalid API key")


@router.get("/v1/models")
async def list_models(request: Request) -> ModelList:
    cfg: AppConfig = _state(request)["cfg"]
    seen: list[str] = []
    for m in list(cfg.server.models) + list(cfg.gemini.model_routes.keys()):
        if m and m not in seen:
            seen.append(m)
    return ModelList(data=[ModelItem(id=m) for m in seen])


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    st = _state(request)
    manager: GeminiClientManager = st["manager"]
    cfg: AppConfig = st["cfg"]
    models: list[str] = []
    for m in list(cfg.server.models) + list(cfg.gemini.model_routes.keys()):
        if m and m not in models:
            models.append(m)
    route_status_fn = getattr(manager, "route_status", None)
    return {
        "ok": True,
        "backend": cfg.gemini.backend,
        "gemini_ready": manager.client is not None and getattr(manager.client, "running", True),
        "gem_id": manager.gem_id or "",
        "gem_bound": manager.gem is not None,
        "models": models,
        "routes": route_status_fn() if callable(route_status_fn) else {},
    }


@router.post("/setup/cookies")
async def setup_cookies(request: Request) -> dict[str, Any]:
    """写入 .env 并热更新 webapi 后端 Cookies（仅 webapi 模式使用）。"""
    st = _state(request)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="body 必须是 JSON")
    psid = str(data.get("psid") or "").strip()
    psidts = str(data.get("psidts") or "").strip()
    psidcc = str(data.get("psidcc") or "").strip()
    gem_id = str(data.get("gem_id") or "").strip()
    if not psid or not psidts:
        raise HTTPException(status_code=400, detail="__Secure-1PSID 和 __Secure-1PSIDTS 都要填")

    env_path = ROOT / ".env"
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    def set_key(rows: list[str], key: str, val: str) -> list[str]:
        out: list[str] = []
        found = False
        for ln in rows:
            if ln.strip().startswith(f"{key}=") or ln.strip().startswith(f"{key} ="):
                out.append(f"{key}={val}")
                found = True
            else:
                out.append(ln)
        if not found:
            out.append(f"{key}={val}")
        return out

    lines = set_key(lines, "GEMINI_SECURE_1PSID", psid)
    lines = set_key(lines, "GEMINI_SECURE_1PSIDTS", psidts)
    if psidcc:
        lines = set_key(lines, "GEMINI_SECURE_1PSIDCC", psidcc)
    if gem_id:
        lines = set_key(lines, "GEMINI_GEM_ID", gem_id)
    env_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")

    cfg = st["cfg"]
    cfg.gemini.secure_1psid = psid
    cfg.gemini.secure_1psidts = psidts
    if psidcc:
        cfg.gemini.secure_1psidcc = psidcc
    if gem_id:
        cfg.gemini.gem_id = gem_id
    manager: GeminiClientManager = st["manager"]
    warning = ""
    account_status = "UNKNOWN"
    try:
        await manager.reconfigure(cfg.gemini)
        st_obj = getattr(manager.client, "account_status", None) if manager.client else None
        account_status = getattr(st_obj, "name", str(st_obj or "UNKNOWN"))
        if account_status == "UNAUTHENTICATED":
            warning = (
                "Cookie 已写入 .env，但 Google 仍返回未登录（UNAUTHENTICATED），"
                "请确认同时填了 __Secure-1PSIDCC 且浏览器走同一个代理节点"
            )
    except Exception as e:
        warning = f"Cookie 已写入 .env，但连接 Gemini 失败：{e}"
    return {
        "ok": True,
        "warning": warning,
        "gem_id": manager.gem_id,
        "account_status": account_status,
        "routes": manager.route_status() if hasattr(manager, "route_status") else {},
    }


@router.get("/admin/sessions")
async def admin_sessions(request: Request) -> dict[str, Any]:
    _check_auth(request, _state(request)["cfg"])
    store: SessionStore = _state(request)["store"]
    items = await store.list_sessions()
    return {
        "count": len(items),
        "sessions": [
            {
                "session_key": r.session_key,
                "cid": r.cid,
                "rid": r.rid,
                "rcid": r.rcid,
                "turn_count": r.turn_count,
                "updated_at": r.updated_at,
            }
            for r in items
        ],
    }


@router.post("/admin/sessions/{session_key}/reset")
async def admin_reset(request: Request, session_key: str) -> dict[str, Any]:
    _check_auth(request, _state(request)["cfg"])
    store: SessionStore = _state(request)["store"]
    lock = _state(request)["locks"].setdefault(session_key, asyncio.Lock())
    async with lock:
        rec = await store.get(session_key)
        rec = await store.archive_and_reset(rec, reason="manual")
    return {"ok": True, "session_key": session_key, "turn_count": rec.turn_count}


@router.get("/admin/renames")
async def admin_renames(request: Request) -> dict[str, Any]:
    _check_auth(request, _state(request)["cfg"])
    store: SessionStore = _state(request)["store"]
    tasks = await store.list_rename_tasks()
    return {
        "count": len(tasks),
        "tasks": [
            {
                "cid": t.cid,
                "session_key": t.session_key,
                "chat_name": t.chat_name,
                "target_title": t.target_title,
                "status": t.status,
                "attempts": t.attempts,
                "last_error": t.last_error,
                "created_at": t.created_at,
                "updated_at": t.updated_at,
            }
            for t in tasks
        ],
    }


@router.get("/admin/memory")
async def admin_memory(request: Request) -> dict[str, Any]:
    _check_auth(request, _state(request)["cfg"])
    mem: SharedMemory = _state(request)["memory"]
    entries = await mem.all()
    return {"count": len(entries), "entries": entries}


@router.post("/admin/memory/clear")
async def admin_memory_clear(request: Request) -> dict[str, Any]:
    _check_auth(request, _state(request)["cfg"])
    mem: SharedMemory = _state(request)["memory"]
    n = await mem.clear()
    return {"ok": True, "deleted": n}


def _approx_tokens(text: str) -> int:
    if not text:
        return 0
    # 中文近似 1 字 1 token，英文 4 字符 1 token 的粗略混合
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return cjk + max(1, other // 4)


HANDOVER_HEADER = "[接续上一段对话，仅供衔接不需复述]"
_HANDOVER_MAX_CHARS = 350
_HANDOVER_PER_TURN_CHARS = 70
_HANDOVER_RECENT_TURNS = 6


def _clip_text(text: str, limit: int) -> str:
    cleaned = " ".join((text or "").split())
    return cleaned[:limit] + "…" if len(cleaned) > limit else cleaned


def build_handover_brief(buffered: str) -> str:
    """把一次性的极简对话缓冲渲染成承接块；总长硬上限 350 字。"""
    if not buffered:
        return ""
    try:
        turns = json.loads(buffered)
    except (ValueError, TypeError):
        return ""
    if not isinstance(turns, list):
        return ""
    lines = [HANDOVER_HEADER]
    for turn in turns:
        if not isinstance(turn, dict):
            continue
        user = brief_user_text(str(turn.get("u", "")))
        reply = str(turn.get("a", "")).strip()
        if user:
            lines.append("用户：" + user)
        if reply:
            lines.append("助手：" + reply)
    brief = "\n".join(lines)
    return brief[: _HANDOVER_MAX_CHARS - 1] + "…" if len(brief) > _HANDOVER_MAX_CHARS else brief


def append_recent_turn(buffered: str, user_text: str, reply_text: str) -> str:
    """追加一轮纯净摘录，只保留最近 N 轮且保证渲染后不超过 350 字。"""
    turns: list[dict[str, str]] = []
    if buffered:
        try:
            loaded = json.loads(buffered)
            if isinstance(loaded, list):
                for turn in loaded:
                    if isinstance(turn, dict) and (cleaned := brief_user_text(str(turn.get("u", "")))):
                        turns.append(
                            {
                                "u": cleaned,
                                "a": _clip_text(str(turn.get("a", "")), _HANDOVER_PER_TURN_CHARS),
                            }
                        )
        except (ValueError, TypeError):
            turns = []
    user = _clip_text(brief_user_text(user_text), _HANDOVER_PER_TURN_CHARS)
    if user:
        turns.append({"u": user, "a": _clip_text(reply_text, _HANDOVER_PER_TURN_CHARS)})
    turns = turns[-_HANDOVER_RECENT_TURNS:]
    while turns and len(build_handover_brief(json.dumps(turns, ensure_ascii=False))) > _HANDOVER_MAX_CHARS:
        turns.pop(0)
    return json.dumps(turns, ensure_ascii=False)


def _rotation_thresholds(cfg: AppConfig, model_name: str) -> tuple[int | None, int | None]:
    """路由级阈值优先，未配置则由 SessionStore 继承全局阈值。"""
    route = cfg.gemini.model_routes.get(model_name)
    if route is None:
        return None, None
    return route.max_turns, route.max_context_tokens


def _postprocess(
    st: dict[str, Any],
    raw_text: str,
    gemini_images: list[str],
) -> str:
    cfg: AppConfig = st["cfg"]
    xml = parse_xml_tools(raw_text)
    text = xml.text

    if cfg.gemini.append_response_images and gemini_images:
        shown = gemini_images[: max(1, cfg.gemini.max_response_images)]
        for u in shown:
            text = (text + "\n" if text else "") + f"![image]({u})"

    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text.strip()


async def _apply_memory_and_hooks(st: dict[str, Any], raw_text: str, session_key: str) -> None:
    cfg: AppConfig = st["cfg"]
    xml = parse_xml_tools(raw_text)
    mem: SharedMemory = st["memory"]
    if cfg.xml.save_memory:
        for h in xml.by_tag("save_memory"):
            await mem.add(h.content, source_session=session_key)
    if cfg.xml.delete_memory:
        for h in xml.by_tag("delete_memory"):
            await mem.delete(h.content)
    hooks: WebhookDispatcher = st["webhooks"]
    await hooks.dispatch(xml, session_key)


def _error_response(status: int, detail: Any) -> JSONResponse:
    if isinstance(detail, dict):
        message = detail.get("message", "Gemini unavailable")
        code = detail.get("code", "browser_unavailable")
    else:
        message, code = str(detail), "upstream_error"
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": "upstream_error", "code": code}},
    )


@asynccontextmanager
async def _request_lock(lock: asyncio.Lock, timeout: float):
    started = time.monotonic()
    try:
        await asyncio.wait_for(lock.acquire(), timeout=max(0.001, timeout))
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail={"message": "Gemini queue timeout", "code": "browser_queue_timeout"},
        ) from exc
    try:
        yield time.monotonic() - started
    finally:
        lock.release()


def _extract_chat_name(headers: dict[str, str]) -> str:
    """从可选 X-Chat-Name 请求头提取用于闲时改名的会话标题前缀。"""
    lowered = {k.lower(): v for k, v in headers.items()}
    raw_header = lowered.get("x-chat-name", "")
    if raw_header:
        decoded = sanitize_chat_name(unquote(raw_header))
        if decoded:
            return decoded
    return ""


def _last_user_image_count(body: ChatCompletionRequest) -> int:
    last = last_user_message(body.messages)
    if last is None or not isinstance(last.content, list):
        return 0
    return sum(
        1
        for p in last.content
        if (p.get("type") if isinstance(p, dict) else getattr(p, "type", "")) == "image_url"
    )


@router.post("/v1/chat/completions")
async def chat_completions(request: Request, body: ChatCompletionRequest, response: Response):
    cfg: AppConfig = _state(request)["cfg"]
    _check_auth(request, cfg)
    st = _state(request)
    debouncer: Debouncer = st["debouncer"]

    headers = {k: v for k, v in request.headers.items()}
    session_key, source = resolve_session_key(
        headers=headers,
        user_field=body.user,
        messages=body.messages,
        header_names=cfg.session.header_names,
    )
    if source in ("fingerprint", "fallback") and body.model in cfg.gemini.model_routes:
        session_key = f"{body.model}:{session_key}"

    last = last_user_message(body.messages)
    if last is None:
        raise HTTPException(status_code=400, detail="messages 里没有 user 消息")

    expected_images = _last_user_image_count(body)
    user_text, _ = extract_session_tag(last.text_content())
    user_text = strip_image_metadata_noise(user_text)
    user_text = user_text.strip() or ("请看图片" if expected_images else "（空消息）")
    chat_name = _extract_chat_name(headers)

    if debouncer.applies(session_key):
        req = await debouncer.submit(session_key, user_text, len(await _count_images(body)))
        req = await debouncer.wait(req, timeout=cfg.debounce.max_sec + 5)
        if req.skipped:
            return _empty_completion(body.model, session_key)
        user_text = req.combined_text or user_text

    # 流式与非流式在上游错误时使用相同的 OpenAI 错误结构。
    st["active_requests"] = int(st.get("active_requests", 0)) + 1
    st["last_activity_at"] = time.monotonic()
    try:
        resp = await _complete_locked(
            st,
            body,
            session_key,
            user_text,
            expected_images=expected_images,
            chat_name=chat_name,
        )
    except HTTPException as e:
        if isinstance(e.detail, dict) and str(e.detail.get("code", "")).startswith("browser_"):
            return _error_response(e.status_code, e.detail)
        if not body.stream:
            raise
        return _error_response(e.status_code, e.detail or "error")
    finally:
        st["active_requests"] = max(0, int(st.get("active_requests", 1)) - 1)
        st["last_activity_at"] = time.monotonic()

    conversation_headers = {"X-Gemini-Conversation-Id": resp.proxy_cid} if resp.proxy_cid else {}
    if not body.stream:
        response.headers.update(conversation_headers)
        return resp

    # 流式：先拿全量并完成 XML 剥离，再按 SSE 分片发送
    async def gen() -> AsyncGenerator[bytes, None]:
        chunk_id = resp.id
        first = ChatCompletionChunk(
            id=chunk_id,
            model=body.model,
            choices=[ChunkChoice(delta=ChunkDelta(role="assistant", content=""))],
        )
        yield f"data: {first.model_dump_json()}\n\n".encode()
        text = resp.choices[0].message.content
        step = 80
        for i in range(0, len(text), step):
            piece = text[i : i + step]
            chunk = ChatCompletionChunk(
                id=chunk_id,
                model=body.model,
                choices=[ChunkChoice(delta=ChunkDelta(content=piece))],
            )
            yield f"data: {chunk.model_dump_json()}\n\n".encode()
            await asyncio.sleep(0.01)
        done = ChatCompletionChunk(
            id=chunk_id,
            model=body.model,
            choices=[ChunkChoice(delta=ChunkDelta(), finish_reason=resp.choices[0].finish_reason)],
            usage=resp.usage,
        )
        yield f"data: {done.model_dump_json()}\n\n".encode()
        yield b"data: [DONE]\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", **conversation_headers},
    )


async def _count_images(body: ChatCompletionRequest) -> list[int]:
    n = 0
    for m in body.messages:
        if m.role == "user" and isinstance(m.content, list):
            n += sum(1 for p in m.content if getattr(p, "type", "") == "image_url")
    return [n]


def _empty_completion(model: str, session_key: str) -> ChatCompletionResponse:
    return ChatCompletionResponse(
        model=model,
        choices=[Choice(message=ChoiceMessage(content=""), finish_reason="stop")],
        proxy_session=session_key,
    )


async def _complete_locked(
    st: dict[str, Any],
    body: ChatCompletionRequest,
    session_key: str,
    user_text: str,
    *,
    expected_images: int = 0,
    chat_name: str = "",
) -> ChatCompletionResponse:
    cfg: AppConfig = st["cfg"]
    store: SessionStore = st["store"]
    manager: GeminiClientManager = st["manager"]
    memory: SharedMemory = st["memory"]
    fallback: OfficialFallback = st["fallback"]
    lock = st["locks"].setdefault(session_key, asyncio.Lock())
    images = []
    try:
        async with _request_lock(lock, cfg.gemini.lock_timeout):
            rec = await store.get(session_key)
            if rec.has_web_session:
                max_turns, max_context_tokens = _rotation_thresholds(cfg, body.model)
                reason = store.rotation_reason(
                    rec, max_turns=max_turns, max_context_tokens=max_context_tokens
                )
                if reason:
                    rec = await store.archive_and_reset(rec, reason=reason)
                    logger.info("保护性轮转 session=%s reason=%s", session_key, reason)

            is_new = not rec.has_web_session
            # 新对话首轮只读取承接缓冲；必须等发送成功后才落库覆盖，
            # 否则首轮失败会永久丢失衔接上下文。
            handover = ""
            if is_new and rec.recent_turns_json:
                handover = build_handover_brief(rec.recent_turns_json)

            resolve_route_fn = getattr(manager, "resolve_route", None)
            if callable(resolve_route_fn):
                route_gem, persona_prompt, _ = resolve_route_fn(body.model)
            else:
                route_gem, persona_prompt = manager.gem, ""

            def make_prompt(fresh: bool, handover_text: str) -> str:
                built = build_prompt(
                    user_text=user_text,
                    is_new_session=fresh,
                    shared_memory=memory if cfg.gemini.inject_shared_memory else None,
                    system_text=first_system_text(body.messages),
                    inject_system=cfg.gemini.inject_system_on_new,
                    gem_bound=route_gem is not None,
                    inject_memory=cfg.gemini.inject_shared_memory,
                    system_max_chars=cfg.gemini.system_max_chars,
                    persona_prompt=persona_prompt,
                )
                return "\n\n".join(part for part in (handover_text, built) if part)

            prompt = make_prompt(is_new, handover)
            images = await materialize_images(body.messages)
            if expected_images > 0 and not images:
                raise HTTPException(status_code=400, detail="Image input could not be decoded")

            missing_rebuilt = False
            chat = None
            try:
                while True:
                    chat_options: dict[str, Any] = {}
                    if cfg.gemini.backend == "browser":
                        chat_options["session_key"] = session_key
                    try:
                        chat = await manager.start_chat(
                            model_name=body.model,
                            cid=rec.cid or "",
                            rid=rec.rid or "",
                            rcid=rec.rcid or "",
                            **chat_options,
                        )
                        output = await asyncio.wait_for(
                            chat.send_message(prompt, files=[str(i.path) for i in images] or None),
                            timeout=cfg.gemini.request_timeout,
                        )
                    except BrowserConversationMissingError as error:
                        if (
                            not cfg.gemini.rebind_missing_conversation
                            or missing_rebuilt
                            or not rec.cid
                            or error.session_key != session_key
                            or normalize_browser_conversation_url(rec.cid) != error.url
                            or not await store.prepare_missing_browser_rebind(rec, error.url)
                        ):
                            raise HTTPException(
                                status_code=503,
                                detail={
                                    "message": "Gemini conversation missing; reset the session or start a new one",
                                    "code": "browser_conversation_missing",
                                },
                            )
                        missing_rebuilt = True
                        is_new = True
                        handover = build_handover_brief(rec.recent_turns_json)
                        prompt = make_prompt(is_new, handover)
                        continue
                    prompt = getattr(output, "sent_prompt", prompt)
                    raw = (getattr(output, "text", "") or "").strip()
                    gurls = [getattr(img, "url", "") for img in getattr(output, "images", None) or []]
                    break
            except BrowserReplyMissingError:
                raise HTTPException(
                    status_code=504,
                    detail={
                        "message": "Gemini conversation did not answer the confirmed turn after reload",
                        "code": "browser_conversation_unanswered",
                    },
                )
            except (BrowserInputError, BrowserSendUncertainError):
                raise HTTPException(status_code=502, detail="Gemini send failed")
            except asyncio.TimeoutError:
                raise HTTPException(status_code=504, detail="Gemini upstream timeout")
            except HTTPException:
                raise
            except BrowserRebindCooldownError:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "message": "Gemini conversation recovery is temporarily rate limited",
                        "code": "browser_rebind_cooldown",
                    },
                )
            except BrowserConnectionError:
                raise HTTPException(
                    status_code=503,
                    detail={"message": "Chrome CDP connection unavailable", "code": "browser_disconnected"},
                )
            except BrowserBusyError:
                raise HTTPException(
                    status_code=503,
                    detail={"message": "Previous Gemini request is unresolved", "code": "browser_busy"},
                )
            except BrowserLimitError as error:
                raise HTTPException(
                    status_code=429,
                    detail={"message": "Gemini browser limit reached", "code": error.code},
                )
            except Exception as error:
                if fallback.should_take_over(error, empty=False):
                    data = await fallback.complete(body)
                    raw = data["choices"][0]["message"]["content"]
                    gurls = []
                    chat = None
                elif manager.is_auth_error(error):
                    raise HTTPException(status_code=502, detail=f"Gemini 鉴权失败：{error}")
                else:
                    logger.exception("Gemini 调用失败")
                    raise HTTPException(status_code=502, detail=f"Gemini 调用失败：{error}")

            if chat is not None:
                rec.cid = str(getattr(chat, "cid", "") or "")
                rec.rid = str(getattr(chat, "rid", "") or "")
                rec.rcid = str(getattr(chat, "rcid", "") or "")

            await _apply_memory_and_hooks(st, raw, session_key)
            text = _postprocess(st, raw, [u for u in gurls if u])

            prompt_tokens = _approx_tokens(prompt)
            rec.turn_count += 1
            rec.est_tokens += prompt_tokens + _approx_tokens(text)
            recent_base = "" if is_new else rec.recent_turns_json
            rec.recent_turns_json = append_recent_turn(recent_base, user_text, text)
            rec.last_model = body.model
            rec.last_prompt_hash = prompt_hash(prompt)
            if chat_name:
                rec.chat_name = chat_name
            await store.save(rec)

            effective_chat_name = chat_name or rec.chat_name
            if effective_chat_name and rec.cid and cfg.session.idle_rename.enabled:
                try:
                    await store.enqueue_rename(rec.cid, session_key, effective_chat_name)
                except Exception:
                    logger.warning("登记闲时改名任务失败 session=%s cid=%s", session_key, rec.cid, exc_info=True)

            if not text.strip() and fallback.should_take_over(None, empty=True):
                data = await fallback.complete(body)
                text = data["choices"][0]["message"]["content"]

            usage = Usage(
                prompt_tokens=prompt_tokens,
                completion_tokens=_approx_tokens(text),
                total_tokens=prompt_tokens + _approx_tokens(text),
            )
            canonical_cid = normalize_browser_conversation_url(rec.cid)
            epoch = prompt_hash(canonical_cid) if canonical_cid else None
            return ChatCompletionResponse(
                model=body.model,
                choices=[Choice(message=ChoiceMessage(content=text), finish_reason="stop")],
                usage=usage,
                proxy_session=session_key,
                proxy_turn=rec.turn_count,
                proxy_cid=epoch,
            )
    except HTTPException:
        raise
    except TimeoutError:
        raise HTTPException(status_code=504, detail="session lock timeout")
    finally:
        cleanup_images(images)
