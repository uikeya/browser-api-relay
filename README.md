# Browser API Relay

Browser API Relay exposes a signed-in Gemini web session as a local OpenAI-compatible HTTP API (`/v1/chat/completions` and `/v1/models`). It runs locally on Windows, attaches to a dedicated Chrome profile over Chrome DevTools Protocol (CDP), maintains persistent conversation bindings in SQLite, and supports text and image inputs with both JSON and SSE responses.

For service-directory details, config keys, and admin endpoints, see [`gemini-web-proxy/README.md`](gemini-web-proxy/README.md).

## What It Is

The relay (`gemini-web-proxy`) sits between any OpenAI-compatible local client and a logged-in Gemini web session:

```text
OpenAI-compatible client
        │  POST /v1/chat/completions (JSON or SSE, text + image_url)
        ▼
Browser API Relay (FastAPI, 127.0.0.1:8102)
  ├─ SessionStore (SQLite: session_key -> upstream conversation URL/IDs, rotation, handover)
  ├─ BrowserGeminiManager (Playwright CDP -> dedicated Chrome on 127.0.0.1:9222)
  └─ Optional: webapi backend (gemini-webapi cookies) / Google AI Studio fallback
```

## How It Differs (Code-Verified)

### vs. Official Gemini API / Google AI Studio
- **Uses a signed-in Gemini web session instead of an API key**: In the default `browser` backend, no Google API key is required; authentication lives in a dedicated Chrome profile (`gemini-web-proxy/data/chrome-profile`). An optional official Google AI Studio fallback (`fallback.enabled`) exists only if you explicitly configure `GOOGLE_AI_STUDIO_API_KEY`.
- **Stateful web conversations with incremental turns**: Instead of resending the entire `messages` history on every request, the relay binds each `session_key` to a Gemini web conversation in SQLite and sends only the latest user turn on follow-up requests.
- **Local Windows browser workflow**: Runs locally on `127.0.0.1:8102` with Windows helper scripts (startup/stop scripts, optional tray monitor, and optional logon scheduled tasks).

### vs. Calling `gemini-webapi` Directly
- **Real Chrome CDP backend by default**: `BrowserGeminiManager` drives a real local Chrome instance over CDP instead of relying solely on cookie-based HTTP impersonation. (`gemini-webapi` remains available as an optional `backend: webapi` mode with cookie persistence and redirect guards.)
- **Browser keep-alive and tab pool management**: Periodically checks managed Gemini pages during idle periods (`browser_idle_refresh_sec` / `browser_idle_restart_sec`), manages a bounded tab pool (`browser_tab_limit`), restores minimized Chrome windows behind other windows on Windows, and detects missing conversations (`rebind_missing_conversation`).
- **OpenAI HTTP interface + session lifecycle**: Provides `/v1/chat/completions` (JSON and SSE), `/v1/models`, `/health`, bearer/API-key auth, per-session concurrency locks, protective conversation rotation (`max_turns` / `max_context_tokens`) with a bounded one-shot handover brief (<= 350 chars), and `/admin/*` management endpoints.

### vs. Stateless Web-to-API Proxies
- **Persistent SQLite bindings and session isolation**: Maps sessions via `X-Session-Key` (or `X-OpenCode-Session`, `X-Session-Id`, OpenAI `user`, `[session:...]` tag, or `system` + first-user fingerprint) so multiple callers do not collide in the same web chat.
- **Multimodal input handling**: Accepts OpenAI `image_url` content parts (`data:image/...` and `http(s)://` URLs up to 20 MB, up to 8 images on the latest user turn), uploads them to Gemini, rejects undecodable image inputs with HTTP 400 rather than silently dropping them, and cleans up temporary files after each request.
- **Optional extras built into the service**: Per-model routing (`model_routes` for Gem IDs, local `prompt_file`, `browser_model`, `browser_thinking`, or `browser_skill`), optional cross-session shared memory (`<save_memory>` / `<delete_memory>`), optional `<draw>` webhook forwarding, optional prefix-based message debouncing, and optional idle conversation renaming (`X-Chat-Name`).

### What It Is NOT / Does NOT Do
- **Not an official Google API or SDK**: It relies on Gemini's web interface (or `gemini-webapi`) and can break if Google changes web DOM structure, session rules, or rate limits.
- **No true token-by-token upstream streaming**: With `"stream": true`, the relay waits for the complete upstream reply, finishes post-processing/XML stripping, and then emits OpenAI SSE chunks in 80-character slices.
- **No OpenAI tool/function calling execution or sampling controls**: Request fields such as `tools`, `tool_choice`, `temperature`, `top_p`, `max_tokens`, `stop`, and `n` are accepted for client compatibility and ignored by the web UI relay.
- **No non-chat OpenAI endpoints**: Does not implement `/v1/embeddings`, `/v1/images/generations`, `/v1/audio/*`, or Anthropic Messages API.
- **No automatic login or CAPTCHA bypass**: You must sign in to Gemini manually in the dedicated Chrome profile.
- **No built-in multi-host / Linux service orchestration**: Helper launchers (`start.ps1`, `stop.ps1`, `deploy/*.ps1`, `app/windows_browser.py`) target local Windows usage.

## Usage Plan

### 1. Prerequisites
- **OS**: Windows (PowerShell 5.1+ / Windows 10 or 11)
- **Python**: Python 3.11 or newer (`python --version`)
- **Browser**: Google Chrome installed in `Program Files\Google\Chrome\Application\chrome.exe`
- **Account**: A Google account with access to `https://gemini.google.com`

### 2. Install

Run from the `gemini-web-proxy` directory in PowerShell:

```powershell
cd gemini-web-proxy
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 3. Configure

Copy the example config files (neither real `.env` nor `config.yaml` should be committed):

```powershell
Copy-Item .env.example .env
Copy-Item config.example.yaml config.yaml
```

Key settings to review:
- `gemini.backend`: keep `browser` (default in `config.example.yaml`) to use the dedicated Chrome CDP session. Switch to `webapi` only if you want cookie-based `gemini-webapi` mode.
- `gemini.cdp_url`: defaults to `http://127.0.0.1:9222`.
- `server.host` / `server.port`: defaults to `127.0.0.1:8102`.
- `PROXY_API_KEYS` in `.env` (or `server.api_keys` in `config.yaml`): leave empty for unauthenticated local-only use, or set one or more keys to require `Authorization: Bearer <key>` or `x-api-key`.
- `GEMINI_SECURE_1PSID` / `GEMINI_SECURE_1PSIDTS` in `.env`: used only by the optional `webapi` backend; leave blank in `browser` mode.

### 4. Start the Browser and Sign In

The relay connects to a dedicated Chrome profile at `gemini-web-proxy\data\chrome-profile` on CDP port `9222`.

- **Option A — Using the built-in launcher (requires a local HTTP proxy on `127.0.0.1:7890`)**:
  `deploy\run-at-logon.ps1 -Component Browser` waits for port `7890` and launches Chrome with `--proxy-server=http://127.0.0.1:7890`.
  ```powershell
  .\deploy\run-at-logon.ps1 -Component Browser
  ```
- **Option B — Direct Chrome launch (no local proxy on `7890`, or custom proxy)**:
  ```powershell
  & "$env:ProgramFiles\Google\Chrome\Application\chrome.exe" `
    --remote-debugging-port=9222 `
    --user-data-dir="$PWD\data\chrome-profile" `
    https://gemini.google.com/app
  ```
  (Add `--proxy-server=http://127.0.0.1:<PORT>` if your network requires a proxy to reach Google.)

In that dedicated Chrome window, **manually sign in to Google / Gemini** and confirm `https://gemini.google.com/app` loads the chat composer.

### 5. Start the Relay API

From `gemini-web-proxy`:

```powershell
.\.venv\Scripts\python.exe main.py
```

Verify health:

```powershell
curl.exe -sS http://127.0.0.1:8102/health
```

### 6. Send a Request

JSON response:

```powershell
'{"model":"gemini-web-pro","messages":[{"role":"user","content":"Explain how a rainbow forms."}]}' |
  curl.exe -sS http://127.0.0.1:8102/v1/chat/completions `
    -H "Content-Type: application/json" `
    -H "X-Session-Key: demo-1" `
    --data-binary "@-"
```

Add `-H "Authorization: Bearer YOUR_RELAY_KEY"` if you configured `PROXY_API_KEYS`. Set `"stream": true` in the JSON body to receive simulated SSE chunks ending with `data: [DONE]`.

To stop the proxy and its dedicated Chrome instance cleanly:

```powershell
.\stop.ps1
```

## How Sessions and Keep-Alive Work

- **Session key resolution** (highest priority first):
  1. Request headers listed in `session.header_names` (`X-Session-Key`, `X-OpenCode-Session`, `X-Session-Id`)
  2. OpenAI request field `user`
  3. `[session:<key>]` tag inside the latest user message (stripped before sending)
  4. Fingerprint of the first `system` message + first `user` message (`fp-...`)
  5. Fallback `"default"`
- **Conversation reuse**: SQLite (`data/sessions.sqlite`) stores each `session_key` -> Gemini conversation URL/IDs. Follow-up turns reuse that binding and send only the latest user message.
- **Rotation and handover**: When a session hits `session.max_turns` (default `50`) or `session.max_context_tokens` (default `360000`), the old binding is archived and the next turn starts a fresh conversation with a short one-shot handover brief (<= 350 chars) of recent turns. Reset any session manually via `POST /admin/sessions/{session_key}/reset`.
- **Browser keep-alive**: While idle, the background maintenance loop refreshes or restarts managed Gemini browser state according to `gemini.browser_idle_refresh_sec` (default `1800`) and `gemini.browser_idle_restart_sec` (default `28800`). Set either to `0` to disable that timer.

## Verify Locally

Run the automated test suite from `gemini-web-proxy`:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Run the privacy and secret scanner from the repository root:

```powershell
python scripts/secret-scan.py
```

## Not Verified Yet (Manual Steps Required)

Automated unit and local Playwright DOM-fixture tests pass without network access, but the following require a live Google account and have **not** been executed in this cleaned repository:
- Manual Gemini sign-in inside `gemini-web-proxy\data\chrome-profile`
- Live CDP round trip against `https://gemini.google.com/app` via `POST /v1/chat/completions`
- Long-running idle keep-alive refresh/restart behavior against a real Chrome session

## Troubleshooting

- **`Chrome CDP connection unavailable` (503 `browser_disconnected`)**: Ensure the dedicated Chrome process is running with `--remote-debugging-port=9222` and check `curl.exe -sS http://127.0.0.1:9222/json/version`.
- **`The local network proxy on port 7890 did not become ready`**: `deploy\run-at-logon.ps1 -Component Browser` assumes a local proxy on `127.0.0.1:7890`. Either start your local proxy on port `7890` or launch Chrome directly using Option B above.
- **Port `8102` or `9222` already in use**: Run `.\stop.ps1` from `gemini-web-proxy` or change `server.port` / `gemini.cdp_url` in `config.yaml`.
- **`Image input could not be decoded` (400)**: Only `data:image/...;base64,...` data URLs and reachable `http://` / `https://` image URLs up to 20 MB are supported (`file://` URLs are rejected).
- **Gemini session expired or redirected to login**: Bring up the dedicated Chrome window, sign back into `https://gemini.google.com/app`, and retry the request.
- **Resetting a stuck conversation**: Call `POST http://127.0.0.1:8102/admin/sessions/<session_key>/reset` (include your API key header if auth is enabled).
