"""配置加载：config.yaml + .env + 环境变量覆盖。

GEM-ID / Cookies 优先级：环境变量 > config.yaml > cookies.json > 浏览器自动读取。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8102
    models: list[str] = Field(default_factory=lambda: ["gemini-web-pro"])
    api_keys: list[str] = Field(default_factory=list)


class GeminiInitConfig(BaseModel):
    timeout: float = 450
    auto_close: bool = False
    close_delay: float = 300
    auto_refresh: bool = True
    refresh_interval: float = 600
    impersonate: str = "chrome145"


class ModelRouteConfig(BaseModel):
    """按 OpenAI model 名称路由到不同 Gem 或本地提示词文件。"""

    gem_id: str = ""
    gem_name: str = ""
    prompt_file: str = ""
    model: str = ""
    browser_model: Literal["hydrogen", "neon"] = "hydrogen"
    browser_thinking: Literal["", "low", "medium"] = ""
    browser_skill: str = ""
    skill_inject_mode: Literal["every_turn", "first_turn"] = "every_turn"
    # 保护性轮转阈值：None=继承 session 全局配置；0=禁用该项
    max_turns: int | None = None
    max_context_tokens: int | None = None


class GeminiConfig(BaseModel):
    # ★ 后端模式：browser（推荐，CDP 接管本机真实 Chrome）或 webapi（Cookie 协议）
    backend: Literal["webapi", "browser"] = "webapi"
    cdp_url: str = "http://127.0.0.1:9222"
    browser_tab_limit: int = Field(default=6, ge=1)
    browser_idle_refresh_sec: int = Field(default=1800, ge=0)
    browser_idle_restart_sec: int = Field(default=28800, ge=0)
    rebind_missing_conversation: bool = False
    # ★ GEM-ID：网页端 Gem 的唯一标识，填在 config.yaml 或环境变量 GEMINI_GEM_ID
    gem_id: str = ""
    gem_name: str = ""
    # ★ 多场景路由：按请求里的 model 名映射不同 Gem ID / 本地人设文件
    model_routes: dict[str, ModelRouteConfig] = Field(default_factory=dict)
    secure_1psid: str = ""
    secure_1psidts: str = ""
    secure_1psidcc: str = ""
    auto_browser_cookies: bool = False
    persist_cookies: bool = True
    cookie_file: str = "data/cookies.json"
    model: str = "unspecified"
    proxy: str | None = None
    init: GeminiInitConfig = Field(default_factory=GeminiInitConfig)
    inject_system_on_new: Literal["auto", "always", "never"] = "auto"
    system_max_chars: int = 4000
    inject_shared_memory: bool = True
    append_response_images: bool = True
    max_response_images: int = 4
    lock_timeout: float = 120
    request_timeout: float = 180


class IdleRenameConfig(BaseModel):
    """闲时自动给 Gemini 网页对话窗口改名（格式：群名/私聊名 + 编号）。"""

    enabled: bool = True
    # 连续无任何对话请求多少秒视为闲时（默认 180 秒 = 3 分钟）
    quiet_sec: float = Field(default=180.0, ge=0.0)
    # 后台巡检间隔（秒）
    check_interval_sec: float = Field(default=60.0, ge=1.0)
    # 单个对话改名失败后的最大重试次数与退避秒数
    max_attempts: int = Field(default=5, ge=1)
    retry_backoff_sec: float = Field(default=300.0, ge=0.0)
    # 可选时段限制（24 小时制 [start, end) 区间列表，如 [[0, 8], [23, 24]]；空列表 = 全天满足静默即算闲时）
    allowed_hours: list[list[int]] = Field(default_factory=list)


class SessionConfig(BaseModel):
    store: str = "data/sessions.sqlite"
    max_turns: int = 50
    # 估算上下文水位：累计 prompt_tokens + completion_tokens 达到后保护性重启；0=禁用
    max_context_tokens: int = 360000
    idle_rename: IdleRenameConfig = Field(default_factory=IdleRenameConfig)
    header_names: list[str] = Field(
        default_factory=lambda: [
            "x-session-key",
            "x-opencode-session",
            "x-session-id",
        ]
    )


class MemoryConfig(BaseModel):
    file: str = "data/shared_memory.json"
    max_entries: int = 200
    dedup: bool = True


class DrawXmlConfig(BaseModel):
    strip: bool = True
    webhook: str = ""


class XmlConfig(BaseModel):
    save_memory: bool = True
    delete_memory: bool = True
    draw: DrawXmlConfig = Field(default_factory=DrawXmlConfig)


class WebhookConfig(BaseModel):
    extra: dict[str, Any] = Field(default_factory=dict)
    timeout_sec: float = 10
    fire_and_forget: bool = True


class DebounceConfig(BaseModel):
    enabled: bool = False
    wait_sec: float = 2.5
    max_sec: float = 8
    prefixes: list[str] = Field(default_factory=lambda: ["group:"])
    earlier_policy: Literal["empty", "wait"] = "empty"
    joiner: str = "\n---\n"


class FallbackConfig(BaseModel):
    enabled: bool = False
    base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    api_key: str = ""
    model: str = "gemini-2.5-flash"
    on_auth_error: bool = True
    on_empty: bool = False


class LoggingConfig(BaseModel):
    level: str = "INFO"
    file: str = "data/proxy.log"


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    gemini: GeminiConfig = Field(default_factory=GeminiConfig)
    session: SessionConfig = Field(default_factory=SessionConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    debounce: DebounceConfig = Field(default_factory=DebounceConfig)
    xml: XmlConfig = Field(default_factory=XmlConfig)
    webhook: WebhookConfig = Field(default_factory=WebhookConfig)
    fallback: FallbackConfig = Field(default_factory=FallbackConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    def resolve_paths(self) -> None:
        """把相对路径锚定到项目根目录。"""
        for obj in (self.gemini, self.session, self.memory, self.logging):
            for field_name in ("cookie_file", "store", "file"):
                raw = getattr(obj, field_name, None)
                if not raw:
                    continue
                p = Path(raw)
                if not p.is_absolute():
                    setattr(obj, field_name, str(ROOT / p))
        for route in self.gemini.model_routes.values():
            if route.prompt_file:
                p = Path(route.prompt_file)
                if not p.is_absolute():
                    route.prompt_file = str((ROOT / p).resolve())


def _deep_update(base: dict, override: dict) -> dict:
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_update(base[k], v)
        else:
            base[k] = v
    return base


def _apply_env(cfg: AppConfig) -> None:
    g = cfg.gemini
    g.secure_1psid = os.getenv("GEMINI_SECURE_1PSID", "").strip() or g.secure_1psid
    g.secure_1psidts = os.getenv("GEMINI_SECURE_1PSIDTS", "").strip() or g.secure_1psidts
    g.secure_1psidcc = os.getenv("GEMINI_SECURE_1PSIDCC", "").strip() or g.secure_1psidcc
    # ★ GEM-ID 环境变量覆盖
    g.gem_id = os.getenv("GEMINI_GEM_ID", "").strip() or g.gem_id
    g.proxy = os.getenv("GEMINI_PROXY", "").strip() or g.proxy
    keys = os.getenv("PROXY_API_KEYS", "")
    if keys.strip():
        cfg.server.api_keys = [x.strip() for x in keys.split(",") if x.strip()]
    fb_key = os.getenv("GOOGLE_AI_STUDIO_API_KEY", "").strip()
    if fb_key:
        cfg.fallback.api_key = fb_key


def load_config(config_path: str | Path | None = None) -> AppConfig:
    load_dotenv(ROOT / ".env", override=False)
    path = Path(config_path) if config_path else ROOT / "config.yaml"
    data: dict = {}
    if path.exists():
        with path.open("r", encoding="utf-8") as f:
            loaded = yaml.safe_load(f)
            if isinstance(loaded, dict):
                data = loaded
    cfg = AppConfig.model_validate(data)
    _apply_env(cfg)
    cfg.resolve_paths()
    return cfg
