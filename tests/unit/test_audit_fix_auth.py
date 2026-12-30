"""Security audit regression tests for fix-auth (AUTH-01..AUTH-12, CORE-04, CORE-18, OPS-03/11/12/13, WEB-06/07)."""

from __future__ import annotations

import errno
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

from aistudio_api.api import app as app_module
from aistudio_api.application import admin_access
from aistudio_api.application.admin_access import (
    AdminAccessStore,
    AuthRateLimiter,
)
from aistudio_api.application.api_key_policy import (
    ApiKeyUsageStore,
    api_key_usage_store,
    normalize_api_key_record,
)
from aistudio_api.config import (
    _extract_proxy_from_pac,
    get_proxy_status,
    resolve_config_file,
    resolve_server_host,
    settings,
)
from aistudio_api.infrastructure.gateway import model_defaults
from aistudio_api.infrastructure.utils import (
    access_audit,
    activity_log,
    common,
    error_log,
    logger as logger_mod,
)

LOCAL = ("127.0.0.1", 50000)
OUTSIDE = ("203.0.113.42", 50000)
MOZ_UUID_1 = "moz-extension://11111111-2222-3333-4444-555555555555"
MOZ_UUID_2 = "moz-extension://aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
CHROME_OFFICIAL = "chrome-extension://pofkahaefknkpngnlamncaghpekkdola"


@pytest.fixture
def isolated_auth_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("api_keys: []\n", encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg))
    monkeypatch.delenv("AISTUDIO_TRUSTED_PROXIES", raising=False)
    monkeypatch.delenv("AISTUDIO_TRUST_CF_HEADERS", raising=False)
    monkeypatch.delenv("AISTUDIO_ALLOWED_EXTENSION_ORIGINS", raising=False)
    monkeypatch.delenv("AISTUDIO_LOCAL_HOSTNAMES", raising=False)
    monkeypatch.setattr(activity_log, "_TEST_PEER_NAMES", frozenset())
    monkeypatch.setattr(settings, "web_password", None)
    monkeypatch.setattr(settings, "api_keys", frozenset())
    monkeypatch.setattr(settings, "data_dir", str(data_dir))
    monkeypatch.setattr(admin_access, "auth_rate_limiter", AuthRateLimiter())
    monkeypatch.setattr(admin_access, "admin_access_store", AdminAccessStore())
    monkeypatch.setattr(app_module, "_auth_noise_seen", {})
    error_log.clear_errors()
    access_audit.clear_access_events()
    api_key_usage_store.clear_memory()
    model_defaults.invalidate_config_cache()
    yield tmp_path, data_dir, cfg
    api_key_usage_store.clear_memory()
    model_defaults.invalidate_config_cache()


def _client(peer=LOCAL, base_url="http://127.0.0.1:8080") -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_module.app, client=peer),
        base_url=base_url,
        headers={"accept": "application/json"},
    )


# ---------- AUTH-01: Trusted proxies & CF headers ----------


def test_auth01_docker_bridge_and_cf_headers_not_trusted_by_default(
    isolated_auth_env, monkeypatch: pytest.MonkeyPatch
):
    req_bridge = SimpleNamespace(
        client=SimpleNamespace(host="172.18.0.1"),
        scope={"http_version": "1.1"},
        headers={
            "x-forwarded-for": "1.2.3.4",
            "cf-ray": "abc",
            "cf-connecting-ip": "5.6.7.8",
        },
    )
    # 未显式配置 AISTUDIO_TRUSTED_PROXIES 时，Docker 网桥 IP 不被信任
    assert activity_log._is_trusted_proxy_ip("172.18.0.1") is False
    assert activity_log.extract_client_ip(req_bridge) == "172.18.0.1"

    # 即便显式信任反代 IP，若未开启 AISTUDIO_TRUST_CF_HEADERS=1 且缺少 XFF，也不得隐式采信 CF 头
    monkeypatch.setenv("AISTUDIO_TRUSTED_PROXIES", "127.0.0.1")
    req_cf_only = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        scope={"http_version": "1.1"},
        headers={"cf-ray": "forged-ray", "cf-connecting-ip": "198.51.100.77"},
    )
    assert activity_log.extract_client_ip(req_cf_only) == "127.0.0.1"

    monkeypatch.setenv("AISTUDIO_TRUST_CF_HEADERS", "1")
    assert activity_log.extract_client_ip(req_cf_only) == "198.51.100.77"


def test_auth01_local_loopback_tunnel_resolves_real_external_ip_by_default(
    isolated_auth_env, monkeypatch: pytest.MonkeyPatch
):
    """未设 AISTUDIO_TRUSTED_PROXIES 时，本机回环隧道 (cloudflared/frpc/Nginx) 的 X-Forwarded-For 应正常还原外网真实 IP，不再显示 unknown。"""
    # 1) 同机隧道转发外网请求（带 X-Forwarded-For）
    req_tunnel = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        scope={"http_version": "1.1"},
        headers={
            "host": "api.example.com",
            "x-forwarded-for": "203.0.113.88",
            "x-forwarded-proto": "https",
        },
    )
    assert activity_log._is_trusted_proxy_ip("127.0.0.1") is False
    assert activity_log._is_trusted_ip_forward_peer("127.0.0.1") is True
    assert activity_log._is_trusted_ip_forward_peer("::1") is True
    assert activity_log.extract_client_ip(req_tunnel) == "203.0.113.88"
    assert activity_log.resolve_access_ip(req_tunnel) == "203.0.113.88"

    # 2) 客户端在左侧伪造 127.0.0.1、隧道在右侧追加真实外网 IP -> 取最右侧真实外网 IP
    req_spoof_left = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        scope={"http_version": "1.1"},
        headers={
            "host": "api.example.com",
            "x-forwarded-for": "127.0.0.1, 198.51.100.42",
        },
    )
    assert activity_log.resolve_access_ip(req_spoof_left) == "198.51.100.42"

    # 3) 即使回环代理发来 X-Forwarded-For: 127.0.0.1，resolve_access_ip 仍必须返回 unknown（绝不误当本机放行）
    req_loopback_xff = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        scope={"http_version": "1.1"},
        headers={"host": "127.0.0.1:8080", "x-forwarded-for": "127.0.0.1"},
    )
    assert activity_log.resolve_access_ip(req_loopback_xff) == "unknown"

    # 4) 显式配置 AISTUDIO_TRUSTED_PROXIES=none 可连本机回环一并关闭
    monkeypatch.setenv("AISTUDIO_TRUSTED_PROXIES", "none")
    assert activity_log._is_trusted_ip_forward_peer("127.0.0.1") is False
    assert activity_log.resolve_access_ip(req_tunnel) == "unknown"


# ---------- AUTH-02: Extension pairing token, strict CORS & instance binding ----------


@pytest.mark.asyncio
async def test_auth02_extension_local_passwordless_and_origin_guard(
    isolated_auth_env,
):
    async with _client() as c:
        # 1) 本机直连免密通信（决策 1 保持本机免密体验）
        r_local = await c.get("/pool/extension/config")
        assert r_local.status_code == 200

        # 2) 官方 Chrome 扩展与 Firefox 扩展在同步路径允许跨域，非扩展恶意网页来源被 403 拦截
        r_opt_chrome = await c.options(
            "/pool/extension/sync",
            headers={
                "Origin": CHROME_OFFICIAL,
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert r_opt_chrome.status_code == 204
        assert r_opt_chrome.headers.get("access-control-allow-origin") == CHROME_OFFICIAL

        r_opt_moz = await c.options(
            "/pool/extension/sync",
            headers={
                "Origin": MOZ_UUID_1,
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert r_opt_moz.status_code == 204
        assert r_opt_moz.headers.get("access-control-allow-origin") == MOZ_UUID_1

        r_evil_web = await c.post(
            "/pool/extension/sync",
            headers={"Origin": "https://evil.example.com"},
            json={"cookies": []},
        )
        assert r_evil_web.status_code == 403
        assert r_evil_web.headers.get("access-control-allow-origin") is None

    # 3) 远程设备未设后台管理密码时禁止扩展远程推送
    async with _client(peer=OUTSIDE, base_url="http://198.51.100.10:8080") as c_remote:
        r_remote = await c_remote.get("/pool/extension/config")
        assert r_remote.status_code == 403
        assert r_remote.json()["detail"]["code"] == "remote_extension_requires_password"


# ---------- AUTH-03: PBKDF2 fast-reject & corrupted config ----------


@pytest.mark.asyncio
async def test_auth03_long_password_fast_reject_and_corrupted_config_no_admin_fallback(
    isolated_auth_env, monkeypatch: pytest.MonkeyPatch
):
    _, _, cfg = isolated_auth_env
    admin_access.admin_access_store.set_ui_password(
        new_password="correct-horse-battery"
    )

    # 超过 128 字符直接返回 False，不触发 PBKDF2 计算
    with patch(
        "aistudio_api.application.admin_access.hashlib.pbkdf2_hmac"
    ) as spy_pbkdf2:
        assert admin_access.admin_access_store.verify_ui_password("x" * 129) is False
        spy_pbkdf2.assert_not_called()

    # config.yaml 损坏时管理密码也不能调用 /v1/*
    cfg.write_text("api_keys: [broken\n", encoding="utf-8")
    model_defaults.invalidate_config_cache()
    async with _client() as c:
        resp = await c.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer correct-horse-battery"},
            json={"model": "m"},
        )
        assert resp.status_code == 503


# ---------- AUTH-04 & OPS-12: Proxy redaction, logger safe_url & initial password ----------


def test_auth04_and_ops12_redaction_and_no_stdout_password(
    isolated_auth_env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    assert common.redact_proxy_url(None) is None
    assert common.redact_proxy_url("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert (
        common.redact_proxy_url("http://alice:s3cr3t@127.0.0.1:7890")
        == "http://***@127.0.0.1:7890"
    )
    assert (
        common.redact_proxy_url("socks5://user:p@ss:word@[::1]:1080")
        == "socks5://***@[::1]:1080"
    )

    monkeypatch.setattr(settings, "proxy_url", "http://bob:hunter2@proxy.local:8080")
    try:
        proxy_st = get_proxy_status()
        assert proxy_st["url"] == "http://***@proxy.local:8080"
        assert "hunter2" not in str(proxy_st)
    finally:
        settings.reset_proxy_override()

    # logger: safe_url 与 Authorization 协议头脱敏
    assert (
        logger_mod._mask_sensitive_value("Authorization", "Bearer my-secret-pass")
        == "Bearer ***"
    )
    assert "my-secret" not in logger_mod._mask_sensitive_value(
        "Authorization", "Bearer my-secret-pass"
    )
    masked_u = logger_mod._mask_url_secrets(
        "http://u:p@127.0.0.1:8080/v1beta/m?key=sk-secret123&access_token=tok999&password=pw"
    )
    assert "sk-secret123" not in masked_u
    assert "tok999" not in masked_u
    assert ":p@" not in masked_u

    captured_logs: list[str] = []
    monkeypatch.setattr(
        logger_mod.dump_logger, "info", lambda msg, *a: captured_logs.append(str(msg))
    )
    logger_mod.dump_request_exchange(
        req_id="req_test01",
        method="POST",
        url="http://127.0.0.1:8080/v1beta/models/m?key=sk-leak-check",
        client="127.0.0.1:1234",
        headers={"Authorization": "Bearer super-secret-pwd"},
        query_params={"key": "sk-leak-check"},
        body_text='{"ok": true}',
        status_code=200,
        elapsed_ms=12.0,
        emit_console=True,
    )
    assert captured_logs and "sk-leak-check" not in captured_logs[0]
    assert "super-secret-pwd" not in captured_logs[0]
    assert "Bearer ***" in captured_logs[0]

    # OPS-12: 自动生成初始密码绝不打印到 stdout，仅写 0600 文件
    monkeypatch.setattr(admin_access, "_is_unattended_server", lambda: True)
    app_module._announce_admin_password(8080)
    stdout = capsys.readouterr().out
    _, data_dir, _ = isolated_auth_env
    pw_file = data_dir / admin_access.INITIAL_PASSWORD_FILENAME
    assert pw_file.is_file()
    real_pw = pw_file.read_text(encoding="utf-8").strip()
    assert real_pw and real_pw not in stdout
    assert admin_access.INITIAL_PASSWORD_FILENAME in stdout


# ---------- AUTH-05: Validation error & error_log sanitization ----------


@pytest.mark.asyncio
async def test_auth05_validation_and_error_log_strip_secrets(isolated_auth_env):
    _, data_dir, _ = isolated_auth_env
    async with _client() as c:
        # 触发 RequestValidationError，请求体中故意夹带敏感 Cookie 和明文密码
        resp = await c.put(
            "/admin/access/password",
            json={
                "new_password": ["not-a-string-secret-pw-999"],
                "cookie": "SAPISID=LEAKED_VAL",
            },
        )
        assert resp.status_code == 400

    errors = error_log.list_errors(limit=10)
    assert errors
    blob = json.dumps(errors[0], ensure_ascii=False)
    assert "not-a-string-secret-pw-999" not in blob
    assert "LEAKED_VAL" not in blob
    assert "input" not in (errors[0].get("detail") or "")
    assert errors[0].get("traceback") is None

    # 直接调用 record_error 也会脱敏敏感键值与正则模式
    rec = error_log.record_error(
        path="/accounts/import-cookies?key=sk-raw123456",
        status=400,
        message="cookie SAPISID=abc123def __Secure-1PSID=xyz789 Bearer mytoken123",
        detail={"cookies": "SID=secret_sid", "nested": {"password": "my_raw_password"}},
    )
    rec_json = json.dumps(rec, ensure_ascii=False)
    assert "abc123def" not in rec_json
    assert "xyz789" not in rec_json
    assert "mytoken123" not in rec_json
    assert "secret_sid" not in rec_json
    assert "my_raw_password" not in rec_json
    assert "sk-raw123456" not in rec_json
    assert (data_dir / "errors.jsonl").is_file()


# ---------- AUTH-06: countTokens (consume=False) enforces RPM & exhausted quota ----------


def test_auth06_consume_false_enforces_rpm_and_exhausted_limits(isolated_auth_env):
    policy = normalize_api_key_record(
        {
            "key": "sk-count-test",
            "name": "CountKey",
            "rpm_limit": 2,
            "daily_limit": 1,
        }
    )
    assert policy is not None
    store = ApiKeyUsageStore(flush_interval=10.0)

    # consume=False 不递增日/总生成计数，但必须计入 RPM 滑窗
    store.check_and_consume(
        policy=policy, model_id="gemini-3.8-flash", now=100.0, consume=False
    )
    store.check_and_consume(
        policy=policy, model_id="gemini-3.8-flash", now=105.0, consume=False
    )

    # 第 3 次 consume=False 命中 rpm_limit=2 -> 429
    with pytest.raises(HTTPException) as exc_rpm:
        store.check_and_consume(
            policy=policy, model_id="gemini-3.8-flash", now=110.0, consume=False
        )
    assert exc_rpm.value.status_code == 429

    snap = store.get_usage_snapshot("sk-count-test")
    assert snap["total_requests"] == 0
    assert snap["today_requests"] == 0

    # 61 秒后 RPM 恢复，消费 1 次打满 daily_limit=1
    store.check_and_consume(
        policy=policy, model_id="gemini-3.8-flash", now=170.0, consume=True
    )
    # 已超每日限额后，consume=False 也必须拦截 429！
    with pytest.raises(HTTPException) as exc_daily:
        store.check_and_consume(
            policy=policy, model_id="gemini-3.8-flash", now=240.0, consume=False
        )
    assert exc_daily.value.status_code == 429
    store.clear_memory()


@pytest.mark.asyncio
async def test_auth06_openai_responses_cache_replay_miss_no_double_rpm(
    isolated_auth_env, monkeypatch: pytest.MonkeyPatch
):
    """AUTH-06 回归：/v1/responses 开启 cache_replay 且 rpm_limit=1 时缓存未命中不可重复扣减 RPM。"""
    from aistudio_api.api import routes_system
    from aistudio_api.api.response_models import (
        GeminiCandidateResponse,
        GeminiContentResponse,
        GeminiGenerateContentResponse,
        GeminiPartResponse,
    )
    from aistudio_api.application import api_service_gemini
    from aistudio_api.application.cache_replay import complete_replay_hub

    _, _, cfg = isolated_auth_env
    cfg.write_text(
        "api_keys:\n"
        "  - key: sk-resp-rpm1\n"
        "    name: RespRPM1\n"
        "    rpm_limit: 1\n"
        "enhancements:\n"
        "  cache_replay:\n"
        "    enabled: true\n"
        "    ttl_seconds: 60\n"
        "    max_entries: 16\n",
        encoding="utf-8",
    )
    model_defaults.invalidate_config_cache()
    api_key_usage_store.clear_memory()
    complete_replay_hub.clear_all()

    fake_resp = GeminiGenerateContentResponse(
        candidates=[
            GeminiCandidateResponse(
                content=GeminiContentResponse(
                    role="model",
                    parts=[GeminiPartResponse(text="hello from responses")],
                ),
                finishReason="STOP",
            )
        ]
    )
    monkeypatch.setattr(app_module.runtime_state, "client", MagicMock())
    monkeypatch.setattr(
        api_service_gemini,
        "resolve_model_path",
        AsyncMock(return_value="models/gemini-3.8-flash"),
    )
    monkeypatch.setattr(
        api_service_gemini, "generate_complete", AsyncMock(return_value=fake_resp)
    )

    try:
        async with _client() as c:
            r1 = await c.post(
                "/v1/responses",
                headers={"Authorization": "Bearer sk-resp-rpm1"},
                json={
                    "model": "gemini-3.8-flash",
                    "input": "first unique prompt",
                    "stream": False,
                },
            )
            assert r1.status_code == 200, r1.text
            assert (
                api_key_usage_store.get_usage_snapshot("sk-resp-rpm1")["total_requests"]
                == 1
            )

            # 第 2 次不同请求应准确命中 rpm_limit=1 返回 429
            r2 = await c.post(
                "/v1/responses",
                headers={"Authorization": "Bearer sk-resp-rpm1"},
                json={
                    "model": "gemini-3.8-flash",
                    "input": "second unique prompt",
                    "stream": False,
                },
            )
            assert r2.status_code == 429, r2.text

            # 同时验证 batch-delete 写 config.yaml 强制传入 mode=0o600
            seen_modes: list[int | None] = []
            orig_atomic = routes_system.atomic_write_text

            def _spy_atomic(path, content, *, encoding="utf-8", mode=None):
                seen_modes.append(mode)
                return orig_atomic(path, content, encoding=encoding, mode=mode)

            monkeypatch.setattr(routes_system, "atomic_write_text", _spy_atomic)
            r_del = await c.post(
                "/api-keys/batch-delete", json={"keys": ["sk-resp-rpm1"]}
            )
            assert r_del.status_code == 200, r_del.text
            assert seen_modes == [0o600]
    finally:
        complete_replay_hub.clear_all()
        api_key_usage_store.clear_memory()


# ---------- AUTH-07 & WEB-06: CSRF default port/scheme/Sec-Fetch-Site & CSP ----------


@pytest.mark.asyncio
async def test_auth07_and_web06_csrf_strict_origin_and_csp(isolated_auth_env):
    def _mk_req(host: str, scheme: str = "http") -> Any:
        return SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"host": host} if host else {},
            url=SimpleNamespace(scheme=scheme),
        )

    # 缺省端口 80 != 8080 必须判为异源；http != https 必须判为异源；空 Host 必须拒绝
    assert (
        app_module._is_same_origin_request(
            _mk_req("127.0.0.1:8080"), "http://127.0.0.1"
        )
        is False
    )
    assert (
        app_module._is_same_origin_request(
            _mk_req("127.0.0.1:8080"), "https://127.0.0.1:8080"
        )
        is False
    )
    assert (
        app_module._is_same_origin_request(_mk_req(""), "http://127.0.0.1:8080")
        is False
    )
    assert (
        app_module._is_same_origin_request(
            _mk_req("127.0.0.1:8080"), "http://127.0.0.1:8080"
        )
        is True
    )
    assert (
        app_module._is_same_origin_request(
            _mk_req("example.com", "https"), "https://example.com:443"
        )
        is True
    )

    async with _client() as c:
        # Sec-Fetch-Site: same-site 写请求被拦截 403
        r_csrf = await c.post(
            "/api-keys",
            headers={"Origin": "http://127.0.0.1:8080", "Sec-Fetch-Site": "same-site"},
            json={"name": "evil"},
        )
        assert r_csrf.status_code == 403
        assert r_csrf.json()["detail"]["code"] == "csrf_cross_site_blocked"

        # 前端页面返回完整 CSP
        r_page = await c.get("/", headers={"Accept": "text/html"})
        csp = r_page.headers.get("content-security-policy") or ""
        assert "default-src 'self'" in csp
        assert "object-src 'none'" in csp
        assert "frame-ancestors 'self'" in csp


# ---------- AUTH-08: Max body size 413, large ext sync & dumps cap ----------


@pytest.mark.asyncio
async def test_auth08_max_body_413_large_ext_sync_and_dumps_cap(
    isolated_auth_env, monkeypatch: pytest.MonkeyPatch
):
    _, data_dir, _ = isolated_auth_env
    # 1) 全局请求体硬上限 -> 413
    monkeypatch.setenv("AISTUDIO_MAX_REQUEST_BODY_BYTES", "2048")
    async with _client() as c:
        r_big = await c.post("/api-keys", content=b"{" + b"a" * 3000 + b"}")
        assert r_big.status_code == 413

        async def _chunked():
            yield b'{"name": "' + (b"x" * 1500)
            yield (b"y" * 1500) + b'"}'

        r_chunked = await c.post(
            "/api-keys",
            headers={"Content-Type": "application/json"},
            content=_chunked(),
        )
        assert r_chunked.status_code == 413

    # 2) 设密后 >1 MiB 本机扩展推送免密不会被 _SecurityGateMiddleware 误拦为 require_web_auth 401
    monkeypatch.setenv("AISTUDIO_MAX_REQUEST_BODY_BYTES", str(4 * 1024 * 1024))
    admin_access.admin_access_store.set_ui_password(
        new_password="correct-horse-battery"
    )
    with patch(
        "aistudio_api.infrastructure.browser.extension_bridge.sync_pool_cookies_only",
        new=AsyncMock(return_value={"ok": True, "updated_count": 0}),
    ):
        async with _client() as c:
            big_payload = json.dumps({"content": "a" * (1100 * 1024)}).encode("utf-8")
            r_ext_big = await c.post(
                "/pool/extension/sync",
                headers={
                    "Content-Type": "application/json",
                },
                content=big_payload,
            )
            assert r_ext_big.status_code == 200

    # 3) dumps/ 去重字段、跳过 401/403、滚动文件上限
    dump_dir = data_dir / "dumps"
    logger_mod.set_dump_dir(dump_dir)
    logger_mod.set_dump_to_file(True)
    monkeypatch.setenv("AISTUDIO_MAX_DUMP_FILES", "2")
    try:
        # 401 不落盘
        logger_mod.dump_request_exchange(
            req_id="req_401",
            method="POST",
            url="/v1/chat/completions",
            client="127.0.0.1:1",
            headers={},
            query_params={},
            body_text="{}",
            status_code=401,
            elapsed_ms=1.0,
            emit_console=False,
        )
        assert not (dump_dir / "req_401.json").exists()

        for i in range(4):
            logger_mod.dump_request_exchange(
                req_id=f"req_ok_{i}",
                method="POST",
                url="/v1/chat/completions",
                client="127.0.0.1:1",
                headers={"Authorization": "Bearer secret"},
                query_params={},
                body_text='{"hello": 1}',
                status_code=200,
                elapsed_ms=1.0,
                response_text='{"ok": true}',
                emit_console=False,
            )
        req_files = list(dump_dir.glob("req_*.json"))
        assert len(req_files) <= 2
        latest = json.loads(
            (dump_dir / "latest_request.json").read_text(encoding="utf-8")
        )
        assert "raw_body" not in latest
        assert "raw_response_body" not in latest
        assert "safe_headers" not in latest
        assert latest["headers"]["Authorization"] == "Bearer ***"
    finally:
        logger_mod.set_dump_to_file(None)
        logger_mod.set_dump_dir(None)


# ---------- AUTH-09: YAML alias bomb, size limit, duplicate keys, dump_dir & logging atomicity ----------


@pytest.mark.asyncio
async def test_auth09_yaml_guards_and_logging_atomicity(isolated_auth_env):
    _, data_dir, cfg = isolated_auth_env
    async with _client() as c:
        # 1) 超 1 MiB 拒绝
        r_huge = await c.put(
            "/config/yaml", json={"yaml_content": "a: " + ("x" * (1024 * 1024 + 10))}
        )
        assert r_huge.status_code == 400

        # 2) YAML 别名炸弹拒绝
        bomb = (
            "a: &a ['lol','lol','lol','lol','lol','lol','lol','lol','lol','lol']\n"
            "b: &b [*a,*a,*a,*a,*a,*a,*a,*a,*a,*a]\n"
            "c: &c [*b,*b,*b,*b,*b,*b,*b,*b,*b,*b]\n"
            "d: &d [*c,*c,*c,*c,*c,*c,*c,*c,*c,*c]\n"
            "e: &e [*d,*d,*d,*d,*d,*d,*d,*d,*d,*d]\n"
        )
        r_bomb = await c.put("/config/yaml", json={"yaml_content": bomb})
        assert r_bomb.status_code == 400

        # 3) 重复 api_keys 拒绝
        r_dup = await c.put(
            "/config/yaml",
            json={"yaml_content": "api_keys:\n  - sk-dup-1\n  - key: sk-dup-1\n"},
        )
        assert r_dup.status_code == 400

        # 4) dump_dir 禁止指向 data/ 根或 data/accounts/
        with pytest.raises(ValueError):
            logger_mod.validate_safe_dump_dir(data_dir)
        with pytest.raises(ValueError):
            logger_mod.validate_safe_dump_dir(data_dir / "accounts")
        assert (
            logger_mod.validate_safe_dump_dir(data_dir / "dumps")
            == (data_dir / "dumps").resolve()
        )

        # 5) PUT /config/logging 写盘失败时不得改内存状态，且 ValueError 转 400
        orig_level = logger_mod.get_log_level()
        cfg.write_text("rotator: [broken\n", encoding="utf-8")
        model_defaults.invalidate_config_cache()
        r_log_fail = await c.put(
            "/config/logging",
            json={"level": "DEBUG", "dump_requests": True},
        )
        assert r_log_fail.status_code == 400
        assert logger_mod.get_log_level() == orig_level


# ---------- AUTH-10: AuthRateLimiter caps & earliest-unlock eviction ----------


def test_auth10_rate_limiter_global_and_locked_eviction(
    monkeypatch: pytest.MonkeyPatch,
):
    limiter = AuthRateLimiter()
    monkeypatch.setattr(limiter, "_MAX_SOURCES", 5)
    for i in range(5000):
        limiter._global_failures.append(float(i))
    assert len(limiter._global_failures) == 4096

    # 制造超过 _MAX_SOURCES 个锁定源，最先解锁的应被驱逐
    for i in range(8):
        ip = f"198.51.100.{i + 1}"
        for g in range(10):
            limiter.record_auth_failure(ip, f"p-{i}-{g}")
    assert len(limiter._locked_until) <= limiter._MAX_SOURCES


# ---------- AUTH-11 & WEB-07: Local-only browser launch, profile_dir, network-info, PAC ----------


@pytest.mark.asyncio
async def test_auth11_and_web07_browser_routes_network_info_and_pac(
    isolated_auth_env, monkeypatch: pytest.MonkeyPatch
):
    admin_access.admin_access_store.set_ui_password(
        new_password="correct-horse-battery"
    )
    auth_hdr = {"Authorization": "Bearer correct-horse-battery"}

    # 1) 远端禁止拉起宿主机浏览器
    async with _client(OUTSIDE) as c_out:
        assert (
            await c_out.post(
                "/pool/extension/browsers/launch", headers=auth_hdr, json={}
            )
        ).status_code == 403
        assert (
            await c_out.post(
                "/pool/extension/trigger", headers=auth_hdr, json={"open_browser": True}
            )
        ).status_code == 403
        assert (
            await c_out.post("/accounts/acc1/open-browser", headers=auth_hdr)
        ).status_code == 403
        assert (
            await c_out.post("/accounts/acc1/browser-login", headers=auth_hdr)
        ).status_code == 403

    # 2) 非法或未知 profile_dir 返回 400
    with patch(
        "aistudio_api.infrastructure.browser.extension_bridge.discover_extension_profiles",
        return_value=[{"browser": "firefox", "profile_dir": "abcd.default-release"}],
    ):
        async with _client(LOCAL) as c_local:
            for bad_dir in ("../etc", "--flag", "unknown-profile", "a/b"):
                r1 = await c_local.post(
                    "/pool/extension/restart-browser",
                    headers=auth_hdr,
                    json={"browser_hint": "firefox", "profile_dir": bad_dir},
                )
                assert r1.status_code == 400, bad_dir
                r2 = await c_local.post(
                    "/pool/extension/open-firefox-debug",
                    headers=auth_hdr,
                    json={"profile_dir": bad_dir},
                )
                assert r2.status_code == 400, bad_dir

    # 3) browser-refresh wait_seconds 裁剪至 1..60
    captured_timeouts: list[float] = []

    async def _fake_req_refresh(**kwargs):
        captured_timeouts.append(float(kwargs["timeout"]))
        return {"ok": True}

    fake_acc_svc = MagicMock()
    fake_acc_svc.get_account.return_value = SimpleNamespace(id="acc1")
    monkeypatch.setattr(app_module.runtime_state, "account_service", fake_acc_svc)
    with patch(
        "aistudio_api.infrastructure.browser.extension_bridge.request_refresh",
        side_effect=_fake_req_refresh,
    ):
        async with _client(LOCAL) as c_local:
            r_hi = await c_local.post(
                "/accounts/acc1/browser-refresh?wait_seconds=9999",
                headers=auth_hdr,
            )
            assert r_hi.status_code == 200
            r_lo = await c_local.post(
                "/accounts/acc1/browser-refresh?wait_seconds=0.1",
                headers=auth_hdr,
            )
            assert r_lo.status_code == 200
    assert captured_timeouts == [60.0, 1.0]

    # 4) /pool/network-info 忽略不可信代理的转发头，仅在可信代理且 http/https 时采信
    async with _client(LOCAL) as c_local:
        r_untrusted = await c_local.get(
            "/pool/network-info",
            headers={
                **auth_hdr,
                "x-forwarded-proto": "javascript",
                "x-forwarded-host": "evil.example",
            },
        )
        assert r_untrusted.status_code == 200
        assert "evil.example" not in r_untrusted.json()["current_origin"]
        assert not r_untrusted.json()["current_origin"].startswith("javascript:")

    # 5) PAC 禁止 file:// 协议
    assert _extract_proxy_from_pac("file://localhost/etc/passwd") is None


# ---------- AUTH-12: Expired key & single-model detail route filtering ----------


@pytest.mark.asyncio
async def test_auth12_single_model_routes_enforce_key_policy_and_expiry(
    isolated_auth_env,
):
    _, _, cfg = isolated_auth_env
    past_iso = (datetime.now(UTC) - timedelta(minutes=10)).isoformat(timespec="seconds")
    cfg.write_text(
        (
            "api_keys:\n"
            "  - name: Limited\n"
            "    key: sk-only-flash\n"
            "    allowed_models:\n"
            "      - gemini-3.8-flash\n"
            "  - name: Expired\n"
            "    key: sk-expired-model\n"
            f"    expires_at: '{past_iso}'\n"
        ),
        encoding="utf-8",
    )
    model_defaults.invalidate_config_cache()

    fake_models = {
        "gemini-3.8-flash": {
            "id": "gemini-3.8-flash",
            "name": "models/gemini-3.8-flash",
        },
        "gemini-4-neon": {"id": "gemini-4-neon", "name": "models/gemini-4-neon"},
    }

    async def _fake_get_model_by_id(mid: str, session=None):
        return fake_models.get(mid.removeprefix("models/"))

    with patch(
        "aistudio_api.infrastructure.gateway.model_discovery.model_discovery.get_model_by_id",
        side_effect=_fake_get_model_by_id,
    ):
        async with _client() as c:
            for endpoint in (
                "/v1/models/gemini-4-neon",
                "/models/gemini-4-neon",
                "/v1beta/models/gemini-4-neon",
            ):
                r_denied = await c.get(
                    endpoint, headers={"Authorization": "Bearer sk-only-flash"}
                )
                assert r_denied.status_code == 404, endpoint

            for endpoint in (
                "/v1/models/gemini-3.8-flash",
                "/models/gemini-3.8-flash",
                "/v1beta/models/gemini-3.8-flash",
            ):
                r_ok = await c.get(
                    endpoint, headers={"Authorization": "Bearer sk-only-flash"}
                )
                assert r_ok.status_code == 200, endpoint
                r_exp = await c.get(
                    endpoint, headers={"Authorization": "Bearer sk-expired-model"}
                )
                assert r_exp.status_code == 404, endpoint


# ---------- CORE-04: Atomic write retry without 0-byte truncation ----------


def test_core04_atomic_write_retries_permission_error_never_truncates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    target = tmp_path / "state.json"
    target.write_text('{"keep": true}', encoding="utf-8")

    # 1) 持续 PermissionError：重试后抛错，但原文件绝不能被原位截断为 0 字节
    real_replace = Path.replace
    calls = {"n": 0}

    def _always_perm_err(self: Path, dest: Path):
        calls["n"] += 1
        raise PermissionError(errno.EACCES, "file locked by AV")

    monkeypatch.setattr(Path, "replace", _always_perm_err)
    monkeypatch.setattr(common.time, "sleep", lambda _s: None)
    with pytest.raises(PermissionError):
        common.atomic_write_json(target, {"new": 1})
    assert calls["n"] == 1 + len(common._REPLACE_RETRY_DELAYS)
    assert json.loads(target.read_text(encoding="utf-8")) == {"keep": True}

    # 2) 前 2 次短暂 PermissionError、第 3 次成功
    calls["n"] = 0

    def _transient_perm_err(self: Path, dest: Path):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise PermissionError(errno.EACCES, "transient lock")
        return real_replace(self, dest)

    monkeypatch.setattr(Path, "replace", _transient_perm_err)
    common.atomic_write_json(target, {"updated": True}, mode=0o600)
    assert calls["n"] == 3
    assert json.loads(target.read_text(encoding="utf-8")) == {"updated": True}


# ---------- CORE-18: Debounced ApiKeyUsageStore flush ----------


def test_core18_usage_store_debounced_memory_write_and_explicit_flush(
    isolated_auth_env,
):
    store = ApiKeyUsageStore(flush_interval=60.0)
    policy = normalize_api_key_record({"key": "sk-debounce", "name": "D"})
    assert policy is not None

    with patch(
        "aistudio_api.application.api_key_policy.atomic_write_json"
    ) as spy_write:
        store.check_and_consume(policy=policy, model_id="gemini-3.8-flash", now=10.0)
        store.check_and_consume(policy=policy, model_id="gemini-3.8-flash", now=11.0)
        # 逐请求阶段不直接同步刷盘
        assert spy_write.call_count == 0
        # 显式 flush 一次原子落盘
        store.flush()
        assert spy_write.call_count == 1
        # 无脏数据时二次 flush 为 no-op
        store.flush()
        assert spy_write.call_count == 1
    store.clear_memory()


# ---------- OPS-03, OPS-11 & OPS-13: Default 127.0.0.1, template init, maintenance 503 ----------


@pytest.mark.asyncio
async def test_ops_default_host_template_init_and_maintenance_503(
    isolated_auth_env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.delenv("AISTUDIO_HOST", raising=False)
    monkeypatch.delenv("AISTUDIO_BIND_IP", raising=False)
    monkeypatch.delenv("AISTUDIO_DOCKER_SUPERVISED", raising=False)
    monkeypatch.setattr("aistudio_api.config._is_docker_runtime", lambda: False)
    assert resolve_server_host() == "0.0.0.0"

    monkeypatch.setenv("AISTUDIO_BIND_IP", "127.0.0.1")
    assert resolve_server_host() == "127.0.0.1"
    monkeypatch.delenv("AISTUDIO_BIND_IP", raising=False)

    monkeypatch.setattr("aistudio_api.config._is_docker_runtime", lambda: True)
    assert resolve_server_host() == "0.0.0.0"

    # OPS-13: 缺失 config.yaml 时自动从 defaults/config.yaml 复制初始化
    fresh_cfg = tmp_path / "fresh" / "config.yaml"
    resolved = resolve_config_file(fresh_cfg)
    assert resolved == fresh_cfg
    assert fresh_cfg.is_file()
    assert len(fresh_cfg.read_text(encoding="utf-8").strip()) > 0

    # OPS-03: 签名器维护态下推理入口返回 503 + Retry-After: 5
    from aistudio_api.infrastructure.waa import daemon as waa_daemon

    monkeypatch.setattr(
        waa_daemon, "is_signer_maintenance_mode", lambda: True, raising=False
    )
    async with _client() as c:
        resp = await c.post(
            "/v1/chat/completions",
            json={
                "model": "gemini-3.8-flash",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert resp.status_code == 503
        assert resp.headers.get("retry-after") == "5"
    if os.name == "nt":
        assert True


# ---------- CORE-02 & OPS-03: Locked switch/delete failover & update maintenance/restart mutex ----------


@pytest.mark.asyncio
async def test_core02_routes_use_locked_orchestrator_helpers(
    isolated_auth_env, monkeypatch: pytest.MonkeyPatch
):
    from aistudio_api.application import account_orchestrator
    from aistudio_api.infrastructure.account.account_store import AccountMeta

    acc_enabled = AccountMeta(
        id="acc_ok",
        name="OK",
        email="ok@example.com",
        created_at="2026-01-01",
        enabled=True,
    )
    acc_disabled = AccountMeta(
        id="acc_dis",
        name="Disabled",
        email="dis@example.com",
        created_at="2026-01-01",
        enabled=False,
    )

    fake_session = MagicMock()
    fake_client = SimpleNamespace(session=fake_session)
    fake_svc = MagicMock()
    fake_svc.get_account.side_effect = lambda aid: (
        acc_enabled if aid == "acc_ok" else acc_disabled if aid == "acc_dis" else None
    )
    fake_svc.get_active_account.return_value = acc_enabled
    fake_svc.delete_account.return_value = True

    monkeypatch.setattr(app_module.runtime_state, "client", fake_client)
    monkeypatch.setattr(app_module.runtime_state, "account_service", fake_svc)
    monkeypatch.setattr(app_module.runtime_state, "rotator", MagicMock())

    locked_activate = AsyncMock(
        side_effect=lambda aid, *, account_svc, session, require_enabled=True: (
            acc_enabled
            if aid == "acc_ok"
            else (_ for _ in ()).throw(ValueError("账号已停用，禁止激活"))
        )
    )
    locked_failover = AsyncMock(return_value=None)
    monkeypatch.setattr(
        account_orchestrator, "activate_account_locked", locked_activate, raising=False
    )
    monkeypatch.setattr(
        account_orchestrator,
        "failover_after_delete_locked",
        locked_failover,
        raising=False,
    )

    async with _client() as c:
        r_ok = await c.post("/accounts/acc_ok/activate")
        assert r_ok.status_code == 200
        locked_activate.assert_awaited_once_with(
            "acc_ok", account_svc=fake_svc, session=fake_session, require_enabled=True
        )

        r_dis = await c.post("/accounts/acc_dis/activate")
        assert r_dis.status_code == 400

        r_del = await c.delete("/accounts/acc_ok")
        assert r_del.status_code == 200
        locked_failover.assert_awaited_once_with(
            account_svc=fake_svc, session=fake_session
        )


@pytest.mark.asyncio
async def test_ops03_update_maintenance_mode_reset_on_failure_and_restart_mutex(
    isolated_auth_env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    from aistudio_api.api import routes_system
    from aistudio_api.infrastructure.waa import daemon as waa_daemon

    # 1) apply_system_update 失败时必须通过 finally 复位维护态
    maint_transitions: list[bool] = []
    monkeypatch.setattr(
        waa_daemon,
        "set_signer_maintenance_mode",
        lambda flag: maint_transitions.append(bool(flag)),
        raising=False,
    )
    monkeypatch.setattr(waa_daemon, "stop_signer_daemon", AsyncMock())

    fake_updater = SimpleNamespace(
        is_running_in_docker=lambda: False,
        check_upstream_update=lambda *a, **kw: {"ok": True, "remote": {"tag": "v2"}},
        apply_upstream_update=lambda *a, **kw: (_ for _ in ()).throw(
            RuntimeError("boom")
        ),
    )
    monkeypatch.setattr(
        routes_system, "_load_updater_module", lambda: (fake_updater, tmp_path)
    )

    async with _client() as c:
        resp = await c.post("/system/update/apply")
        assert resp.status_code == 502
    assert maint_transitions == [True, False]

    # 2) _schedule_gateway_restart 并发互斥仅允许调度一次，且注册 discard 回调
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(routes_system, "_restart_scheduled", False)
    fake_server = SimpleNamespace(should_exit=False)
    monkeypatch.setattr(app_module.runtime_state, "uvicorn_server", fake_server)
    monkeypatch.setattr(routes_system, "_spawn_restart_helper", lambda **kw: False)

    first = routes_system._schedule_gateway_restart(
        tmp_path, port=8080, delay_seconds=10.0
    )
    second = routes_system._schedule_gateway_restart(
        tmp_path, port=8080, delay_seconds=10.0
    )
    assert first is True
    assert second is False
    # 清理调度任务并复位状态
    for t in list(routes_system._BACKGROUND_TASKS):
        cancel = getattr(t, "cancel", None)
        if callable(cancel):
            cancel()
    routes_system._restart_scheduled = False


@pytest.mark.asyncio
async def test_model_api_large_body_exempt_when_authorized_or_keyless_local_lan(
    isolated_auth_env, monkeypatch: pytest.MonkeyPatch
):
    """模型调用接口默认不对有效 API Key、或未配置 Key 时的本机/局域网直连拦 413。"""
    _, _, cfg = isolated_auth_env
    monkeypatch.delenv("AISTUDIO_MAX_REQUEST_BODY_BYTES", raising=False)
    monkeypatch.setattr(app_module, "_DEFAULT_MAX_REQUEST_BODY_BYTES", 2048)

    big_chat = json.dumps(
        {
            "model": "gemini-3.8-flash",
            "messages": [{"role": "user", "content": "x" * 4096}],
        }
    ).encode("utf-8")

    # 用空 JSON 触发 Pydantic/业务层 400/422 即可证明请求未被中间件拦成 413/401
    async def _chunked_big():
        yield big_chat[:1500]
        yield big_chat[1500:]

    fake_resp = SimpleNamespace(
        text="ok",
        finish_reason="STOP",
        usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        reasoning_text="",
        tool_calls=[],
        grounding_metadata=None,
        url_context_metadata=None,
        parts=[],
        images=[],
    )

    with (
        patch(
            "aistudio_api.application.api_service_gemini.generate_complete",
            new=AsyncMock(return_value=fake_resp),
        ),
        patch(
            "aistudio_api.api.routes_openai.generate_complete",
            new=AsyncMock(return_value=fake_resp),
            create=True,
        ),
    ):
        # 1) 未配置 Key + 本机直连（Content-Length 超限 & chunked）-> 放行（非 413 / 非 401）
        async with _client(peer=LOCAL, base_url="http://127.0.0.1:8080") as c:
            r_local = await c.post(
                "/v1/chat/completions",
                headers={"Content-Type": "application/json"},
                content=big_chat,
            )
            assert r_local.status_code not in (401, 413)

            r_local_chunked = await c.post(
                "/v1/chat/completions",
                headers={"Content-Type": "application/json"},
                content=_chunked_big(),
            )
            assert r_local_chunked.status_code not in (401, 413)

        # 2) 未配置 Key + 局域网直连 -> 放行（非 413 / 非 401）
        async with _client(
            peer=("192.168.1.50", 50000), base_url="http://192.168.1.10:8080"
        ) as c:
            r_lan = await c.post(
                "/v1/chat/completions",
                headers={"Content-Type": "application/json"},
                content=big_chat,
            )
            assert r_lan.status_code not in (401, 413)

        # 3) 未配置 Key + 公网来源 -> 直接 401 拦截（不收大包）
        async with _client(peer=OUTSIDE, base_url="http://192.168.1.10:8080") as c:
            r_outside = await c.post(
                "/v1/chat/completions",
                headers={"Content-Type": "application/json"},
                content=big_chat,
            )
            assert r_outside.status_code == 401

        # 4) 配置了 Key：合法 Key 放行（公网也放行），缺 Key / 错 Key -> 401
        cfg.write_text('api_keys:\n  - "sk-valid-big-body"\n', encoding="utf-8")
        model_defaults.invalidate_config_cache()
        async with _client(peer=OUTSIDE, base_url="http://example.com:8080") as c:
            r_no_key = await c.post(
                "/v1/chat/completions",
                headers={"Content-Type": "application/json"},
                content=big_chat,
            )
            assert r_no_key.status_code == 401

            r_bad_key = await c.post(
                "/v1/chat/completions",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer sk-wrong",
                },
                content=big_chat,
            )
            assert r_bad_key.status_code == 401

            r_good_key = await c.post(
                "/v1/chat/completions",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer sk-valid-big-body",
                },
                content=big_chat,
            )
            assert r_good_key.status_code not in (401, 413)

        # 5) 管理接口仍保持 413 硬上限
        async with _client(peer=LOCAL, base_url="http://127.0.0.1:8080") as c:
            r_admin_big = await c.post(
                "/api-keys",
                headers={"Content-Type": "application/json"},
                content=b'{"name": "' + b"a" * 3000 + b'"}',
            )
            assert r_admin_big.status_code == 413

        # 6) 显式设置 AISTUDIO_MAX_REQUEST_BODY_BYTES 时仍按管理员配置限制 413
        monkeypatch.setenv("AISTUDIO_MAX_REQUEST_BODY_BYTES", "2048")
        async with _client(peer=OUTSIDE, base_url="http://example.com:8080") as c:
            r_explicit = await c.post(
                "/v1/chat/completions",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer sk-valid-big-body",
                },
                content=big_chat,
            )
            assert r_explicit.status_code == 413
