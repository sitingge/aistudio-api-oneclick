# aistudio-api

<p align="center">
  <a href="https://github.com/sitingge/aistudio-api-oneclick"><img src="https://img.shields.io/badge/API-OpenAI%20%2B%20Gemini-4f46e5?style=flat-square&logo=google" alt="OpenAI + Gemini API"></a>
  <a href="https://fastapi.tiangolo.com/"><img src="https://img.shields.io/badge/Framework-FastAPI-0ea5e9?style=flat-square&logo=fastapi" alt="FastAPI"></a>
  <a href="https://vuejs.org/"><img src="https://img.shields.io/badge/Frontend-Vue%203%20%2B%20Vite-6366f1?style=flat-square&logo=vuedotjs" alt="Vue 3"></a>
  <a href="https://docs.astral.sh/uv/"><img src="https://img.shields.io/badge/Python-3.11%2B%20%7C%20uv-4338ca?style=flat-square&logo=python" alt="Python uv"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-green?style=flat-square" alt="License"></a>
</p>

<p align="center">
  A multi-account, multi-browser pool reverse proxy gateway for Google AI Studio (PG), derived from <a href="https://github.com/DeconstructedCube/aistudio-api">DeconstructedCube/aistudio-api</a>.<br/>
  Exposes both <b>OpenAI-compatible (/v1/*)</b> and <b>native Google Gemini (/v1beta/*)</b> APIs, paired with a dedicated PG Cookie sync extension and a light/dark Web console.
</p>

<p align="center">
  <a href="./README.md">中文文档</a> ·
  <a href="./CHANGELOG.md">Changelog &amp; Fix History (更新与修复日志)</a>
</p>

> **Recent Updates (2027-01-02 · `v2027.01.02.1`)** · [View Full Changelog (CHANGELOG.md)](./CHANGELOG.md)
>
> - **13 Verified Bug Fixes + Extension `v2.3.11` + Cross-Platform Autostart in Console & Web UI (`v2027.01.02.1`)**: Fixed HTTPS reverse-proxy/tunnel CSRF 403 and Docker bridge shared-IP 429 admin lockouts (separated Host vs Proto trust, auto-trust own Docker bridge subnet in bridge mode, unset hardcoded `AISTUDIO_TRUSTED_PROXIES` in `docker-compose.yml`); upgraded Chrome/Edge & Firefox extensions to **`v2.3.11`** to block leaking saved remote passwords when switching gateway URLs and prevent permanent sync skips on `identity_unverified`; fixed `ApiKeyUsageStore.flush()` write-failure retry & locking, UTF-8 BOM `keepalive_override.json` persistence on Windows, deep `$ref` tool schema truncation, last-quota Cache Replay recovery, Python 3.11 `attempt_context` account attribution, `.tmp` atomic orphan cleanup, `/v1/images/generations` oversized `size`/4K `3840x2160`/`n="1"` handling, `error_log` token-count redaction allowlist, and Cookies view label mismatch; added cross-platform **Autostart** management (`autostart.py`, `/system/autostart`, Web Settings card, Windows launcher menu `13`, Linux console menu `15`). No `waa-signer` source changes—Docker containers hot-update in place.
> - **Cross-Platform Disk Footprint Optimization + One-Click Safe Storage Cleanup + Isolated Build Cache & Auto-Cleanup across Linux / macOS / Termux / Windows (`v2026.12.31.1`)**: Added `storage_cleanup.py` (`/system/storage` & `/system/storage/cleanup`), Web Settings **Storage & Safe Cleanup** card, Windows launcher menu `12` (BOM-free UTF-8 + standalone module CLI avoiding PowerShell 5.1 stdin BOM errors), and Linux console menu `14` while strictly protecting accounts, `config.yaml`, `.env`, and stats. All 4 platforms (`install.sh`, `scripts/install.ps1`, `scripts/updater.py`) now isolate all 8 Go/Zig build variables inside `waa-signer/.deps/_build_cache/`, whitelist-delete project-owned build toolchains immediately after build verification (never following symlinks or Windows Junctions, preserving unknown user files, never touching user-installed Go/Zig or uninstalling Termux packages), and run a non-blocking 2s post-startup async cleanup with live-PID lock guards and stale-lock recovery. Also adds `docker-compose.yml` log rotation (`10m × 3`), `--no-cache-dir` / `--no-dev` / `uv cache prune`, lightweight Linux desktop fonts (`fonts-wqy-zenhei`) and browser cache caps, while preserving `dumps/` limits (200 files / 100 MB). No `waa-signer` source changes—Docker containers hot-update in place.
> - **Fixed External Tunnel/Reverse-Proxy Requests Showing `unknown` Client IP (`v2026.12.30.2`)**: Separated forwarded client-IP trust (`_is_trusted_ip_forward_peer`) from Host/Proto trust (`_is_trusted_proxy_ip`)—when `AISTUDIO_TRUSTED_PROXIES` is unset, only loopback peers (`127.0.0.1` / `::1`) are trusted by default for parsing `X-Forwarded-For` / `X-Real-IP` / `Forwarded` (evaluated right-to-left to defeat spoofed `127.0.0.1`, opt-out via `AISTUDIO_TRUSTED_PROXIES=none`, never trusting Docker bridge/LAN/public peers by default), preserving strict `X-Forwarded-Host` protection and explicit `AISTUDIO_TRUST_CF_HEADERS=1`; unified `logging_and_dump_middleware` onto `resolve_access_ip()`. No `waa-signer` changes—Docker containers hot-update in place.
> - **Full Linux / VPS Adaptation + Interactive Console + Custom Browser Installer + Auto-Disable Extension Keepalive on Direct Rotate + Operations Manual (`v2026.12.30.1`)**: Added pure Linux interactive console `scripts/linux_console.py` (`bash start.sh --menu`, zero Windows dependencies; option `11` custom-path standalone browser installer, `12` unattended VPS direct-rotate toggle with risk confirmation & auto-disabling extension keepalive, `13` manual browser re-detection, `2`/`3` `Xvfb + noVNC` virtual desktop control); Web Topbar **Install Browser** button & modal on Linux when no browser is found (detected only on startup, post-update, or manual refresh); exposed `allow_direct_rotate` on `PUT /pool/cookies` with auto-disable linkage across `/pool/extension/config` and `cookie_keepalive`; hardened `setup-linux-browser.sh` & installer (skip Ubuntu 24.04 snap stubs, `SIGPIPE`-safe `awk`, `setsid` SSH-detach, auto runtime libs & `fonts-noto-cjk` CJK fonts, `--browser-bin` reuse, `--start-url`); added Aliyun Go mirror fallback (strict SHA-256) in `waa-signer/build.sh`; and added full manual [docs/LINUX_VPS_MANUAL.md](docs/LINUX_VPS_MANUAL.md) & [docs/LINUX_VPS_KEEPALIVE.md](docs/LINUX_VPS_KEEPALIVE.md).
> - **11 Stability & Protocol Fixes + Extension v2.3.7 (Chrome / Edge / Firefox Native Support) (`v2026.12.28.3`)**: Fixes streaming failing with 403 instead of failing over on `ModelUnavailableForAccountError`, keepalive config save deadlocking Python 3.13 / spinning CPU (independent per-loop wake events), Docker `stop`/`restart` abruptly killing in-flight streams (entrypoint wait loop + Uvicorn 8s graceful shutdown), `start.sh` overriding `.env` host/port, `countTokens` deducting API key quota, HTTP 400 field-validation echoes falsely isolating models, duplicate audit logs on >1 MB requests, `/v1/images/generations` ignoring `n` and `size`, blank `/v1/responses` empty replies, and `TimeoutError` returning 500 or triggering false 200 keepalive streams (now cleanly 504 `DEADLINE_EXCEEDED`). Chrome/Edge & Firefox extensions upgraded to **v2.3.7** with persisted remote-auth pause state, 30-minute auto-retry, and native Firefox `browser.*` API + ESR alarm compatibility. No `waa-signer` changes—Docker containers hot-update in place.
> - **Added Extension Port Sync Reminder Modal After Changing Listen Port (`v2026.12.28.2`)**: When changing the gateway listen port in Settings while browser extension mode is active, displays a confirmation modal warning that the extension's gateway port must also be updated (otherwise cookie syncing and keepalive will stop), with one-click copy of the new `http://127.0.0.1:<port>` URL; clicking Confirm dismisses the modal (and defers post-restart redirect until confirmed). Manual-mode users are unaffected. No `waa-signer` changes—Docker containers hot-update in place.
> - **Fixed Docker BuildKit Failure `base name (${PYTHON_IMAGE}) should not be blank` (`v2026.12.28.1`)**: Moved `ARG PYTHON_IMAGE=python:3.11-slim-bookworm` into global scope before the first `FROM` in `Dockerfile` (previously scoped inside Stage 1, leaving Stage 2 `FROM ${PYTHON_IMAGE}` empty under `docker compose up -d`), and added a regression test enforcing global `ARG` declarations for all `FROM` references. No `waa-signer` changes—running `v2026.12.25.2+` Docker containers hot-update in place.
> - **Added Web Console Toggle to Hide Native Thinking Summaries (`mode=1` Off, Default Off) (`v2026.12.27.2`)**: Adds `enhancements.hide_native_thinking.enabled` (default `false`, hot-reloaded on save) under **Settings → Enhancements & Model Probe** with clear explanation and stale-backend restart detection. When enabled, `wire_codec.py` flips slot 0 (`mode=1` / `includeThoughts`) to `0` (or clears bare `[1]` to `None`) while preserving the chosen `thinkingLevel` (`low`/`medium`/`high`/`xhigh`) and `thinkingBudget`—keeping full internal reasoning intelligence intact while suppressing Google's native English CoT summaries so RP preset CoT is never hijacked. Also factored into Cache Replay keys. No `waa-signer` changes—Docker containers hot-update in place.
> - **Reverted `gemini-4-carbon` (4c) `auto` Thinking to Upstream Default + Added 10s OpenAI Non-Streaming & 5s Gemini Fake-Stream Keepalive Heartbeats (`v2026.12.27.1`)**: Removed the hardcoded `HIGH + mode=1` injection on `gemini-4-carbon` so unspecified `auto` requests leave `gc[16]=None` (preserving full upstream default internal reasoning without leaking native Google CoT summaries that hijack RP preset CoT or causing runaway >300s silent waits; explicit params, thinking suffixes, and user rules still apply). Added unified 10s HTTP newline keepalive streaming (`\n`) to all three OpenAI non-streaming endpoints (`/v1/chat/completions`, `/v1/responses`, `/v1/completions`) with fast-path plain `JSONResponse`, disconnect cancellation, Cache Replay preservation, and delayed error attribution, and tightened native Gemini fake-stream SSE heartbeats from 15s to 5s. No `waa-signer` changes—Docker containers hot-update in place.
> - **Fixed Google GFE `ENHANCE_YOUR_CALM / too_many_pings` 502 Disconnects at ~580s on Ultra-Long Requests (`v2026.12.26.3`)**: Raised default HTTP/2 PING interval in `h2_keepalive.py` from `25s` to `50s` and added a connection-scoped silent PING hard cap (default `16`, configurable via `AISTUDIO_H2_MAX_SILENT_PINGS`) that resets only on real `HEADERS`/`DATA`/`END_STREAM` frames and falls back to `TCP SO_KEEPALIVE` once reached, while preventing `PING ACK` frames from silently extending the `read` timeout. No `waa-signer` changes—Docker containers hot-update in place.
> - **Fixed Inflated `tok/s` Speed Metrics Under Silent Thinking & Fake-Streaming (`v2026.12.26.2`)**: Adds `first_token_kind` (`thinking` / `body` / `complete`) tracking to align numerator and denominator windows—silent-thinking streams, non-streaming/fake-streaming responses, and buffered burst flushes now compute end-to-end upstream throughput (`upstream_started -> finished`) instead of dividing all thinking + visible tokens by a sub-second tail, cache-replay hits omit synthetic speeds, and the UI surfaces calculation-basis tooltips.
> - **Per-Model Accurate Thinking Levels (`minimal` / `xhigh` + Image Models) + `gemini-4-carbon` Default `high` + Anti-Over-Polling Fix (`v2026.12.26.1`)**: Decodes per-model supported thinking levels directly from the existing 600s SWR-cached `ListModels` metadata (`item[71]`) with zero extra upstream probes, covering chat, thinking-capable image models (`gemini-nano-banana-3`/`2.1`, `gemini-3.1-flash-image`), Gemma 4, and Live models. Fixes a hidden frontend over-polling bug where switching tabs or opening modals hit `/pool/models/live` with `refresh=true`. Adds full `-minimal` suffix support, passive runtime 400 fallback learning across all levels, `XHIGH` in the visual rule editor, restart-mismatch hints, and defaults `gemini-4-carbon` (4c) to `high` thinking when unspecified (while preserving explicit client/config overrides). No `waa-signer` source changes—`v2026.12.25.2+` Docker containers can hot-update directly in place.
> - **Full Firefox Adaptation + Repacked `v2.3.6` XPI/ZIP + Docker Smart Hot-Update (`v2026.12.25.2`)**: Repacked `aistudio-pg-cookie-sync.xpi` & `extension.zip` to `v2.3.6` with native Firefox `browser.*` Promise/gesture compatibility; permanent Firefox installs (Dev/Nightly/ESR) now auto-update their Profile XPI and gently restart, while temporary Release loads get a one-click `about:debugging` helper and fixed `-new-tab` CLI args. Upgraded updater protocol to v5: Docker containers verify cross-platform `waa-signer` source fingerprints and Python dependencies to allow one-click in-container hot updates with zero-downtime supervised restart (`exit 42` via `docker-entrypoint.sh`) for routine code/UI/extension updates, only requiring a host rebuild when signer source, channel, or new dependencies change.
> - **Paid vs Trial Pro Detection & Per-Model Isolation + Direct LAN Keyless API + Dual-Mode Sync Extension (`v2026.12.25.1`)**: Distinguishes paid Pro/Ultra from free/trial Pro via `GetAiStudioBenefitTier` Field 3, emits official `TIER1:TRIAL` / `TIER2:TRIAL` headers, prioritizes paid accounts for flagship paid models (`gemini-4-neon`, etc.), and auto-isolates per-account unsupported models (on entitlement errors, `429 limit: 0`, or 2x 403 on trial Pro) without affecting other models on the same account—displayed as **`Pro (试用)`** and clickable **`不支持: <model> ×`** pills. When no API key is configured, keyless API access is allowed for localhost and direct RFC 1918 LAN clients while strictly blocking public/proxied/tunnel/foreign-origin traffic (401). Browser extensions (**v2.3.6**, Chrome/Edge/Firefox) now run passwordless & 429-immune over direct localhost while strictly enforcing target admin password authentication when pushing cookies to another machine/VPS, alongside external non-extension cookie import, legacy extension browser restart, and access audit logs.
> - **Fixed Lockouts With the Correct Password + Admin Security Hardening (`v2026.12.24.4`)**: Extension polling and stale tabs no longer trigger the password lockout; external requests arriving through a same-host reverse proxy or tunnel are no longer treated as local; servers and Docker generate a random initial password on first start; a corrupted access file locks the console instead of removing the password; release archives and build dependencies are verified against official SHA-256 digests. Also fixes blank Gemini non-streaming failures, HTTP 500 on truncated emoji, and garbled console colors.
> - **VPS Network Security Hardening + Custom Listen Port/Host + Web Admin Password + 38 Stability Fixes (`v2026.12.24.3`)**: Enforces fail-closed protection for remote IPs when no admin password (403) or API key (401) is set while keeping `127.0.0.1` zero-config; eliminates `CF-Connecting-IP`/`X-Forwarded-For` IP spoofing bypasses; disables public `/docs` & `/openapi.json` by default; adds CSRF origin checks, strict official extension CORS, brute-force 429 lockout, `dump_dir` sandboxing & secret redaction, browser-launch injection guards, and `import-bundle` path boundaries; adds UI/config/CLI/script-wide custom listen port & host configuration with one-click restart; adds optional PBKDF2-SHA256 Web Admin Password in UI; and delivers 38 fixes across config integrity, key limits, multimodal/tool protocols, account keepalive, logs, frontend modals, and Windows scripts.
> - **Admin Console IP Whitelist/Blacklist & Approval Queue (`v2026.12.24.2`)**: Adds dedicated admin access control (`off` / `whitelist` / `blacklist`, exact IPs & CIDR subnets, blacklist always overrides whitelist, localhost anti-lockout enabled by default). Restricts only admin login and API key management without affecting `/v1/*` or `/v1beta/*` chat calls for valid API keys; unauthorized IPs in whitelist mode are queued for approval and can submit a note from `/login` for one-click approve/blacklist in Settings.
> - **API Key Creator IP Tracking & Display (`v2026.12.24.1`)**: Automatically captures and persists `created_by_ip` on single and batch API key creation, resolving local loopback (`127.0.0.1`), LAN IPs, and tunnel/reverse-proxy client IPs (`CF-Connecting-IP`, `True-Client-IP`, `X-Forwarded-For`, `X-Real-IP`, `Forwarded`), and displays the origin badge + IP in the Web Console API Keys table.
> - **Cache Replay Full-Pipeline Overhaul & Live Fixes (`v2026.12.23.9`)**: Includes thinking-level/image/anti-truncation suffixes in replay keys so `-low` and `-high` never collide; skips double API key quota consumption on replay hits while still enforcing expiry/disabled/allowed-model checks; enforces true 16 MiB sliding memory capping on streams and complete responses; reserves streaming slots before awaiting upstream to prevent concurrent double-sends; adds an outermost pure-ASGI disconnect tracker bypassing Starlette's `BaseHTTPMiddleware` disconnect bug so non-streaming disconnects preserve cache cleanly (with silent `499`); extends Cache Replay to `/v1/responses` and `/v1/completions`; rejects cancelled/empty responses from cache; and surfaces `cache_replay_hit` badges across the Activity Log UI.
> - **19 Core Fixes + 7 Codebase-Wide Sibling Fixes (`v2026.12.23.8`)**: Preserves 429 quota cooldowns across all renew/import/enable/activate paths; resolves actual target models before enforcing per-key limits across all OpenAI & Gemini endpoints; prevents truncated JSPB payloads from triggering false 401s; fixes `/v1/responses` streaming `output_text` and plain JSON array tool outputs; skips 403 slots during multi-account probing without dropping later slots; evicts timed-out refresh commands; propagates child-task `account_id` on fake-streams; falls back cleanly for Docker single-file bind-mount `EBUSY`; stops concurrent 401/429s from double-escalating; adds `yaml_hash` optimistic locking (`409 Conflict`) to Settings; falls back to last-known-good `config.yaml` on corruption; preserves `needs_verification` on re-import; converts `anyOf:[T,null]` to `nullable`; allows OpenAI/Google SDK headers in CORS preflight with spec-compliant empty `204`; records real HTTP status once for stream errors; and logs `/v1/images/generations` in Activity Log.
> - **32 Stability, Protocol & Fault-Tolerance Fixes (`v2026.12.23.7`)**: Prevents false 401 when model replies mention Google login URLs, avoids false captcha locks on HTTP 400 tool errors, preserves daily 429 quota cooldowns during cookie sync/keepalive/refresh, auto-recovers corrupted `registry.json` from `meta.json`, preserves cached exclusive models on partial tier discovery failures, adds 15s SSE keepalive & cached-token tracking to native Gemini fake-streams, splits tool-returned images into real `inlineData`, enforces `text -> image -> tool` streaming order, opens a new message for post-tool text in `/v1/responses`, blocks alias bypass of per-model API key limits, preflights updates before stopping `waa-signer`, supports Netscape `#HttpOnly_` & comment headers, and switches all `config.yaml` writes to atomic replacement.
> - **Security & Multi-Round Hardening (`v2026.12.23.1 ~ .6`)**: Keeps expired keys disabled instead of reverting to open access; upgrades sync extensions to **v2.3.4** (email verification on account switch, UTF-8 Chinese web-password headers, consent-gated version mismatch alerts on startup/update only); caps `$defs` schema expansion, eliminates experimental-routing switch deadlocks, and fixes multi-tool streaming indices.
> - **Dual-Channel Releases & In-Place Switching (Stable ↔ Beta)**: Both the Web Console and launcher pull from GitHub Releases, supporting one-click in-place switching between **Stable (SpiderMonkey 152)** and **Beta (Firefox 159 / SpiderMonkey 159 uTLS `rpc.send` + digest-only IPC)** while preserving all accounts and configs.
> - **Granular API Key Policies, Templates & Batch Creation**: Per-key allowed models, per-model/daily/total/RPM limits, expiry auto-disable with preserved usage, reusable templates, and batch generation up to 200 keys.
> - **High-Performance & Anti-Freeze Foundation**: SWR background model refresh with startup warmup & shared `SSLContext`, real-time cache-hit & latency breakdown, Windows QuickEdit disable + zombie port cleanup, HTTP/2 PING (50s, silent-ping cap) + TCP `SO_KEEPALIVE`, overload `503` quota guard, and `RegionNotSupportedError` isolation.

---

## Table of Contents

- [Features](#features)
- [Architecture & Documentation](#architecture--documentation)
- [Quick Start](#quick-start)
  - [Windows One-Click Bundle / Source](#windows-one-click-bundle--source)
  - [Linux / macOS](#linux--macos)
  - [Docker Deployment](#docker-deployment)
- [Account Credentials (Cookies) & Multi-Browser Pooling](#account-credentials-cookies--multi-browser-pooling)
- [Client Setup & Network Access (LAN / Public IP / Domain)](#client-setup--network-access-lan--public-ip--domain)
- [Configuration & Environment Variables](#configuration--environment-variables)
- [API Usage Examples](#api-usage-examples)
  - [cURL](#curl)
  - [OpenAI Python SDK](#openai-python-sdk)
  - [Google GenAI Python SDK](#google-genai-python-sdk)
  - [Function Calling](#function-calling)
- [Web Management Console](#web-management-console)
- [Development & Testing](#development--testing)
- [Credits & Acknowledgments](#credits--acknowledgments)
- [License](#license)

---

## Features

| Module | Description |
|---|---|
| **Dual Protocol (OpenAI + Gemini)** | Provides OpenAI-compatible endpoints (`/v1/chat/completions`, `/v1/completions`, `/v1/models`, `/v1/images/generations`) alongside native Gemini `/v1beta/...` endpoints sharing the same account pool |
| **Dedicated PG Sync Extension (`v2.3.4`)** | Replaces Playwright headless popups with bundled Chrome/Edge MV3 and Firefox extensions scoped strictly to `*.google.com` and the local gateway; silently refreshes (or opens a PG tab) only inside the account's bound browser on session expiry |
| **First-Run Risk Consent & Choice** | On first launch, `start.bat` / [launcher.ps1](scripts/launcher.ps1) explains permissions and asks consent before guiding Chrome, Edge, or Firefox installation; declining enters manual Cookie import mode |
| **Multi-Browser & Multi-Profile Pooling** | Breaks the 10-Google-account-per-browser limit across Chrome, Edge, Firefox, and multiple profiles (`Default`, `Profile 1`, `Profile 2`…), isolating each into `Cookie Group #1 / #2 / #3…` by `instance_id` while ignoring uninstalled extension leftovers |
| **Strict Sync vs. Import Boundary** | Background sync, keepalive, and `401` recovery strictly **update existing pool accounts only**; full multi-session probing (`u/0..u/N`) only adds new accounts when you trigger one-click import |
| **Profile Launch Control & Instant Keepalive** | Toggle auto-launch per browser profile from the Web UI, rename profiles, view per-browser accounts, and apply updated keepalive intervals immediately to backend loops and connected extensions |
| **Per-Model 429 Isolation & Precision Error Handling** | Parses real Google `429` JSPB quota details and isolates only the affected model family; prevents overload `503` retries from burning quota; isolates `RegionNotSupportedError`; daily reset defaults to `16:00 Asia/Shanghai` (configurable) |
| **Granular API Key Policies & Batch Templates** | Per-key model allowlists, per-model/daily/total/RPM limits, expiry auto-cleanup, reusable policy templates, and batch creation; key-level `429` limits never cool down Google accounts |
| **Dual-Channel Updater & In-Place Switching** | GitHub Releases updater v4 lets both Web UI and launcher update or hot-switch in-place between **Stable (SM152)** and **Beta (FF159 / SM159)** with automatic service restart |
| **Indigo Light / Dark Web Console** | 5-page responsive Vue 3 console (Quota Overview, Accounts & Pool, Cookie Sync, Diagnostics with latency breakdown & cache hits, Settings) with Day/Night theme switching |
| **LAN / Public / Domain Ready** | Binds `0.0.0.0:8080` with proxy header support, auto-saved public/domain config, CORS for `/v1/*` & `/v1beta/*`, built-in LAN IP detection, and Nginx / Caddy / Cloudflare Tunnel templates |
| **Local WAA IPC Signing & Keepalive** | Stable uses local Go `waa-signer` (SpiderMonkey 152) + Python HTTP/2 PING (50s, silent-ping cap) & TCP Keepalive; Beta upgrades to SpiderMonkey 159 + Firefox 159 uTLS `rpc.send` and digest-only IPC, with 5-stage 403 self-healing and Windows anti-freeze fixes |
| **Account-Bound Browser Verification** | Verification opens the browser profile to which the account belongs and targets that account's own `u/{auth_user}` index instead of the default browser and `u/0` |
| **Proxy Diagnostics & Force Direct** | Startup avoids blind port scans, auto-probing validates an HTTP proxy handshake, and Settings/Diagnostics expose the effective proxy, source, and a runtime force-direct toggle |

> [!NOTE]
> **Automatic Restart & Anti-Freeze Protection**: Updates from the Web UI or re-running `start.bat` automatically restart stale processes; Windows QuickEdit mode is disabled automatically and zombie port `8080` listeners are cleaned before relaunch to prevent hangs and `WinError 10048`.

---

## Architecture & Documentation

```text
┌──────────────────────────────────────────────────────────────────────┐
│  Multiple Browsers / Profiles (Chrome / Edge / Firefox Profile 1..N) │
│  [AI Studio PG Cookie Sync v2.3.3] ---> /pool/extension/sync         │
└───────────────────────────────────────┬──────────────────────────────┘
                                        │ Update-only / Explicit Import-All
┌───────────────────────────────────────▼──────────────────────────────┐
│  Clients (Cherry Studio / SillyTavern / NextChat / cURL / SDKs)      │
│  OpenAI (/v1/*)  &  Gemini (/v1beta/*)   <-- LAN / Public / HTTPS    │
└───────────────────────────────────────┬──────────────────────────────┘
                                        │
┌───────────────────────────────────────▼──────────────────────────────┐
│                 FastAPI HTTP Gateway (Port 8080)                     │
├──────────────────────────────────┬───────────────────────────────────┤
│  Sticky Account & Model Rotator  │  Dual Codec (OpenAI + Wire/WAA)   │
└──────────────────────────────────┼───────────────────────────────────┘
                                   │ Proof Mint IPC
┌──────────────────────────────────▼───────────────────────────────────┐
│     Local WAA Signer Daemon (SM152 Stable / FF159+SM159 Beta)        │
└──────────────────────────────────┬───────────────────────────────────┘
                                   │ HTTPS / RPC
┌──────────────────────────────────▼───────────────────────────────────┐
│              Google AI Studio (alkalimakersuite-pa)                  │
└──────────────────────────────────────────────────────────────────────┘
```

Project documentation:

- [Full Changelog & Fix History (CHANGELOG.md)](./CHANGELOG.md)
- [Network Access Guide (LAN / Public IP / Domain HTTPS)](./docs/NETWORK_ACCESS_GUIDE.md)
- [Pool & OpenAI Dual-Protocol Notes](./docs/POOL_AND_OPENAI.md)
- [System Architecture](./docs/ARCHITECTURE.md)
- [Wire Codec Specification](./docs/WIRE_SPECIFICATION.md)
- [BotGuard Verification Chain](./docs/BOTGUARD_VERIFICATION_CHAIN.md)
- [WAA VM Architecture](./docs/WAA_VM_ARCHITECTURE.md)

---

## Quick Start

### Windows One-Click Bundle / Source

> [!TIP]
> **Path Tip**: Extract or clone into a clean path without special characters (e.g. `D:\aistudio-api`), then double-click **`start.bat`** to open the interactive PowerShell launcher.

- **One-Click Bundle (Recommended)**: Download `aistudio-api-oneclick-stable.zip` (or `aistudio-api-oneclick-beta.zip`) from [GitHub Releases](https://github.com/sitingge/aistudio-api-oneclick/releases). Pre-built `waa-signer.exe` is included—just double-click **`start.bat`**; later updates and Stable ↔ Beta switching can be done in-place from the Web Console.
- **From GitHub Source**:

```powershell
git clone https://github.com/sitingge/aistudio-api-oneclick.git
cd aistudio-api-oneclick
.\install.bat
.\start.bat
```

If Zig downloads are slow in your network environment, build `waa-signer` with the offline mirror script first:

```powershell
.\scripts\build-signer-offline.ps1
.\start.bat
```

Helper batch scripts in the root directory:
- `start.bat`: Start/restart gateway, launch enabled browser profiles to Google PG, and open the Web Console.
- `停止服务.bat` / `设置开机自启.bat` / `取消开机自启.bat` / `创建桌面快捷方式.bat`: Stop service, Windows startup toggle, and desktop shortcut creation.

Open **`http://localhost:8080`** to access the Web Console.

---

### Linux / macOS

```bash
git clone https://github.com/sitingge/aistudio-api-oneclick.git
cd aistudio-api-oneclick
bash install.sh
bash start.sh
```

> Useful flags: `bash install.sh --start`, `bash install.sh --proxy http://127.0.0.1:7890`, `bash install.sh --rebuild`.
>
> **Linux VPS guide & Cookie keepalive**: Run `bash start.sh --menu` for the pure Linux console; see [docs/LINUX_VPS_MANUAL.md](docs/LINUX_VPS_MANUAL.md) and [docs/LINUX_VPS_KEEPALIVE.md](docs/LINUX_VPS_KEEPALIVE.md).

---

### Docker Deployment

```bash
docker compose up -d
```

Open **`http://localhost:8080`**; runtime data persists in `data/`.

- **Initial password**: If `AISTUDIO_WEB_PASSWORD` is not set, a random password is generated on first start. Read it with `docker logs aistudio-api` or in `data/initial_admin_password.txt`, then change it after signing in.
- **External access**: The port is bound to the host's `127.0.0.1` by default. Use Nginx / Caddy / Cloudflare Tunnel in front, or set `AISTUDIO_BIND_IP=0.0.0.0` in `.env` after configuring a password and API keys.

---

## Account Credentials (Cookies) & Multi-Browser Pooling

The gateway never stores Google passwords. Session cookies are stored locally under `data/accounts/`.

### Option A: Dedicated Browser Extension Sync (Recommended)
1. Accept extension setup during `start.bat` first run, select **Chrome** or **Edge**, and load the unpacked **`extension/`** directory.
2. Sign in to Google and open [Google AI Studio](https://aistudio.google.com/prompts/new_chat).
3. Visit **`http://localhost:8080/cookies`** (or `/accounts`) and click **"一键导入所有 Cookie"** to automatically probe `u/0..u/N` sub-accounts, emails, and tiers (`Free` / `Pro` / `Ultra`).
4. **Scale beyond 10 accounts**: Create additional Edge/Chrome browser profiles, load the same **`extension/`** directory, sign in with another batch of Google accounts, and import them via the profile card in `/cookies` into separate Credential Groups (`#2`, `#3`…).

### Option B: Manual Cookie Import
Export `aistudio.google.com` cookies as JSON using Cookie-Editor and paste them into **Accounts** in the Web Console.

---

## Client Setup & Network Access (LAN / Public IP / Domain)

CORS is enabled for public API paths (`/v1/*`, `/v1beta/*`, `/health`) while admin routes (`/pool/*`) only permit local browser extension origins.

| Client Type | Protocol | Base URL | Auth Header |
|---|---|---|---|
| **Cherry Studio / SillyTavern / NextChat / ChatBox** | **OpenAI-Compatible** | `http://<host>:8080/v1`<br/>or `https://your-domain/v1` | `Authorization: Bearer <API_KEY>` |
| **Google GenAI SDK / Gemini Clients** | **Google Gemini** | `http://<host>:8080`<br/>or `https://your-domain` | `x-goog-api-key` or `?key=` |

> [!WARNING]
> **Security Notice Before Exposing Publicly**: Without a password and API keys, only the local machine can use the gateway and external requests are rejected. Always configure API keys and `AISTUDIO_WEB_PASSWORD` before opening firewall/router ports or attaching a public domain. See [docs/NETWORK_ACCESS_GUIDE.md](docs/NETWORK_ACCESS_GUIDE.md) or **Settings -> API Keys & Client Access** in the Web UI.

---

## Configuration & Environment Variables

Settings in [config.yaml](config.yaml) can be edited and hot-reloaded in the Web Console. Common environment variables:

| Variable | Type | Default | Description |
|---|---|---|---|
| `AISTUDIO_PORT` | int | `8080` | HTTP listening port (bound to `0.0.0.0`) |
| `AISTUDIO_WEB_PASSWORD` | string | `""` | Web console password (`AISTUDIO_ADMIN_PASSWORD` alias); also set in the extension popup when enabled |
| `AISTUDIO_AUTO_PASSWORD` | bool | `1` | Generate an initial password on first start on servers / Docker when none is set; `0` disables it |
| `AISTUDIO_TRUSTED_PROXIES` | string | `127.0.0.1,::1` | Reverse proxies whose forwarded client IP is trusted (comma-separated IPs or CIDRs) |
| `AISTUDIO_TRUST_CF_HEADERS` | bool | `0` | Set to `1` only if the origin is reachable solely through Cloudflare; uses `CF-Connecting-IP` as the client IP |
| `AISTUDIO_PROXY` | string | `""` | Outbound proxy (`http://`, `https://`, `socks5://`) |
| `AISTUDIO_DATA_DIR` | string | `data/` | Persistent state directory (`accounts/`, `browser_instances.json`, `launcher_prefs.json`, `gateway.log`, `errors.jsonl`) |
| `AISTUDIO_CONFIG_FILE` | string | `config.yaml` | Main configuration file path |
| `AISTUDIO_DEFAULT_TEXT_MODEL` | string | `gemini-flash-latest` | Default fallback model |
| `AISTUDIO_DISABLE_IPC_TRANSPORT` | bool | `0` | Beta only: set to `1` to bypass Firefox 159 uTLS `rpc.send` in `waa-signer` and fall back to Python `httpx` |
| `AISTUDIO_DUMP_REQUESTS` | bool | `false` | Dump upstream request/response payloads (`DEBUG=1`) |

---

## API Usage Examples

### cURL

<details>
<summary><b>1. OpenAI Chat Completions (POST /v1/chat/completions)</b></summary>

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gemini-3.8-flash",
    "messages": [{"role": "user", "content": "Introduce yourself in one sentence."}],
    "stream": false
  }'
```
</details>

<details>
<summary><b>2. Native Gemini GenerateContent (POST /v1beta/models/...:generateContent)</b></summary>

```bash
curl http://127.0.0.1:8080/v1beta/models/gemini-3.8-flash:generateContent \
  -H "x-goog-api-key: your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "contents": [{"role": "user", "parts": [{"text": "Explain quantum computing briefly."}]}]
  }'
```
</details>

<details>
<summary><b>3. Native Gemini Streaming (Server-Sent Events)</b></summary>

```bash
curl http://127.0.0.1:8080/v1beta/models/gemini-3.8-flash:streamGenerateContent?alt=sse \
  -H "x-goog-api-key: your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "contents": [{"role": "user", "parts": [{"text": "How do Python coroutines work?"}]}]
  }'
```
</details>

---

### OpenAI Python SDK

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key="your-api-key",
)

response = client.chat.completions.create(
    model="gemini-3.8-flash",
    messages=[{"role": "user", "content": "Hello!"}],
)
print(response.choices[0].message.content)
```

---

### Google GenAI Python SDK

```python
from google import genai

client = genai.Client(
    api_key="your-api-key",
    http_options={
        "api_version": "v1beta",
        "base_url": "http://127.0.0.1:8080",
    },
)

result = client.models.generate_content(
    model="gemini-3.8-flash",
    contents="Write a quick sort algorithm in Python.",
)
print(result.text)
```

---

### Function Calling

```python
from google import genai
from google.genai import types

client = genai.Client(
    api_key="your-api-key",
    http_options={
        "api_version": "v1beta",
        "base_url": "http://127.0.0.1:8080",
    },
)

weather_tool = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="get_current_weather",
            description="Get current weather for a city",
            parameters=types.Schema(
                type="OBJECT",
                properties={
                    "location": types.Schema(type="STRING", description="City name, e.g. 'Beijing'"),
                },
                required=["location"],
            ),
        )
    ]
)

response = client.models.generate_content(
    model="gemini-3.8-flash",
    contents="What is the weather in Hangzhou today?",
    config=types.GenerateContentConfig(tools=[weather_tool]),
)
if response.function_calls:
    for call in response.function_calls:
        print(call.name, call.args)
```

---

## Web Management Console

Served directly at `http://localhost:8080` with an indigo palette and instant Day/Night theme toggle:

- **Model Quota Overview (`/`)**: Progress bars and remaining/total request counts per model, reset countdown editor, thinking level (`xhigh`) & variant toggles, one-click copy, and live cache-hit stats.
- **Accounts & Pool (`/accounts`)**: Accounts grouped by `Cookie Credential Group` and source browser profile, bulk toggle/clear-cooldown, structured `429` quota badges, and one-click browser Cookie import; probe failures warn with the active proxy.
- **Cookie Sync (`/cookies`)**: Chrome / Edge / Firefox multi-profile status cards, per-profile auto-launch switch & rename, single-profile import, and instant keepalive interval settings; "Open PG Login" uses the account's bound browser profile and `u` index.
- **Diagnostics (`/diagnostics`)**: Live backend logs (`data/gateway.log`), persisted error records (`data/errors.jsonl`), mobile-friendly request activity feed with exact latency breakdown (pre-sign prep / hot or cold WAA signing / upstream wait / generation) & cache-hit display, plus effective proxy/source and a force-direct toggle.
- **Settings (`/settings`)**: Granular API Key policies, templates & batch creation with expiry auto-cleanup, auto-saved LAN/Public/Domain setup assistant, enhancement toggles, live model probing, visual `config.yaml` editor, proxy controls, and topbar "Check for Updates / Switch Channel".

---

## Development & Testing

Frontend (`web/`):

```powershell
cd web
npx vue-tsc -b
npx vite build
```

Backend lint & tests:

```powershell
uv run --with ruff ruff check .
uv run --with pytest --with pytest-asyncio --python .venv\Scripts\python.exe python -m pytest -q tests/unit
```

---

## Credits & Acknowledgments

This project builds upon and references the following open-source projects:

- **[DeconstructedCube/aistudio-api](https://github.com/DeconstructedCube/aistudio-api)** (MIT License): Upstream foundation providing the FastAPI proxy core, Wire codec, account rotation skeleton, and `waa-signer` integration.
- **[Mag1cFall/AIStudio2API](https://github.com/Mag1cFall/AIStudio2API)**: Embedded SpiderMonkey (152 / 159) runtime, Firefox DOM/WebIDL host environment, and uTLS transport design adapted into `waa-signer`.
- **[Lianues/aistudio-pg-bridge](https://github.com/Lianues/aistudio-pg-bridge)**: Browserless WAA proof signing architecture and `/v1/proof/mint` interface design.
- **[spinsnow](https://waa.spinsnow.fun)**: Public Node.js VM WAA attestation reference.
- **[Camoufox](https://github.com/daijro/camoufox)** & **[go-browserforge](https://github.com/brainplusplus/go-browserforge)**: Browser fingerprint datasets and anti-fingerprinting algorithms.
- **[Cookie-Editor](https://github.com/Moustachauve/cookie-editor)**: Inspiration for the dedicated Google AI Studio Cookie extraction format used by the bundled MV3 extension.

---

## License

This project is licensed under the **[MIT License](./LICENSE)**.

This repository is a derivative work of [DeconstructedCube/aistudio-api](https://github.com/DeconstructedCube/aistudio-api). The upstream copyright notice is preserved as required by the MIT License, and modifications in this repository are copyright their respective authors. See [NOTICE](./NOTICE) for full attribution details.
