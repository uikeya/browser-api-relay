"""快速诊断 Gemini Cookies 登录态与可用 Gem 列表。"""

import asyncio
import traceback
from curl_cffi import requests as cf_requests
from app.config import load_config
import app.gemini_client  # noqa: F401
from gemini_webapi import GeminiClient


def trace_hops(psid: str, psidts: str, proxy: str | None) -> None:
    print(f"[trace] proxy={proxy} psid_prefix={psid[:14]}... len={len(psid)} psidts_prefix={psidts[:14]}... len={len(psidts)}", flush=True)
    s = cf_requests.Session(impersonate="chrome145", proxy=proxy)
    s.cookies.set("__Secure-1PSID", psid, domain=".google.com", secure=True)
    if psidts:
        s.cookies.set("__Secure-1PSIDTS", psidts, domain=".google.com", secure=True)
    url = "https://gemini.google.com/app"
    for i in range(6):
        r = s.get(url, allow_redirects=False, timeout=15)
        loc = r.headers.get("location") or ""
        has_sn = "SNlM0e" in r.text
        has_bard = "boq_assistant-bard-web-server" in r.text
        print(f"  hop {i}: {r.status_code} {url[:75]} -> {loc[:120]} (SNlM0e={has_sn}, bard={has_bard})", flush=True)
        if r.status_code not in (301, 302, 303, 307, 308) or not loc:
            break
        url = loc


async def main() -> None:
    cfg = load_config()
    trace_hops(cfg.gemini.secure_1psid, cfg.gemini.secure_1psidts, cfg.gemini.proxy)
    client = GeminiClient(
        secure_1psid=cfg.gemini.secure_1psid,
        secure_1psidts=cfg.gemini.secure_1psidts or None,
        proxy=cfg.gemini.proxy,
    )
    if cfg.gemini.secure_1psidcc:
        client._cookies.set("__Secure-1PSIDCC", cfg.gemini.secure_1psidcc, domain=".google.com", secure=True)
    try:
        await client.init(
            timeout=20,
            auto_close=False,
            auto_refresh=False,
            impersonate=cfg.gemini.init.impersonate,
            verbose=False,
        )
        print(f"INIT_OK running={getattr(client, '_running', None)} status={getattr(client, 'account_status', None)}", flush=True)
        await client.fetch_gems(include_hidden=False)
        gems = [(g.id, g.name) for g in client.gems.values()]
        print(f"GEMS ({len(gems)}): {gems}", flush=True)
    except Exception:
        print("INIT_FAILED:", flush=True)
        traceback.print_exc()
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
