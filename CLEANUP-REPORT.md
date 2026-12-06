# Browser API Relay Cleanup Report

## Summary

- **Repository**: `D:\code\browser-api-relay` (local only; no git remote, no push, no license file)
- **Initial Commit Hash**: `8ea01c33a6d03f9fae2070228d46e0dacec8ed2b` (`master`, root-commit)
- **Tracked Files Kept**: **55** (71 original source files 鈭?16 deleted files; `CLEANUP-REPORT.md` is kept locally and excluded by `.gitignore` default-deny allowlist)
- **Pre-edit Backup**: `F:\澶囦唤鏂囦欢澶筡browser-api-relay\neon-cleanup-20261206-2357` (56 staged files + prior `CLEANUP-REPORT.md`)

## Files Deleted (16 total)

### Phase 1 Exclusions (Codex 鈥?15 files)
1. `AGENTS.md`
2. `Gemini_Gem鎻愮ず璇?00_Gemini閫氱敤鏈綋.md`
3. `Gemini_Gem鎻愮ず璇?01_Gem_绉佽亰.md`
4. `Gemini_Gem鎻愮ず璇?02_Gem_缇よ亰.md`
5. `Gemini_Gem鎻愮ず璇?03_Gem_鐩存挱.md`
6. `Gemini_Gem鎻愮ず璇?04_Gem_妗屽疇.md`
7. `Gemini_Gem鎻愮ず璇?05_Gem_绌洪棿鏃ヨ.md`
8. `Gemini_Gem鎻愮ず璇?README.md`
9. `gemini-web-proxy/cookie濉啓鍔╂墜.html`
10. `gemini-web-proxy/deploy/aurabot-compat/README.md`
11. `gemini-web-proxy/deploy/aurabot-compat/api-failover.patch`
12. `gemini-web-proxy/deploy/aurabot-compat/imagegen.patch`
13. `gemini-web-proxy/deploy/dsh-provider-snippet.yml`
14. `gemini-web-proxy/gem-prompt-append.md`
15. `椤圭洰涓€瑙?html`

### Phase 2 Deletions (Neon 鈥?1 file)
16. `scripts/deploy.ps1` (Aurabot-specific one-way deploy script containing `D:\API`, `F:\` backup path, `prompts` scope for `Gemini_Gem鎻愮ず璇峘, `AGENTS.md`, and `椤圭洰涓€瑙?html`)

### Verified Generic & Kept
- `.githooks/pre-commit` (`python -X utf8 scripts/secret-scan.py --staged`)
- `gemini-web-proxy/deploy/register-windows-logon.ps1` (uses generic `Browser API Relay Proxy` and `Browser API Relay Chrome` scheduled task names)

## Files Edited for Cleanup (20 files in Phase 2)

### Application, Config, and Git Ignore
- `.gitignore` 鈥?removed obsolete allowlist entries for deleted `AGENTS.md`, `椤圭洰涓€瑙?html`, and `Gemini_Gem鎻愮ず璇?**/*.md`.
- `gemini-web-proxy/app/api/routes.py` 鈥?removed legacy QQ-strict path (`qq_scope`), all `x-aurabot-*` headers, `qq_draw_image` / `qq_collect_sticker` / `watch_video` / `video_zoom` Aurabot tool routes and callbacks, Aurabot `<voice>` / `<meme>` / `<sticker>` post-processing, deleted `GET /setup` (`cookie濉啓鍔╂墜.html`), and DSH-specific comments/errors. Preserved generic OpenAI-compatible `/v1/chat/completions` (JSON + SSE), `/v1/models`, `/health`, `/setup/cookies`, `/admin/*`, session key resolution, debouncing, image upload/cleanup, shared memory, `<draw>` webhook, protective rotation (`max_turns` & `max_context_tokens`) with one-shot handover brief, missing-conversation rebind, and optional `X-Chat-Name` idle rename.
- `gemini-web-proxy/app/browser_client.py` 鈥?renamed `window.__aurabotPriorDraw` / `window.__aurabotDrawTurn` to `window.__relayPriorDraw` / `window.__relayDrawTurn`, renamed `data-aurabot-native-button` / `data-aurabot-native-edit` to `data-relay-native-button` / `data-relay-native-edit`, removed `route.qq_scope` guard, and removed lazy `.api.routes` imports (`_draw_prompt` / `_interrupted_draw_block`).
- `gemini-web-proxy/app/config.py` 鈥?removed `ModelRouteConfig.qq_scope`, `VoiceXmlConfig`, `MemeXmlConfig` (`map_to_sticker`), `x-dsh-session` default header, `qq_group:` default debounce prefix, `character_sheet_image_path` / `native_image_retry_limit`, and `_ENV_ROUTE_MAP` (`GEMINI_GEM_ID_PRIVATE/GROUP/LIVE/PET/DIARY`).
- `gemini-web-proxy/app/incremental.py` 鈥?renamed `_DSH_IMAGE_HANDLE_RE` to `_CLIENT_IMAGE_HANDLE_RE`.
- `gemini-web-proxy/app/session_store.py` 鈥?removed `qq:` prefix gating (`session_key LIKE 'qq:%'` and `startswith("qq:")`) so browser conversation URL conflict checks and missing-conversation rebind apply uniformly to all non-empty session keys.
- `gemini-web-proxy/app/webhooks.py` 鈥?removed Aurabot `voice` / `meme` webhook branches; kept generic `<draw>` webhook dispatch.
- `gemini-web-proxy/app/xml_tools.py` 鈥?removed `<voice>` / `<meme>`, `map_meme_to_sticker`, `clean_qq_output`, `clean_video_receipt_reply`, `bracket_draw_prompt`, `bracket_video_call`, and `bracket_collect_sticker_call`; kept generic `parse_xml_tools` (`<save_memory>`, `<delete_memory>`, `<draw>`) and `clean_output`.
- `gemini-web-proxy/config.example.yaml` 鈥?removed `voice` / `meme` (`map_to_sticker`), `character_sheet_image_path`, `native_image_retry_limit`, and cleaned comments.
- `gemini-web-proxy/main.py` 鈥?removed `qq_scope` startup checks and guards.

### Tests (removed QQ/Aurabot-only route/tool tests; preserved and generalized all generic tests)
- `gemini-web-proxy/tests/test_api.py`
- `gemini-web-proxy/tests/test_browser_client.py`
- `gemini-web-proxy/tests/test_debouncer.py`
- `gemini-web-proxy/tests/test_draw_noise_and_restore.py`
- `gemini-web-proxy/tests/test_idle_rename_and_images.py`
- `gemini-web-proxy/tests/test_incremental.py`
- `gemini-web-proxy/tests/test_rotation_and_handover.py`
- `gemini-web-proxy/tests/test_session_store.py`
- `gemini-web-proxy/tests/test_shared_memory.py`
- `gemini-web-proxy/tests/test_xml_tools.py`

### Documentation Rewritten
- `README.md`
- `gemini-web-proxy/README.md`

*(Earlier Phase 1 edits by Codex also updated `gemini-web-proxy/.env.example`, `gemini-web-proxy/requirements.txt`, `gemini-web-proxy/stop.ps1`, `gemini-web-proxy/app/debouncer.py`, `gemini-web-proxy/deploy/register-windows-logon.ps1`, `scripts/GeminiLauncher.cs`, `scripts/install-gemini-launcher-shortcut.ps1`, and `scripts/secret-scan.py`.)*

## Grep Mentions Before / After

Pattern: `rg -i 'aurabot|dsh|qq:|qq_|x-aurabot|gemini-bot' --count-matches` (excluding `CLEANUP-REPORT.md` itself)

| File | Before | After | Notes |
| --- | ---: | ---: | --- |
| `gemini-web-proxy/app/api/routes.py` | 41 | 0 | Removed QQ-strict path & `x-aurabot-*` |
| `gemini-web-proxy/app/browser_client.py` | 13 | 0 | Renamed DOM markers & removed `qq_scope` |
| `gemini-web-proxy/app/xml_tools.py` | 6 | 0 | Removed QQ/Aurabot tool & sticker helpers |
| `gemini-web-proxy/app/session_store.py` | 4 | 0 | Generalized URL conflict/rebind to all keys |
| `gemini-web-proxy/app/config.py` | 3 | 0 | Removed `qq_scope`, `x-dsh-session`, `qq_group:` |
| `gemini-web-proxy/app/incremental.py` | 3 | 0 | Renamed `_DSH_IMAGE_HANDLE_RE` |
| `gemini-web-proxy/main.py` | 2 | 0 | Removed `qq_scope` startup checks |
| `gemini-web-proxy/tests/test_api.py` | 95 | 0 | Removed QQ/Aurabot-only tests; kept generic tests |
| `gemini-web-proxy/tests/test_xml_tools.py` | 36 | 0 | Removed removed-helper tests; kept XML tests |
| `gemini-web-proxy/tests/test_session_store.py` | 20 | 0 | Generalized session keys & conflict tests |
| `gemini-web-proxy/tests/test_draw_noise_and_restore.py` | 19 | 0 | Removed QQ draw-tool tests; kept noise/restore tests |
| `gemini-web-proxy/tests/test_idle_rename_and_images.py` | 13 | 0 | Adapted to generic `X-Session-Key` / `X-Chat-Name` |
| `gemini-web-proxy/tests/test_rotation_and_handover.py` | 13 | 0 | Removed QQ-strict-only tests; kept rotation/handover |
| `gemini-web-proxy/tests/test_debouncer.py` | 9 | 0 | Generalized prefixes to `group:` / `direct:` |
| `gemini-web-proxy/tests/test_incremental.py` | 8 | 0 | Generalized keys & docstring |
| `gemini-web-proxy/tests/test_browser_client.py` | 7 | 0 | Updated DOM marker & removed `qq_scope` |
| `gemini-web-proxy/tests/test_shared_memory.py` | 3 | 0 | Generalized example session keys |
| `scripts/secret-scan.py` | 5 | 5 | **Intentional**: privacy scanner blocklist (`QQ_CANDIDATE_RE`, `qq_group`/`qq_private`) |
| **Total** | **300** | **5** | **0** hits outside `scripts/secret-scan.py` |

Supplemental checks (excluding `CLEANUP-REPORT.md`):
- Private paths (`D:\API`, `F:\`, `user-profile-path`, `uikeya`, `aurabot-pro`, `AIagent`, `AI_Model`): **0 hits** (was 2 hits in deleted `scripts/deploy.ps1`).
- Aurabot `<voice>` / `<meme>` / `<sticker` / `map_to_sticker` / `collect_sticker`: **0 hits**.

## Verification Results

### Automated Tests
- **Baseline** (before Phase 2 edits):
  - Command (from `gemini-web-proxy`): `.\.venv\Scripts\python.exe -m pytest -q`
  - Result: **286 passed, 0 failed, 0 skipped** (exit 0)
- **Final** (after all Phase 2 cleanup & README rewrites):
  - Command (from `gemini-web-proxy`): `.\.venv\Scripts\python.exe -m pytest -q`
  - Result: **204 passed, 0 failed, 0 skipped** (exit 0; failing test names: none)
  - Note on count change: 82 tests covering the removed QQ-strict routes, `x-aurabot-*` headers, `qq_draw_image` / `qq_collect_sticker` / `watch_video` / `video_zoom` Aurabot tools, and `<voice>` / `<meme>` Aurabot mappings were removed alongside the removed code. All remaining generic API, session store, rotation/handover, idle rename, image upload/validation, incremental extraction, debouncer, shared memory, XML memory/draw, and Playwright browser automation tests pass without weakening.
  - Cleanup note: The temporary test-only `gemini-web-proxy\.venv` created for verification was removed after tests completed because it was not present before this task.

### Secret & Privacy Scan
- Command (from repo root): `python scripts/secret-scan.py`
  - Result: `[PASS] 闅愮涓庡畨鍏ㄦ壂鎻忛€氳繃 (all 妯″紡锛屽叡妫€鏌?55 涓枃浠讹紝0 鍛婅锛屾渶澶ф枃浠? gemini-web-proxy/app/browser_client.py = 170462 bytes)` (exit 0)
- Pre-commit staged check: `python scripts/secret-scan.py --staged`
  - Result: `[PASS] 闅愮涓庡畨鍏ㄦ壂鎻忛€氳繃 (staged 妯″紡锛屽叡妫€鏌?55 涓枃浠讹紝0 鍛婅锛屾渶澶ф枃浠? gemini-web-proxy/app/browser_client.py = 167193 bytes)` (exit 0)

## README Main Sections & Differentiation Points

### Root `README.md` Sections
1. What It Is (architecture diagram)
2. How It Differs (Code-Verified):
   - vs. Official Gemini API / Google AI Studio
   - vs. Calling `gemini-webapi` Directly
   - vs. Stateless Web-to-API Proxies
   - What It Is NOT / Does NOT Do
3. Usage Plan (Prerequisites, Install, Configure, Start Browser & Sign In, Start Relay API, `curl.exe` Request Example, Stop)
4. How Sessions and Keep-Alive Work
5. Verify Locally (`pytest` and `secret-scan.py`)
6. Not Verified Yet (Manual Steps Required)
7. Troubleshooting

### Service `gemini-web-proxy/README.md` Sections
1. Prerequisites & Quick Start (Chrome launch + manual login + `python main.py` + `curl.exe`)
2. HTTP Endpoints table (`/health`, `/v1/models`, `/v1/chat/completions`, `/admin/*`, `/setup/cookies`)
3. Configuration Reference (`.env` and `config.yaml`)
4. Windows Scripts (`start.ps1`, `stop.ps1`, `deploy/register-windows-logon.ps1`, `check_login.py`)
5. Limitations & Manual Verification
6. Tests, Secret Scan, and Troubleshooting

### Code-Verified Differentiation Points Highlighted
- Signed-in Gemini web session in a dedicated Chrome profile (`data/chrome-profile`, CDP `127.0.0.1:9222`) 鈥?no Google API key required in default `browser` mode.
- Real Chrome CDP backend with idle keep-alive (`browser_idle_refresh_sec` / `browser_idle_restart_sec`), bounded tab pool (`browser_tab_limit`), and Windows minimized-window restoration.
- Persistent SQLite conversation bindings (`data/sessions.sqlite`), incremental latest-turn sending, protective rotation (`max_turns` / `max_context_tokens`) with <=350-char one-shot handover brief, and optional missing-conversation rebind.
- OpenAI-compatible `/v1/chat/completions` supporting text + `image_url` inputs (`data:image/...` and `http(s)://`), JSON and simulated SSE responses, plus optional `webapi` backend and optional Google AI Studio fallback.
- Explicitly states limitations: not an official Google API/SDK, simulated SSE (not true token streaming), no OpenAI `tools`/sampling forwarding, no embeddings/images/audio endpoints, manual Chrome login required, Windows-focused helper scripts.

## Open Decisions

1. **License**: No `LICENSE` file was added; choose a license before publishing.
2. **GitHub Repository Creation / Publishing**: No git remote was configured and nothing was pushed; decide whether to create public repo `uikeya/browser-api-relay` and push commit `8ea01c33a6d03f9fae2070228d46e0dacec8ed2b`.
3. **Manual Live Verification Not Done**: Live Google/Gemini login inside `gemini-web-proxy\data\chrome-profile`, live CDP round trip via `POST /v1/chat/completions`, and long-running idle keep-alive against a real Chrome session still need manual verification on your machine.
