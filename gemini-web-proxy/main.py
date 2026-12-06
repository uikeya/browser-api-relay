"""独立入口：python main.py 或 uvicorn main:app。

"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path
import time
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router
from app.browser_client import BrowserGeminiManager
from app.config import load_config
from app.debouncer import Debouncer
from app.gemini_client import GeminiClientManager
from app.official_fallback import OfficialFallback
from app.session_store import SessionStore
from app.shared_memory import SharedMemory
from app.webhooks import WebhookDispatcher
from app.logging_setup import setup_logging


def is_in_allowed_hours(hour: int, allowed_hours: list[list[int]]) -> bool:
    if not allowed_hours:
        return True
    h = int(hour) % 24
    for window in allowed_hours:
        if not isinstance(window, (list, tuple)) or len(window) != 2:
            continue
        start, end = int(window[0]), int(window[1])
        if start == end:
            return True
        if start < end and start <= h < end:
            return True
        if start > end and (h >= start or h < end):
            return True
    return False


def is_idle_for_rename(
    svc: dict[str, Any],
    *,
    now_mono: float | None = None,
    now_hour: int | None = None,
) -> bool:
    cfg = svc["cfg"]
    idle_cfg = cfg.session.idle_rename
    if not idle_cfg.enabled:
        return False
    if int(svc.get("active_requests", 0)) > 0:
        return False
    now = time.monotonic() if now_mono is None else now_mono
    last_active = float(svc.get("last_activity_at", 0.0))
    if now - last_active < float(idle_cfg.quiet_sec):
        return False
    hour = datetime.now().hour if now_hour is None else now_hour
    if not is_in_allowed_hours(hour, idle_cfg.allowed_hours):
        return False
    manager = svc.get("manager")
    is_idle_fn = getattr(manager, "is_idle", None)
    if callable(is_idle_fn) and not is_idle_fn():
        return False
    return True


async def run_idle_rename_once(
    svc: dict[str, Any],
    *,
    now_mono: float | None = None,
    now_ts: float | None = None,
    now_hour: int | None = None,
) -> str:
    cfg = svc["cfg"]
    idle_cfg = cfg.session.idle_rename
    if not idle_cfg.enabled:
        return "disabled"
    if not is_idle_for_rename(svc, now_mono=now_mono, now_hour=now_hour):
        return "busy"
    manager = svc.get("manager")
    rename_fn = getattr(manager, "rename_conversation", None)
    if not callable(rename_fn):
        return "unsupported"
    store: SessionStore = svc["store"]
    task = await store.next_pending_rename(
        now=now_ts,
        max_attempts=idle_cfg.max_attempts,
        retry_backoff_sec=idle_cfg.retry_backoff_sec,
    )
    if task is None:
        return "empty"
    logger = svc.get("logger")
    try:
        renamed = await rename_fn(task.cid, task.target_title)
    except Exception as exc:
        await store.mark_rename_failed(task.cid, str(exc), max_attempts=idle_cfg.max_attempts)
        if logger:
            logger.warning(
                "闲时改名失败（第 %d/%d 次）cid=%s title=%r err=%s",
                task.attempts + 1,
                idle_cfg.max_attempts,
                task.cid,
                task.target_title,
                exc,
            )
        return "failed"
    if not renamed:
        return "deferred"
    await store.mark_rename_done(task.cid)
    if logger:
        logger.info("闲时改名完成 cid=%s title=%r", task.cid, task.target_title)
    return "renamed"


async def _idle_rename_loop(svc: dict[str, Any]) -> None:
    next_maintenance = 0.0
    while True:
        interval = min(60.0, max(1.0, float(svc["cfg"].session.idle_rename.check_interval_sec)))
        await asyncio.sleep(interval)
        try:
            manager = svc["manager"]
            now = time.monotonic()
            if now >= next_maintenance and isinstance(manager, BrowserGeminiManager):
                next_maintenance = now + 60
                await manager.maintain(lambda: not svc["active_requests"] and time.monotonic() - svc["last_activity_at"] >= 60)
            await run_idle_rename_once(svc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger = svc.get("logger")
            if logger:
                logger.exception("闲时改名后台巡检异常")


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = load_config()
    logger = setup_logging(cfg.logging)
    Path("data").mkdir(exist_ok=True)
    manager = (
        BrowserGeminiManager(cfg.gemini)
        if cfg.gemini.backend == "browser"
        else GeminiClientManager(cfg.gemini)
    )
    store = SessionStore(
        cfg.session.store,
        max_turns=cfg.session.max_turns,
        max_context_tokens=cfg.session.max_context_tokens,
    )
    memory = SharedMemory(cfg.memory.file, cfg.memory.max_entries, cfg.memory.dedup)
    debouncer = Debouncer(cfg.debounce)
    webhooks = WebhookDispatcher(cfg)
    fallback = OfficialFallback(cfg.fallback)
    app.state.svc = {
        "cfg": cfg,
        "manager": manager,
        "store": store,
        "memory": memory,
        "debouncer": debouncer,
        "webhooks": webhooks,
        "fallback": fallback,
        "locks": {},
        "logger": logger,
        "active_requests": 0,
        "last_activity_at": time.monotonic(),
    }
    # 后台预连接，失败不挡启动（首个请求再试）
    try:
        await manager.start()
    except Exception as e:
        logger.warning("启动时 Gemini 初始化失败（请求时会重试）：%s", e)
    idle_task = asyncio.create_task(_idle_rename_loop(app.state.svc))
    logger.info(
        "gemini-web-proxy 已启动 http://%s:%s  GEM-ID=%r  models=%s",
        cfg.server.host,
        cfg.server.port,
        manager.gem_id or "",
        cfg.server.models,
    )
    try:
        yield
    finally:
        idle_task.cancel()
        with suppress(asyncio.CancelledError):
            await idle_task
        await debouncer.close()
        await webhooks.close()
        await manager.close()
        store.close()
        logger.info("gemini-web-proxy 已关闭")


def create_app() -> FastAPI:
    app = FastAPI(title="gemini-web-proxy", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(router)
    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    cfg = load_config()
    uvicorn.run(
        "main:app",
        host=cfg.server.host,
        port=cfg.server.port,
        reload=False,
        log_level=cfg.logging.level.lower(),
    )
