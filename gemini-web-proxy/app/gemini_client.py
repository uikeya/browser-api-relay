"""GeminiClientManager：异步单例，绑定 GEM-ID，Cookies 保活与持久化。"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from gemini_webapi import GeminiClient, Gem
from gemini_webapi.exceptions import AuthError, GeminiError

from .config import GeminiConfig

logger = logging.getLogger("gemini_web_proxy.client")


def _patch_curl_cffi_proxy_redirects() -> None:
    """修复 curl_cffi>=0.16 + 本机代理(127.0.0.1) 与 gemini_webapi CurlFollow.SAFE 冲突。

    gemini_webapi 硬编码了 allow_redirects=CurlFollow.SAFE，当通过本机代理
    (如 http://127.0.0.1:7890) 遇到 Google 302 重定向时，curl_cffi 会把本机代理 IP
    误判为 SSRF 重定向而拒绝。有代理时自动放宽为 CurlFollow.ALL。
    """
    try:
        from curl_cffi.const import CurlFollow
        from curl_cffi.requests import AsyncSession

        if getattr(AsyncSession.__init__, "_gwp_ssrf_patched", False):
            return
        orig_init = AsyncSession.__init__

        def _wrapped_init(self, *args, **kwargs):
            if kwargs.get("proxy") and kwargs.get("allow_redirects") in (
                CurlFollow.SAFE,
                "safe",
            ):
                kwargs["allow_redirects"] = CurlFollow.ALL
            return orig_init(self, *args, **kwargs)

        _wrapped_init._gwp_ssrf_patched = True  # type: ignore[attr-defined]
        AsyncSession.__init__ = _wrapped_init  # type: ignore[method-assign]
    except Exception as e:
        logger.debug("跳过 curl_cffi 代理重定向补丁：%s", e)


def _patch_gemini_auth_redirect_guard() -> None:
    """防止 Cookie 失效重定向到 Google 登录页(boq_identityfrontendauthuiserver)时触发 gemini_webapi 死锁。"""
    try:
        import sys

        gat_mod = sys.modules.get("gemini_webapi.utils.get_access_token")
        if gat_mod is None:
            return
        orig_extract = getattr(gat_mod, "_extract_payload", None)
        if orig_extract is None or getattr(orig_extract, "_gwp_auth_guarded", False):
            return

        def _guarded_extract(response):
            url = str(getattr(response, "url", "") or "")
            if "accounts.google.com" in url:
                return None
            res = orig_extract(response)
            if res is not None:
                bl = str(res[1] or "")
                if "identityfrontendauthuiserver" in bl:
                    return None
            return res

        _guarded_extract._gwp_auth_guarded = True  # type: ignore[attr-defined]
        gat_mod._extract_payload = _guarded_extract
    except Exception as e:
        logger.debug("跳过登录页重定向保护补丁：%s", e)


_patch_curl_cffi_proxy_redirects()
_patch_gemini_auth_redirect_guard()


class GeminiClientManager:
    """持有唯一 GeminiClient；解析 Gem；落盘最新 Cookies。"""

    def __init__(self, cfg: GeminiConfig) -> None:
        self.cfg = cfg
        self.client: GeminiClient | None = None
        self.gem: Gem | str | None = None
        self.route_gems: dict[str, Gem | str | None] = {}
        self.route_prompts: dict[str, str] = {}
        self._init_lock = asyncio.Lock()
        self._persist_task: asyncio.Task | None = None
        self._closed = False
        self._load_route_prompts()

    @property
    def gem_id(self) -> str:
        """★ GEM-ID 统一出口：配置 / 环境变量已在 load_config 时合并。"""
        return (self.cfg.gem_id or "").strip()

    def _client_is_alive(self) -> bool:
        if self.client is None:
            return False
        running = getattr(self.client, "running", None)
        if running is not None and not running:
            return False
        return True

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
            else:
                logger.warning("路由 %s 的人设文件不存在：%s", name, p)

    async def start(self) -> GeminiClient:
        async with self._init_lock:
            if self._client_is_alive():
                assert self.client is not None
                return self.client
            self.client = await self._create_client()
            await self._resolve_gem()
            self._apply_cookies(self.client)
            if self.cfg.persist_cookies and (
                self._persist_task is None or self._persist_task.done()
            ):
                self._persist_task = asyncio.create_task(self._cookie_persist_loop())
            return self.client

    async def _create_client(self) -> GeminiClient:
        psid, psidts, psidcc = self._load_credentials()
        if not psid and self.cfg.auto_browser_cookies:
            psid, psidts, psidcc = await self._browser_cookies()
        if not psid:
            raise AuthError(
                "缺少 __Secure-1PSID。请在 .env / config.yaml / data/cookies.json 填写网页版 Cookies。"
            )
        client = GeminiClient(
            secure_1psid=psid,
            secure_1psidts=psidts or None,
            proxy=self.cfg.proxy,
        )
        if psidcc:
            client._cookies.set("__Secure-1PSIDCC", psidcc, domain=".google.com", secure=True)
        init = self.cfg.init
        await asyncio.wait_for(
            client.init(
                timeout=init.timeout,
                auto_close=init.auto_close,
                close_delay=init.close_delay,
                auto_refresh=init.auto_refresh,
                refresh_interval=init.refresh_interval,
                impersonate=init.impersonate,  # type: ignore[arg-type]
            ),
            timeout=min(float(init.timeout), 35.0),
        )
        logger.info(
            "GeminiClient 初始化完成（status=%s, gem_id=%r）",
            getattr(getattr(client, "account_status", None), "name", "UNKNOWN"),
            self.gem_id or "<未绑定>",
        )
        return client

    def _load_credentials(self) -> tuple[str, str, str]:
        psid = (self.cfg.secure_1psid or "").strip()
        psidts = (self.cfg.secure_1psidts or "").strip()
        psidcc = (self.cfg.secure_1psidcc or "").strip()
        if psid:
            return psid, psidts, psidcc
        # 从 cookies.json 恢复
        path = Path(self.cfg.cookie_file)
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                psid = str(data.get("__Secure-1PSID") or "").strip()
                psidts = str(data.get("__Secure-1PSIDTS") or "").strip()
                psidcc = str(data.get("__Secure-1PSIDCC") or "").strip()
                if psid:
                    logger.info("从 %s 恢复 Cookies", path)
                    return psid, psidts, psidcc
            except Exception as e:
                logger.warning("读取 cookies.json 失败：%s", e)
        return "", "", ""

    async def _browser_cookies(self) -> tuple[str, str, str]:
        try:
            import browser_cookie3  # type: ignore

            cj = browser_cookie3.load(domain_name=".google.com")
            psid = psidts = psidcc = ""
            for c in cj:
                if c.name == "__Secure-1PSID":
                    psid = c.value or ""
                elif c.name == "__Secure-1PSIDTS":
                    psidts = c.value or ""
                elif c.name == "__Secure-1PSIDCC":
                    psidcc = c.value or ""
            return psid, psidts, psidcc
        except Exception as e:
            logger.warning("browser-cookie3 读取失败：%s", e)
            return "", "", ""

    async def _resolve_gem(self) -> None:
        """★ 绑定网页端 Gem（全局默认 + 多场景路由）。gem_id 优先，其次按名字找。"""
        if self.client is None:
            return
        self.route_gems = {}
        need_fetch = False

        gid = self.gem_id
        if gid:
            self.gem = gid
            logger.info("已绑定默认 GEM-ID：%s", gid)
        elif (self.cfg.gem_name or "").strip():
            need_fetch = True
        else:
            self.gem = None

        for model_name, route in self.cfg.model_routes.items():
            rgid = (route.gem_id or "").strip()
            if rgid:
                self.route_gems[model_name] = rgid
                logger.info("路由 %s 已绑定 GEM-ID：%s", model_name, rgid)
            elif (route.gem_name or "").strip():
                need_fetch = True

        if not need_fetch:
            return

        try:
            await self.client.fetch_gems(include_hidden=False)
        except Exception as e:
            logger.warning("fetch_gems 失败，按名称绑定 Gem 跳过：%s", e)
            return

        if not gid and (self.cfg.gem_name or "").strip():
            name = self.cfg.gem_name.strip()
            found = self.client.gems.get(name=name)
            if found is not None:
                self.gem = found
                logger.info("按名字绑定默认 Gem：%s (%s)", name, getattr(found, "id", "?"))
            else:
                self.gem = None
                logger.warning("没找到名为 %r 的 Gem，将不使用默认 Gem 运行", name)

        for model_name, route in self.cfg.model_routes.items():
            if model_name in self.route_gems:
                continue
            rname = (route.gem_name or "").strip()
            if not rname:
                continue
            found = self.client.gems.get(name=rname)
            if found is not None:
                self.route_gems[model_name] = found
                logger.info("路由 %s 按名字绑定 Gem：%s (%s)", model_name, rname, getattr(found, "id", "?"))
            else:
                logger.warning("路由 %s 没找到名为 %r 的 Gem，将回退本地人设文件（如有）", model_name, rname)

    def _apply_cookies(self, client: GeminiClient) -> None:
        if not self.cfg.persist_cookies:
            return
        Path(self.cfg.cookie_file).parent.mkdir(parents=True, exist_ok=True)
        self._dump_cookies(client)

    def _dump_cookies(self, client: GeminiClient) -> None:
        try:
            jar = client.cookies.get_dict()
            payload = {
                "__Secure-1PSID": jar.get("__Secure-1PSID") or self.cfg.secure_1psid or "",
                "__Secure-1PSIDTS": jar.get("__Secure-1PSIDTS") or self.cfg.secure_1psidts or "",
                "__Secure-1PSIDCC": jar.get("__Secure-1PSIDCC") or self.cfg.secure_1psidcc or "",
            }
            if not payload["__Secure-1PSID"]:
                return
            Path(self.cfg.cookie_file).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as e:
            logger.debug("写 cookies.json 失败：%s", e)

    async def _cookie_persist_loop(self) -> None:
        interval = max(60.0, float(self.cfg.init.refresh_interval))
        while not self._closed and self.client is not None:
            await asyncio.sleep(interval)
            if self._closed or self.client is None:
                break
            self._dump_cookies(self.client)
            logger.debug("Cookies 已持久化")

    def persist_now(self) -> None:
        if self.client is not None:
            self._dump_cookies(self.client)

    async def reconfigure(self, cfg: GeminiConfig) -> None:
        """换 Cookies / GEM-ID 后热重启客户端（供 /setup/cookies 用）。"""
        await self.close()
        self._closed = False
        self._persist_task = None
        self.cfg = cfg
        self.gem = None
        self.route_gems = {}
        self._load_route_prompts()
        await self.start()

    def resolve_route(self, model_name: str | None) -> tuple[Gem | str | None, str, str | None]:
        """按请求 model 名解析 (gem, 本地人设正文, 上游模型名)。

        优先级：该路由的 Gem > 该路由的本地 prompt_file > 全局默认 Gem。
        """
        m = (model_name or "").strip()
        route = self.cfg.model_routes.get(m)
        if route is not None:
            rgem = self.route_gems.get(m) or (route.gem_id or "").strip() or None
            upstream = (route.model or "").strip() or None
            if rgem is not None:
                return rgem, "", upstream
            prompt_text = self.route_prompts.get(m, "")
            return None, prompt_text, upstream
        return self.gem, "", None

    def route_status(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for name, route in self.cfg.model_routes.items():
            rgem = self.route_gems.get(name) or (route.gem_id or "").strip() or None
            out[name] = {
                "gem_id": (route.gem_id or "").strip(),
                "gem_bound": rgem is not None,
                "prompt_file_loaded": bool(self.route_prompts.get(name)),
            }
        return out

    async def start_chat(self, model_name: str | None = None, **kwargs: Any):
        """新建 ChatSession，自动按模型路由带上 Gem / 模型，并在 auto_close 后自动重连。"""
        if not self._client_is_alive():
            self.client = None
            self.client = await self.start()
        assert self.client is not None
        rgem, _, upstream_model = self.resolve_route(model_name)
        kwargs.setdefault("gem", rgem)
        default_model = upstream_model or (
            self.cfg.model if self.cfg.model != "unspecified" else None
        )
        kwargs.setdefault("model", default_model)
        return self.client.start_chat(**kwargs)

    async def close(self) -> None:
        self._closed = True
        if self._persist_task:
            self._persist_task.cancel()
        self.persist_now()
        if self.client is not None:
            try:
                await self.client.close()
            except Exception as e:
                logger.debug("close GeminiClient：%s", e)
        self.client = None

    @staticmethod
    def is_auth_error(e: BaseException) -> bool:
        if isinstance(e, AuthError):
            return True
        text = str(e)
        return "cookie" in text.lower() or "auth" in text.lower() or "1PSID" in text
