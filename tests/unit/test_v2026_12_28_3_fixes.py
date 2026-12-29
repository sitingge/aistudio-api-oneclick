"""Regression tests for the 11 bug fixes after v2026.12.28.2."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi.responses import StreamingResponse

from aistudio_api.api.response_models import (
    GeminiCandidateResponse,
    GeminiContentResponse,
    GeminiGenerateContentResponse,
    GeminiInlineDataResponse,
    GeminiPartResponse,
)
from aistudio_api.api.schemas import (
    GeminiContent,
    GeminiGenerateContentRequest,
    GeminiPart,
)
from aistudio_api.application import api_service_gemini, cookie_keepalive
from aistudio_api.application.openai_compat import (
    EMPTY_FALLBACK_TEXT,
    gemini_response_to_openai_responses,
)
from aistudio_api.domain.errors import (
    ModelUnavailableForAccountError,
    RequestError,
    classify_error,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Bug 1: Streaming failover on ModelUnavailableForAccountError with auto-retry off
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streaming_fails_over_on_model_unavailable_when_auto_retry_disabled(
    monkeypatch: pytest.MonkeyPatch,
):
    """Auto-retry off (ordinary_budget=1) must still fail over to account #2 on ModelUnavailableForAccountError."""
    from aistudio_api.api.state import runtime_state
    from aistudio_api.infrastructure.gateway.session import SessionContext

    monkeypatch.setattr(
        api_service_gemini, "_effective_ordinary_max_attempts", lambda: 1
    )

    ctx1 = SessionContext(auth_user="0", auth_file="auth1.json", cookie_id="ck-1")
    ctx2 = SessionContext(auth_user="0", auth_file="auth2.json", cookie_id="ck-2")
    current = {"ctx": ctx1, "acc_id": "acc-1"}

    async def fake_ensure_active_account(*args, **kwargs):
        return current["ctx"]

    async def fake_try_switch_account(*args, failed_account_id=None, **kwargs):
        if failed_account_id == "acc-1":
            current["ctx"] = ctx2
            current["acc_id"] = "acc-2"
            return True
        return False

    monkeypatch.setattr(
        api_service_gemini, "ensure_active_account", fake_ensure_active_account
    )
    monkeypatch.setattr(
        api_service_gemini, "try_switch_account", fake_try_switch_account
    )
    monkeypatch.setattr(
        api_service_gemini, "_is_pinned_ctx_usable", lambda ctx, m: True
    )
    monkeypatch.setattr(
        api_service_gemini,
        "_request_account",
        lambda ctx: (
            SimpleNamespace(
                id="acc-1" if (ctx and ctx.auth_file == "auth1.json") else "acc-2",
                email="free@example.com"
                if (ctx and ctx.auth_file == "auth1.json")
                else "paid@example.com",
                auth_user="0",
            ),
            "acc-1" if (ctx and ctx.auth_file == "auth1.json") else "acc-2",
        ),
    )

    rotator = MagicMock()
    monkeypatch.setattr(runtime_state, "rotator", rotator)

    fake_acc_service = MagicMock()
    fake_acc_service.get_active_account.side_effect = lambda: SimpleNamespace(
        id=current["acc_id"], email=f"{current['acc_id']}@example.com", auth_user="0"
    )
    fake_acc_service.resolve_account_for_auth_file.side_effect = lambda af: (
        SimpleNamespace(
            id="acc-1" if af == "auth1.json" else "acc-2",
            email="free@example.com" if af == "auth1.json" else "paid@example.com",
            auth_user="0",
        )
    )
    monkeypatch.setattr(runtime_state, "account_service", fake_acc_service)

    client = MagicMock()
    client.is_model_available.return_value = True
    client.auth_file = "auth1.json"

    async def fake_prepare(
        client_arg,
        normalized,
        cached_prepared=None,
        *,
        force_recreate_signer=False,
        ctx=None,
    ):
        return SimpleNamespace(
            payload=[normalized.model],
            normalized_model=normalized.model,
            model=normalized.model,
            auth_file=current["ctx"].auth_file,
            ctx=current["ctx"],
        )

    monkeypatch.setattr(api_service_gemini, "_prepare_content_request", fake_prepare)

    seen_accounts: list[str] = []

    async def fake_stream_generate_content(*args, **kwargs):
        seen_accounts.append(current["acc_id"])
        if current["acc_id"] == "acc-1":
            raise ModelUnavailableForAccountError("Model requires a paid plan")
        yield ("body", "hello from paid account")

    client.stream_generate_content = fake_stream_generate_content

    req = GeminiGenerateContentRequest(
        contents=[GeminiContent(role="user", parts=[GeminiPart(text="hi")])]
    )

    resp = api_service_gemini._build_gemini_streaming_response(
        client=client,
        req=req,
        model_path="models/gemini-4-neon",
    )
    chunks: list[str] = []
    async for raw in resp.body_iterator:
        chunks.append(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))

    joined = "".join(chunks)
    assert seen_accounts == ["acc-1", "acc-2"]
    assert "hello from paid account" in joined
    rotator.record_model_unsupported.assert_called_once()


# ---------------------------------------------------------------------------
# Bug 2: Keepalive dual loops must have independent wake events & never spin
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("browser_mode", ["off", "extension"])
@pytest.mark.parametrize("order", ["silent_first", "keepalive_first"])
async def test_keepalive_dual_loops_no_spin_on_config_change(
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    browser_mode: str,
    order: str,
):
    """8 combinations of enabled/browser_mode/wakeup order: each loop wakes once and never spins."""
    cfg = {
        "enabled": enabled,
        "interval_minutes": 60,
        "browser_mode": browser_mode,
        "browser_interval_minutes": 60,
    }
    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.model_defaults.get_configured_cookie_keepalive",
        lambda: dict(cfg),
    )
    monkeypatch.setattr(
        "aistudio_api.infrastructure.browser.extension_bridge.is_connected",
        lambda: False,
    )
    monkeypatch.setattr(
        cookie_keepalive,
        "bootstrap_browser_cookies_on_startup",
        AsyncMock(return_value={"ok": True, "synced_from_browser": 0, "refreshed": 0}),
    )
    monkeypatch.setattr(
        cookie_keepalive,
        "refresh_all",
        AsyncMock(return_value={"ok": True, "results": {}}),
    )

    real_sleep = asyncio.sleep
    monkeypatch.setattr(cookie_keepalive.asyncio, "sleep", lambda _s: real_sleep(0))

    wait_counts = {"keepalive": 0, "silent": 0}
    orig_wait_for = asyncio.wait_for

    async def counting_wait_for(coro, timeout):
        # Identify which wake event is being awaited via frame/task name
        task = asyncio.current_task()
        name = task.get_name() if task else ""
        if name in wait_counts:
            wait_counts[name] += 1
        return await orig_wait_for(coro, timeout=timeout)

    monkeypatch.setattr(cookie_keepalive.asyncio, "wait_for", counting_wait_for)

    if order == "silent_first":
        t_silent = asyncio.create_task(
            cookie_keepalive.silent_browser_keepalive_loop(), name="silent"
        )
        t_keep = asyncio.create_task(
            cookie_keepalive.keepalive_loop(), name="keepalive"
        )
    else:
        t_keep = asyncio.create_task(
            cookie_keepalive.keepalive_loop(), name="keepalive"
        )
        t_silent = asyncio.create_task(
            cookie_keepalive.silent_browser_keepalive_loop(), name="silent"
        )

    try:
        for _ in range(10):
            await real_sleep(0.01)
            if wait_counts["keepalive"] >= 1 and wait_counts["silent"] >= 1:
                break
        assert wait_counts["keepalive"] == 1
        assert wait_counts["silent"] == 1

        # Trigger config change notification (also verify thread-safety works from same loop)
        cookie_keepalive.notify_config_changed()
        await real_sleep(0.05)

        # Each loop should wake exactly once and go back to sleep (count == 2, never spinning)
        assert wait_counts["keepalive"] == 2
        assert wait_counts["silent"] == 2

        # Trigger from a background thread (simulating FastAPI sync route threadpool)
        await asyncio.to_thread(cookie_keepalive.notify_config_changed)
        await real_sleep(0.05)
        assert wait_counts["keepalive"] == 3
        assert wait_counts["silent"] == 3
    finally:
        t_keep.cancel()
        t_silent.cancel()
        await asyncio.gather(t_keep, t_silent, return_exceptions=True)


# ---------------------------------------------------------------------------
# Bug 3 & Bug 4: Docker entrypoint graceful shutdown & start.sh .env handling
# ---------------------------------------------------------------------------


def test_docker_entrypoint_and_uvicorn_graceful_timeout():
    entrypoint = (REPO_ROOT / "docker-entrypoint.sh").read_text(encoding="utf-8")
    assert 'kill -0 "$CHILD_PID"' in entrypoint
    assert "STOP_REQUESTED" in entrypoint
    assert "RESTART_EXIT_CODE" in entrypoint

    app_py = (REPO_ROOT / "src" / "aistudio_api" / "api" / "app.py").read_text(
        encoding="utf-8"
    )
    assert "timeout_graceful_shutdown" in app_py
    assert "AISTUDIO_DOCKER_SUPERVISED" in app_py


def test_start_sh_does_not_force_default_host_port_over_dotenv():
    script = (REPO_ROOT / "start.sh").read_text(encoding="utf-8")
    assert "SERVER_ARGS=()" in script
    assert 'SERVER_ARGS+=(--host "$HOST")' in script
    assert 'SERVER_ARGS+=(--port "$PORT")' in script
    # Must NOT unconditionally pass --host "${HOST}" --port "${PORT}"
    assert '--host "${HOST}" --port "${PORT}"' not in script
    # Safe expansion on macOS bash 3.2 with set -u
    assert '${SERVER_ARGS[@]+"${SERVER_ARGS[@]}"}' in script


# ---------------------------------------------------------------------------
# Bug 5: countTokens must validate key policy without consuming quota
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_count_tokens_does_not_consume_api_key_quota(
    monkeypatch: pytest.MonkeyPatch,
):
    from aistudio_api.api.app import app
    from aistudio_api.api.dependencies import get_client, require_api_key
    from aistudio_api.api.response_models import GeminiCountTokensResponse

    calls: list[tuple[str, bool]] = []

    def fake_enforce(request, model_id, *, consume=True):
        calls.append((model_id, bool(consume)))

    monkeypatch.setattr(
        "aistudio_api.application.api_key_policy.enforce_api_key_policy",
        fake_enforce,
    )
    monkeypatch.setattr(
        "aistudio_api.api.routes_gemini.resolve_model_path",
        AsyncMock(return_value="models/gemini-flash-latest"),
    )
    monkeypatch.setattr(
        "aistudio_api.api.routes_gemini.handle_gemini_count_tokens",
        AsyncMock(return_value=GeminiCountTokensResponse(totalTokens=42)),
    )

    dummy_client = MagicMock()
    app.dependency_overrides[get_client] = lambda: dummy_client
    app.dependency_overrides[require_api_key] = lambda: None
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as tc:
            resp = await tc.post(
                "/v1beta/models/gemini-flash-latest:countTokens",
                json={"contents": [{"role": "user", "parts": [{"text": "hello"}]}]},
            )
        assert resp.status_code == 200
        assert resp.json()["totalTokens"] == 42
        assert calls == [("models/gemini-flash-latest", False)]
    finally:
        app.dependency_overrides.pop(get_client, None)
        app.dependency_overrides.pop(require_api_key, None)


# ---------------------------------------------------------------------------
# Bug 6: 400 param error containing entitlement phrases must NOT isolate account
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        json.dumps(
            {
                "error": {
                    "code": 400,
                    "message": (
                        "Invalid value at 'tools[0].function_declarations[0].description': "
                        '"upgrade your plan to continue"'
                    ),
                }
            }
        ),
        json.dumps(
            {
                "error": {
                    "code": 400,
                    "message": (
                        'Invalid JSON payload received. Unknown name "requires a paid" '
                        "at 'tools[0].function_declarations[0].parameters': Cannot find field."
                    ),
                }
            }
        ),
        json.dumps(
            {
                "error": {
                    "code": 400,
                    "message": 'Bad argument value: "not available for your tier"',
                }
            }
        ),
    ],
)
def test_400_param_error_not_misclassified_as_model_unavailable(body: str):
    exc = classify_error(400, body, "application/json")
    assert isinstance(exc, RequestError)
    assert not isinstance(exc, ModelUnavailableForAccountError)
    assert exc.status == 400


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (
            403,
            json.dumps(
                {
                    "error": {
                        "code": 403,
                        "message": "Model gemini-4-neon requires a paid subscription. Upgrade your plan.",
                    }
                }
            ),
        ),
        (
            400,
            json.dumps(
                {
                    "error": {
                        "code": 400,
                        "message": 'Model "gemini-4-neon" is not available for your account.',
                    }
                }
            ),
        ),
        (
            404,
            json.dumps(
                {
                    "error": {
                        "code": 404,
                        "message": "Model 'gemini-4-neon' requires Google AI Pro.",
                    }
                }
            ),
        ),
    ],
)
def test_real_model_unavailable_still_classified(status: int, body: str):
    exc = classify_error(status, body, "application/json")
    assert isinstance(exc, ModelUnavailableForAccountError)


# ---------------------------------------------------------------------------
# Bug 7: >1 MB request logs only ONE allowed entry in access audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_large_request_logs_single_audit_entry_and_still_blocks_bad_key(
    monkeypatch: pytest.MonkeyPatch,
):
    from aistudio_api.api.app import app
    from aistudio_api.api.dependencies import get_client
    from aistudio_api.api.response_models import GeminiCountTokensResponse

    audit_events: list[dict] = []

    def fake_record_access_event(**kwargs):
        audit_events.append(kwargs)

    monkeypatch.setattr(
        "aistudio_api.infrastructure.utils.access_audit.record_access_event",
        fake_record_access_event,
    )
    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.model_defaults.get_configured_api_key_items",
        lambda: [{"key": "sk-test-large-ok", "note": "LargeKey"}],
    )
    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.model_defaults.get_configured_api_keys",
        lambda: {"sk-test-large-ok"},
    )
    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.model_defaults.is_config_corrupted",
        lambda: (False, None),
    )
    monkeypatch.setattr(
        "aistudio_api.application.api_key_policy.enforce_api_key_policy",
        lambda request, model_id, consume=True: None,
    )
    monkeypatch.setattr(
        "aistudio_api.api.routes_gemini.resolve_model_path",
        AsyncMock(return_value="models/gemini-flash-latest"),
    )
    monkeypatch.setattr(
        "aistudio_api.api.routes_gemini.handle_gemini_count_tokens",
        AsyncMock(return_value=GeminiCountTokensResponse(totalTokens=999)),
    )

    dummy_client = MagicMock()
    app.dependency_overrides[get_client] = lambda: dummy_client
    big_text = "a" * (1100 * 1024)  # > 1 MB
    payload = {"contents": [{"role": "user", "parts": [{"text": big_text}]}]}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as tc:
            # 1) Valid key >1 MB -> 200 and EXACTLY ONE allowed audit event
            resp_ok = await tc.post(
                "/v1beta/models/gemini-flash-latest:countTokens",
                headers={"Authorization": "Bearer sk-test-large-ok"},
                json=payload,
            )
            assert resp_ok.status_code == 200
            allowed = [e for e in audit_events if e.get("decision") == "allowed"]
            assert len(allowed) == 1

            # 2) Invalid key >1 MB -> blocked 401 before reading body, 1 blocked event
            audit_events.clear()
            resp_bad = await tc.post(
                "/v1beta/models/gemini-flash-latest:countTokens",
                headers={"Authorization": "Bearer sk-wrong-key"},
                json=payload,
            )
            assert resp_bad.status_code == 401
            blocked = [e for e in audit_events if e.get("decision") == "blocked"]
            assert len(blocked) == 1
    finally:
        app.dependency_overrides.pop(get_client, None)


# ---------------------------------------------------------------------------
# Bug 8: Extension remoteAuthPaused persists across worker restarts & retries every 30m
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
@pytest.mark.parametrize(
    ("bg_rel", "runtime_mode"),
    [
        ("extension/background.js", "chrome"),
        ("extension-firefox/background.js", "firefox"),
    ],
)
def test_extension_remote_auth_pause_persistence_and_30m_retry(
    bg_rel: str, runtime_mode: str
):
    bg_path = REPO_ROOT / bg_rel
    harness = r"""
const fs = require('fs');
const vm = require('vm');
const bgCode = fs.readFileSync(process.argv[1], 'utf8');
const runtimeMode = process.argv[2] || 'chrome';

const storageData = {
  baseUrl: 'https://remote.example.com',
  remotePassword: 'wrong-password',
  instanceId: 'br_test01',
  browserLabel: runtimeMode === 'firefox' ? 'TestFirefox' : 'TestChrome',
};

let fakeNow = 1_700_000_000_000;
let fetchCalls = [];
let serverStatus = 401;
let alarmHandlers = [];

function runWorkerBoot() {
  alarmHandlers = [];
  const RealDate = Date;
  class FakeDate extends RealDate {
    constructor(...args) {
      super(...(args.length ? args : [fakeNow]));
    }
    static now() { return fakeNow; }
  }
  const webExtApi = {
    storage: {
      local: {
        get: async (keys) => {
          const out = {};
          for (const k of (Array.isArray(keys) ? keys : [keys])) {
            if (k in storageData) out[k] = storageData[k];
          }
          return out;
        },
        set: async (obj) => { Object.assign(storageData, obj); },
        remove: async (keys) => {
          for (const k of (Array.isArray(keys) ? keys : [keys])) delete storageData[k];
        },
      },
    },
    alarms: {
      _map: new Map(),
      get: async (name) => null,
      create: async (name, info) => {
        if (runtimeMode === 'firefox' && info && Number(info.periodInMinutes) < 1) {
          throw new Error('Firefox ESR requires periodInMinutes >= 1');
        }
      },
      clear: async (name) => {},
      onAlarm: { addListener: (fn) => alarmHandlers.push(fn) },
    },
    action: {
      setBadgeText: async () => {},
      setBadgeBackgroundColor: async () => {},
    },
    cookies: {
      getAllCookieStores: async () => [{ id: runtimeMode === 'firefox' ? 'firefox-default' : '0' }],
      getAll: async () => [],
      onChanged: { addListener: () => {} },
    },
    tabs: {
      query: async () => [],
      onUpdated: { addListener: () => {} },
    },
    runtime: {
      onInstalled: { addListener: () => {} },
      onStartup: { addListener: () => {} },
      onMessage: { addListener: () => {} },
    },
  };
  const sandbox = {
    Date: FakeDate,
    URL,
    URLSearchParams,
    TextEncoder,
    AbortController,
    Set,
    Map,
    Promise,
    console,
    setTimeout,
    clearTimeout,
    navigator: {
      userAgent: runtimeMode === 'firefox'
        ? 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:135.0) Gecko/20100101 Firefox/135.0'
        : 'Mozilla/5.0 Chrome/130.0',
    },
    crypto: { randomUUID: () => '12345678-1234-1234-1234-1234567890ab' },
    fetch: async (url, opts) => {
      fetchCalls.push({ url: String(url), method: opts?.method || 'GET', at: fakeNow });
      await new Promise((r) => setTimeout(r, 10));
      return {
        ok: serverStatus >= 200 && serverStatus < 300,
        status: serverStatus,
        text: async () => JSON.stringify({ status: serverStatus }),
        json: async () => ({ config: { enabled: true, extension_interval_minutes: 30 } }),
      };
    },
    ...(runtimeMode === 'firefox' ? { browser: webExtApi } : { chrome: webExtApi }),
  };
  vm.runInNewContext(bgCode, sandbox, { filename: process.argv[1] });
  return { sandbox, alarmHandlers };
}

(async () => {
  // 1) First boot with wrong password -> should hit 401 and persist remoteAuthPaused + remoteAuthPausedAt
  runWorkerBoot();
  await new Promise((r) => setTimeout(r, 80));
  if (!storageData.remoteAuthPaused || !storageData.remoteAuthPausedAt) {
    throw new Error('Expected paused state in storage: ' + JSON.stringify(storageData));
  }
  const initialCalls = fetchCalls.length;
  if (initialCalls === 0) throw new Error('Expected initial auth attempt');

  // 2) Simulate worker restart 5 minutes later -> MUST send ZERO requests
  fakeNow += 5 * 60 * 1000;
  fetchCalls = [];
  const boot2 = runWorkerBoot();
  await new Promise((r) => setTimeout(r, 80));
  if (fetchCalls.length !== 0) {
    throw new Error('Expected 0 requests after restart while paused, got: ' + JSON.stringify(fetchCalls));
  }
  // Keepalive alarm at +10m -> still ZERO requests
  fakeNow += 5 * 60 * 1000;
  for (const h of boot2.alarmHandlers) await h({ name: 'aistudio-pg-bridge-keepalive' });
  await new Promise((r) => setTimeout(r, 50));
  if (fetchCalls.length !== 0) {
    throw new Error('Expected 0 requests on keepalive before 30m, got: ' + JSON.stringify(fetchCalls));
  }

  // 3) Advance past 30 minutes & fix password on server -> ONE retry probe recovers cleanly
  fakeNow += 25 * 60 * 1000; // total 35m since pausedAt
  serverStatus = 200;
  for (const h of boot2.alarmHandlers) h({ name: 'aistudio-pg-bridge-keepalive' });
  await new Promise((r) => setTimeout(r, 80));
  if (storageData.remoteAuthPaused !== false) {
    throw new Error('Expected remoteAuthPaused to clear after 30m retry succeeded');
  }
  if (!fetchCalls.some((c) => c.url.includes('/pool/extension/wait'))) {
    throw new Error('Expected /pool/extension/wait probe after 30m');
  }
  console.log('OK');
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        ["node", "-e", harness, str(bg_path), runtime_mode],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"node failed: {proc.stdout}\n{proc.stderr}"
    assert "OK" in proc.stdout


# ---------------------------------------------------------------------------
# Bug 9: /v1/images/generations handles n and size properly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_images_generations_n_and_size_mapping(monkeypatch: pytest.MonkeyPatch):
    from aistudio_api.api.app import app
    from aistudio_api.api.dependencies import get_client, require_api_key

    captured_reqs: list[GeminiGenerateContentRequest] = []

    async def fake_generate_complete(model_id, gemini_req, client, flags):
        captured_reqs.append(gemini_req)
        return GeminiGenerateContentResponse(
            candidates=[
                GeminiCandidateResponse(
                    content=GeminiContentResponse(
                        role="model",
                        parts=[
                            GeminiPartResponse(
                                inlineData=GeminiInlineDataResponse(
                                    mimeType="image/png", data="iVBORw0KGgo="
                                )
                            )
                        ],
                    ),
                    finishReason="STOP",
                )
            ]
        )

    monkeypatch.setattr(
        "aistudio_api.application.api_service_gemini.generate_complete",
        fake_generate_complete,
    )
    monkeypatch.setattr(
        "aistudio_api.application.api_service_gemini.resolve_model_path",
        AsyncMock(return_value="models/gemini-3.1-flash-image"),
    )
    monkeypatch.setattr(
        "aistudio_api.application.api_key_policy.enforce_api_key_policy",
        lambda request, model_id, consume=True: None,
    )

    dummy_client = MagicMock()
    app.dependency_overrides[get_client] = lambda: dummy_client
    app.dependency_overrides[require_api_key] = lambda: None
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as tc:
            # n > 1 -> 400
            r_n3 = await tc.post(
                "/v1/images/generations",
                json={"prompt": "a cat", "n": 3},
            )
            assert r_n3.status_code == 400
            assert "1" in r_n3.json()["error"]["message"]

            # invalid size -> 400
            r_bad_size = await tc.post(
                "/v1/images/generations",
                json={"prompt": "a cat", "size": "not-a-size"},
            )
            assert r_bad_size.status_code == 400

            # size=1792x1024 -> 16:9, no 2K upgrade
            r_wide = await tc.post(
                "/v1/images/generations",
                json={"prompt": "a landscape", "size": "1792x1024", "n": 1},
            )
            assert r_wide.status_code == 200
            ic1 = captured_reqs[-1].generationConfig.imageConfig
            assert ic1["aspectRatio"] == "16:9"
            assert "imageSize" not in ic1

            # size=2048x2048 -> 1:1 + 2K
            r_2k = await tc.post(
                "/v1/images/generations",
                json={"prompt": "hd icon", "size": "2048x2048"},
            )
            assert r_2k.status_code == 200
            ic2 = captured_reqs[-1].generationConfig.imageConfig
            assert ic2["aspectRatio"] == "1:1"
            assert ic2["imageSize"] == "2K"

            # size=4096x2304 -> 16:9 + 4K
            r_4k = await tc.post(
                "/v1/images/generations",
                json={"prompt": "4k scene", "size": "4096x2304"},
            )
            assert r_4k.status_code == 200
            ic3 = captured_reqs[-1].generationConfig.imageConfig
            assert ic3["aspectRatio"] == "16:9"
            assert ic3["imageSize"] == "4K"
    finally:
        app.dependency_overrides.pop(get_client, None)
        app.dependency_overrides.pop(require_api_key, None)


# ---------------------------------------------------------------------------
# Bug 10: /v1/responses empty fallback in non-stream, fake-stream, true-stream
# ---------------------------------------------------------------------------


def test_responses_nonstream_empty_returns_fallback_text():
    empty_resp = GeminiGenerateContentResponse(
        candidates=[
            GeminiCandidateResponse(
                content=GeminiContentResponse(role="model", parts=[]),
                finishReason="SAFETY",
            )
        ]
    )
    out = gemini_response_to_openai_responses(
        empty_resp, requested_model="gemini-4-neon"
    )
    assert out["status"] == "completed"
    assert out["output_text"] == EMPTY_FALLBACK_TEXT
    assert out["output"][0]["type"] == "message"
    assert out["output"][0]["content"][0]["text"] == EMPTY_FALLBACK_TEXT


def test_responses_nonstream_tool_call_only_not_overwritten_with_fallback():
    tool_resp = GeminiGenerateContentResponse(
        candidates=[
            GeminiCandidateResponse(
                content=GeminiContentResponse(
                    role="model",
                    parts=[
                        GeminiPartResponse(
                            functionCall={"name": "get_weather", "args": {"city": "BJ"}}
                        )
                    ],
                ),
                finishReason="STOP",
            )
        ]
    )
    out = gemini_response_to_openai_responses(
        tool_resp, requested_model="gemini-4-neon"
    )
    assert out["output_text"] == ""
    assert any(it["type"] == "function_call" for it in out["output"])
    assert not any(
        it["type"] == "message" and EMPTY_FALLBACK_TEXT in str(it)
        for it in out["output"]
    )


@pytest.mark.asyncio
async def test_responses_true_stream_empty_emits_fallback_text():
    from aistudio_api.api.routes_openai import _build_responses_stream_response

    async def empty_sse():
        yield 'data: {"candidates":[{"content":{"parts":[]},"finishReason":"SAFETY"}]}\n\n'

    gemini_resp = StreamingResponse(empty_sse(), media_type="text/event-stream")
    resp = _build_responses_stream_response(
        gemini_response=gemini_resp,
        requested_model="gemini-4-neon",
    )
    raw_chunks: list[str] = []
    async for chunk in resp.body_iterator:
        raw_chunks.append(
            chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
        )
    full_sse = "".join(raw_chunks)

    assert "event: response.output_text.delta" in full_sse
    assert "event: response.completed" in full_sse
    # Parse final completed event JSON
    completed_payload = None
    for block in full_sse.strip().split("\n\n"):
        if "event: response.completed" in block:
            for line in block.splitlines():
                if line.startswith("data: "):
                    completed_payload = json.loads(line[6:])
    assert completed_payload is not None
    assert completed_payload["response"]["output_text"] == EMPTY_FALLBACK_TEXT
    assert (
        completed_payload["response"]["output"][0]["content"][0]["text"]
        == EMPTY_FALLBACK_TEXT
    )


@pytest.mark.asyncio
async def test_responses_fake_stream_empty_emits_fallback_text(
    monkeypatch: pytest.MonkeyPatch,
):
    from aistudio_api.api.routes_openai import _fake_responses_stream_response
    from aistudio_api.application.enhancements import EnhancementFlags

    empty_resp = GeminiGenerateContentResponse(
        candidates=[
            GeminiCandidateResponse(
                content=GeminiContentResponse(role="model", parts=[]),
                finishReason="SAFETY",
            )
        ]
    )
    monkeypatch.setattr(
        "aistudio_api.application.api_service_gemini.generate_complete",
        AsyncMock(return_value=empty_resp),
    )
    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.model_defaults.get_configured_cache_replay_settings",
        lambda: {"enabled": False, "ttl_seconds": 600, "max_entries": 64},
    )

    req = GeminiGenerateContentRequest(
        contents=[GeminiContent(role="user", parts=[GeminiPart(text="hi")])]
    )
    resp = await _fake_responses_stream_response(
        client=MagicMock(),
        gemini_req=req,
        model_id="gemini-4-neon",
        requested_model="gemini-4-neon-假流式",
        flags=EnhancementFlags(fake_stream=True),
    )
    raw_chunks: list[str] = []
    async for chunk in resp.body_iterator:
        raw_chunks.append(
            chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
        )
    full_sse = "".join(raw_chunks)
    assert EMPTY_FALLBACK_TEXT in full_sse
    assert "event: response.completed" in full_sse


# ---------------------------------------------------------------------------
# Bug 11: TimeoutError / httpx.TimeoutException -> 504 DEADLINE_EXCEEDED
# ---------------------------------------------------------------------------


def test_classify_gemini_error_payload_timeout_returns_504():
    status, msg, grpc_status = api_service_gemini.classify_gemini_error_payload(
        TimeoutError("upstream timed out")
    )
    assert status == 504
    assert grpc_status == "DEADLINE_EXCEEDED"
    assert "timed out" in msg

    status2, _, grpc_status2 = api_service_gemini.classify_gemini_error_payload(
        httpx.ReadTimeout("read timeout")
    )
    assert status2 == 504
    assert grpc_status2 == "DEADLINE_EXCEEDED"
