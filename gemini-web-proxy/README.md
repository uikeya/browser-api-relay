# Browser API Relay — Service Directory (`gemini-web-proxy`)

This directory contains the FastAPI relay server, Playwright CDP browser controller, optional `gemini-webapi` client, SQLite session store, Windows helper scripts, and `pytest` suite. For the high-level overview and differentiation against official APIs and other proxies, see the [root README](../README.md).

## Prerequisites

- Windows with PowerShell 5.1+
- Python 3.11+
- Google Chrome (`%ProgramFiles%\Google\Chrome\Application\chrome.exe`)
- A Google account signed in to `https://gemini.google.com`

## Quick Start

Run all commands below from `gemini-web-proxy`:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
Copy-Item config.example.yaml config.yaml
```

### 1. Launch the Dedicated Chrome Profile and Sign In

Start Chrome with CDP enabled on port `9222` and profile directory `data\chrome-profile`:

```powershell
# Direct launch (add --proxy-server=http://127.0.0.1:<PORT> if needed)
& "$env:ProgramFiles\Google\Chrome\Application\chrome.exe" `
  --remote-debugging-port=9222 `
  --user-data-dir="$PWD\data\chrome-profile" `
  https://gemini.google.com/app
```

Alternatively, if you already run a local HTTP proxy on `127.0.0.1:7890`, you can use the bundled launcher script:

```powershell
.\deploy\run-at-logon.ps1 -Component Browser
```

Sign in to Gemini manually in that Chrome window and verify the chat composer loads.

### 2. Start the Relay Server

```powershell
.\.venv\Scripts\python.exe main.py
```

The server listens on `http://127.0.0.1:8102` by default. Stop both the proxy and dedicated Chrome with `.\stop.ps1`.

### 3. Test with `curl.exe`

```powershell
'{"model":"gemini-web-pro","messages":[{"role":"user","content":"Summarize how HTTP keep-alive works in 3 sentences."}]}' |
  curl.exe -sS http://127.0.0.1:8102/v1/chat/completions `
    -H "Content-Type: application/json" `
    -H "X-Session-Key: local-test" `
    --data-binary "@-"
```

Set `"stream": true` for SSE output (the relay completes the upstream answer, strips configured XML tags, and streams 80-character SSE chunks ending in `data: [DONE]`). If `PROXY_API_KEYS` is set in `.env`, pass `-H "Authorization: Bearer YOUR_RELAY_KEY"` or `-H "x-api-key: YOUR_RELAY_KEY"`.

## HTTP Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Service status, backend mode, bound Gem, configured models and routes |
| `GET` | `/v1/models` | OpenAI-compatible model list (`server.models` + `gemini.model_routes`) |
| `POST` | `/v1/chat/completions` | OpenAI-compatible chat completions (text + `image_url`, JSON or SSE) |
| `GET` | `/admin/sessions` | List up to 200 persisted sessions from `data/sessions.sqlite` |
| `POST` | `/admin/sessions/{session_key}/reset` | Archive current upstream binding and reset a session |
| `GET` | `/admin/renames` | Inspect queued/completed idle conversation rename tasks |
| `GET` | `/admin/memory` | Inspect shared memory entries (`data/shared_memory.json`) |
| `POST` | `/admin/memory/clear` | Clear shared memory entries |
| `POST` | `/setup/cookies` | Write `__Secure-1PSID` / `__Secure-1PSIDTS` into `.env` and reload `webapi` mode |

All `/v1/chat/completions` and `/admin/*` endpoints enforce API key auth whenever `server.api_keys` or `PROXY_API_KEYS` is non-empty.

## Configuration Reference

- **`.env`** (from `.env.example`):
  - `PROXY_API_KEYS`: comma-separated bearer / `x-api-key` secrets for the relay itself
  - `GEMINI_GEM_ID`: optional default Gem ID (`/gem/<ID>`)
  - `GEMINI_PROXY`: optional HTTP proxy URL for `webapi` mode
  - `GEMINI_SECURE_1PSID` / `GEMINI_SECURE_1PSIDTS`: cookies for optional `webapi` mode only
  - `GOOGLE_AI_STUDIO_API_KEY`: API key for optional official fallback (`fallback.enabled: true`)
- **`config.yaml`** (from `config.example.yaml`):
  - `gemini.backend`: `browser` (recommended) or `webapi`
  - `gemini.cdp_url`: Chrome remote debugging URL (default `http://127.0.0.1:9222`)
  - `gemini.browser_tab_limit`: max managed Gemini tabs (default `6`)
  - `gemini.browser_idle_refresh_sec` / `gemini.browser_idle_restart_sec`: idle keep-alive intervals in seconds (`0` disables)
  - `gemini.rebind_missing_conversation`: whether to archive and start a replacement chat once if a bound conversation is confirmed deleted (default `false`)
  - `gemini.model_routes`: per-model overrides (`gem_id`, `gem_name`, `prompt_file`, `model`, `browser_model`, `browser_thinking`, `browser_skill`, `skill_inject_mode`, `max_turns`, `max_context_tokens`)
  - `session`: SQLite path (`data/sessions.sqlite`), `max_turns` (default `50`), `max_context_tokens` (default `360000`), `header_names`, and `idle_rename` (triggered when a client supplies `X-Chat-Name`)
  - `memory` / `xml` / `webhook` / `debounce` / `fallback`: optional shared memory (`<save_memory>` / `<delete_memory>`), `<draw>` webhook forwarding, prefix-based message debouncing, and official API fallback

## Windows Scripts

- `start.ps1` / `启动代理.bat`: creates `.venv` if missing, installs `requirements.txt`, and launches the proxy via `deploy\run-at-logon.ps1 -Component Proxy`.
- `stop.ps1` / `关闭代理.bat`: stops only this project's proxy process on port `8102` and dedicated Chrome profile on port `9222`.
- `deploy\register-windows-logon.ps1`: registers Windows Task Scheduler tasks (`Browser API Relay Proxy` and `Browser API Relay Chrome`) at user logon.
- `check_login.py`: diagnostic script for optional `webapi` cookie mode (`.\.venv\Scripts\python.exe check_login.py`).

## Limitations & Manual Verification

- The relay does not execute OpenAI `tools`/`function` calls, does not forward sampling parameters (`temperature`, `top_p`, `max_tokens`), and simulates SSE streaming after completing the upstream reply.
- Live Chrome login and live requests to `https://gemini.google.com` are **not** covered by automated tests and must be verified manually on your machine.

## Tests and Secret Scan

Run unit and local Playwright DOM tests from `gemini-web-proxy`:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Run the repository privacy/secret scanner from the repository root (`..`):

```powershell
python scripts/secret-scan.py
```

## Troubleshooting

- **Chrome CDP unreachable (`503 browser_disconnected`)**: Confirm Chrome is running with `--remote-debugging-port=9222` and responds at `http://127.0.0.1:9222/json/version`.
- **`run-at-logon.ps1 -Component Browser` fails waiting for port `7890`**: That launcher expects a local proxy on `127.0.0.1:7890`. Launch Chrome directly with `--remote-debugging-port=9222 --user-data-dir="$PWD\data\chrome-profile"` if you do not use port `7890`.
- **Logs**: Check `gemini-web-proxy\data\proxy.log` (and `data\startup-*.log` if using `run-at-logon.ps1`).
- **Auth errors in `webapi` mode**: Run `.\.venv\Scripts\python.exe check_login.py` to trace redirects and cookie validity, or switch to `backend: browser`.
