"""v2026.12.31.1 反馈 13 项 BUG 复现与修复防回归测试 + 跨平台开机自启动测试。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

from aistudio_api.api import app as app_module
from aistudio_api.application import admin_access
from aistudio_api.application.admin_access import AdminAccessStore, AuthRateLimiter
from aistudio_api.application.api_key_policy import (
    ApiKeyUsageStore,
    api_key_usage_store,
    enforce_api_key_policy,
)
from aistudio_api.application.chat_service import encode_schema_to_wire
from aistudio_api.application.openai_compat import sanitize_json_schema_for_gemini
from aistudio_api.config import settings
from aistudio_api.infrastructure.gateway import model_defaults
from aistudio_api.infrastructure.utils import (
    activity_log,
    attempt_context,
    autostart,
    error_log,
    storage_cleanup as sc,
)


# ---------------------------------------------------------------------------
# BUG 1 & BUG 2: HTTPS 反代/隧道 CSRF 403 + Docker 网桥误锁 429
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug1_https_reverse_proxy_same_origin_and_403_hint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("AISTUDIO_TRUSTED_PROXIES", raising=False)
    monkeypatch.setattr(activity_log, "_TEST_PEER_NAMES", frozenset())

    # 1) 同机回环代理（未配 AISTUDIO_TRUSTED_PROXIES）携带 X-Forwarded-Proto: https -> 放行同源
    req_local_https = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"host": "panel.example.com", "x-forwarded-proto": "https"},
        url=SimpleNamespace(scheme="http"),
    )
    assert (
        app_module._is_same_origin_request(req_local_https, "https://panel.example.com")
        is True
    )
    # 跨站恶意 Origin 依然被拒绝
    assert (
        app_module._is_same_origin_request(req_local_https, "https://evil.example.com")
        is False
    )

    # 2) Docker 桥接容器网桥代理（未配 AISTUDIO_TRUSTED_PROXIES）携带 X-Forwarded-Proto: https -> 放行同源
    monkeypatch.setattr(activity_log, "_is_docker_bridge_ip", lambda addr: str(addr) == "172.18.0.1")
    req_docker_https = SimpleNamespace(
        client=SimpleNamespace(host="172.18.0.1"),
        headers={"host": "panel.example.com", "x-forwarded-proto": "https"},
        url=SimpleNamespace(scheme="http"),
    )
    assert (
        app_module._is_same_origin_request(req_docker_https, "https://panel.example.com")
        is True
    )

    # 3) 外部不可信 IP 伪造 X-Forwarded-Proto: https -> 拒绝并返回含 AISTUDIO_TRUSTED_PROXIES 指引的 403
    monkeypatch.setattr(activity_log, "_is_docker_bridge_ip", lambda addr: False)
    transport = httpx.ASGITransport(app=app_module.app, client=("203.0.113.99", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://panel.example.com") as c:
        r = await c.post(
            "/api-keys",
            headers={
                "Origin": "https://panel.example.com",
                "X-Forwarded-Proto": "https",
            },
            json={"name": "test"},
        )
        assert r.status_code == 403
        assert "AISTUDIO_TRUSTED_PROXIES" in r.json()["detail"]["message"]

    # 4) docker-compose.yml 不再将 AISTUDIO_TRUSTED_PROXIES 锁死为 127.0.0.1,::1
    proj_root = Path(__file__).resolve().parents[2]
    dc = (proj_root / "docker-compose.yml").read_text(encoding="utf-8")
    assert "AISTUDIO_TRUSTED_PROXIES=${AISTUDIO_TRUSTED_PROXIES:-}" in dc


@pytest.mark.asyncio
async def test_bug2_docker_bridge_proxy_isolates_rate_limit_by_real_client_ip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Docker 网桥转发下，攻击者输错密码触发 429 不得连坐真实管理员 IP。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text("api_keys: []\n", encoding="utf-8")
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg))
    monkeypatch.delenv("AISTUDIO_TRUSTED_PROXIES", raising=False)
    monkeypatch.setattr(settings, "data_dir", str(data_dir))
    monkeypatch.setattr(settings, "web_password", "AdminSecret#2027")
    monkeypatch.setattr(activity_log, "_TEST_PEER_NAMES", frozenset())
    monkeypatch.setattr(activity_log, "_is_docker_bridge_ip", lambda addr: str(addr) == "172.18.0.1")
    monkeypatch.setattr(admin_access, "auth_rate_limiter", AuthRateLimiter())
    monkeypatch.setattr(admin_access, "admin_access_store", AdminAccessStore())
    model_defaults.invalidate_config_cache()

    transport = httpx.ASGITransport(app=app_module.app, client=("172.18.0.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://panel.example.com") as c:
        # 攻击者 198.51.100.77 连续猜不同错误密码直到触发 429
        hit_429 = False
        for i in range(15):
            r_bad = await c.get(
                "/config",
                headers={
                    "Host": "panel.example.com",
                    "Authorization": f"Bearer wrong-password-{i}",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-For": "127.0.0.1, 198.51.100.77",
                },
            )
            if r_bad.status_code == 429:
                hit_429 = True
                break
        assert hit_429 is True

        # 管理员 203.0.113.55 通过同一个 Docker 网桥带正确密码访问 -> 200 成功
        r_admin = await c.get(
            "/config",
            headers={
                "Host": "panel.example.com",
                "Authorization": "Bearer AdminSecret#2027",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-For": "203.0.113.55",
            },
        )
        assert r_admin.status_code == 200, r_admin.text


# ---------------------------------------------------------------------------
# BUG 3: 浏览器扩展换网关地址时禁止把旧密码发给新地址
# ---------------------------------------------------------------------------


def test_bug3_extension_blocks_reusing_old_password_on_new_gateway_url() -> None:
    proj_root = Path(__file__).resolve().parents[2]
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    # 用真实 Node 模拟扩展 background.js 环境，验证换地址留空密码绝不向新地址发请求
    js_harness = r"""
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const bgPath = process.argv[1];
const code = fs.readFileSync(bgPath, 'utf8');

const storageData = {
  baseUrl: 'https://gateway-a.example.com',
  remotePassword: 'SUPER_SECRET_A_PASSWORD',
  instanceId: 'inst_test_1',
  browserLabel: 'TestBrowser',
};
const fetchCalls = [];
let messageListener = null;

const chromeMock = {
  runtime: {
    onMessage: { addListener(fn) { messageListener = fn; } },
    onInstalled: { addListener() {} },
    onStartup: { addListener() {} },
    id: 'test-ext',
  },
  storage: {
    local: {
      async get(keys) {
        if (!keys) return { ...storageData };
        const arr = Array.isArray(keys) ? keys : [keys];
        const out = {};
        for (const k of arr) if (k in storageData) out[k] = storageData[k];
        return out;
      },
      async set(obj) { Object.assign(storageData, obj); },
      async remove(keys) { for (const k of (Array.isArray(keys) ? keys : [keys])) delete storageData[k]; },
    },
    session: { async get() { return {}; }, async set() {} },
  },
  alarms: { create() {}, clear() {}, onAlarm: { addListener() {} } },
  cookies: { getAll: async () => [], getAllCookieStores: async () => [], onChanged: { addListener() {} } },
  tabs: { query: async () => [], onUpdated: { addListener() {} }, onRemoved: { addListener() {} } },
  action: { setBadgeText: async () => {}, setBadgeBackgroundColor: async () => {} },
};

const sandbox = {
  chrome: chromeMock,
  navigator: { userAgent: 'Chrome/130' },
  URL,
  AbortController,
  TextEncoder,
  console,
  setTimeout: () => 1,
  clearTimeout: () => {},
  fetch: async (url, opts) => {
    fetchCalls.push({ url: String(url), headers: (opts && opts.headers) || {} });
    return { ok: true, status: 200, json: async () => ({ ok: true }), text: async () => '{}' };
  },
};
vm.createContext(sandbox);
vm.runInContext(code, sandbox);

(async () => {
  await new Promise((r) => setImmediate(r));
  fetchCalls.length = 0;

  // 场景 1：地址从 gateway-a 改成 gateway-b，密码留空保存 -> 必须被拒绝且 0 次请求 gateway-b！
  const resp = await new Promise((resolve) => {
    messageListener(
      {
        type: 'save-settings',
        baseUrl: 'https://gateway-b.example.com',
        browserLabel: 'TestBrowser',
        remotePassword: '',
        keepExistingRemotePassword: true,
      },
      {},
      resolve,
    );
  });
  if (resp.ok !== false) {
    console.error('FAIL: expected ok=false when changing URL without password', resp);
    process.exit(1);
  }
  if (storageData.baseUrl !== 'https://gateway-a.example.com') {
    console.error('FAIL: baseUrl should not be overwritten on rejected save', storageData.baseUrl);
    process.exit(2);
  }
  const leaked = fetchCalls.filter((c) => c.url.includes('gateway-b.example.com'));
  if (leaked.length > 0) {
    console.error('FAIL: leaked request to gateway-b!', leaked);
    process.exit(3);
  }
  console.log('OK_NO_LEAK');
})().catch((e) => { console.error(e); process.exit(9); });
"""
    proc = subprocess.run(
        [node_bin, "-e", js_harness, str(proj_root / "extension" / "background.js")],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    assert "OK_NO_LEAK" in proc.stdout


# ---------------------------------------------------------------------------
# BUG 4: ApiKeyUsageStore.flush() 失败恢复脏标记 + 退避重试 + WARNING 日志
# ---------------------------------------------------------------------------


def test_bug4_api_key_usage_flush_retries_and_warns_on_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setattr(settings, "data_dir", str(data_dir))

    store = ApiKeyUsageStore(flush_interval=60.0)
    policy = {"name": "K1", "key": "sk-bug4-test", "enabled": True}
    store.check_and_consume(policy=policy, model_id="gemini-3-flash", consume=True)
    assert store._dirty is True

    # 第一次写盘模拟磁盘满失败
    with (
        caplog.at_level(logging.WARNING),
        patch(
            "aistudio_api.application.api_key_policy.atomic_write_json",
            side_effect=OSError("No space left on device"),
        ),
    ):
        store.flush()

    assert store._dirty is True  # 失败后必须恢复脏标记！
    assert store._flush_failures == 1
    assert any("api_key_usage.json" in rec.message for rec in caplog.records)
    assert not (data_dir / "api_key_usage.json").exists()

    # 磁盘恢复后再 flush -> 成功落盘，清零失败计数
    store.flush()
    assert store._dirty is False
    assert store._flush_failures == 0
    saved = json.loads((data_dir / "api_key_usage.json").read_text(encoding="utf-8"))
    assert len(saved) == 1
    store._cancel_timer_locked()


# ---------------------------------------------------------------------------
# BUG 5: keepalive_override.json 带 UTF-8 BOM 可正常解析
# ---------------------------------------------------------------------------


def test_bug5_keepalive_override_with_utf8_bom_survives_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text("api_keys: []\n", encoding="utf-8")
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg))
    monkeypatch.setattr(settings, "data_dir", str(data_dir))
    model_defaults.invalidate_config_cache()

    ov = data_dir / "keepalive_override.json"
    # 模拟 PowerShell 5.1 Set-Content -Encoding UTF8 写入的带 BOM 文件
    ov.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps({"allow_direct_rotate": True, "browser_mode": "off"}).encode("utf-8")
    )
    loaded = model_defaults.get_configured_cookie_keepalive()
    assert loaded["allow_direct_rotate"] is True
    assert loaded["browser_mode"] == "off"


# ---------------------------------------------------------------------------
# BUG 6: 邮箱未读取成功时返回 identity_unverified=True，扩展不永久跳过
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug6_extension_sync_returns_identity_unverified_when_email_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aistudio_api.infrastructure.browser import extension_bridge

    class FakeAcc:
        def __init__(self) -> None:
            self.id = "acc1"
            self.name = "acc1"
            self.email = "alice@example.com"
            self.auth_user = "0"
            self.cookie_id = "cookie_old"
            self.browser_instance_id = "inst_1"
            self.enabled = True

    class FakeStore:
        def __init__(self) -> None:
            self._accs = [FakeAcc()]

        def list_accounts(self):
            return list(self._accs)

        def get_auth_path(self, acc_id: str) -> Path:
            p = tmp_path / f"{acc_id}.json"
            p.write_text(json.dumps({"SAPISID": "OLD_ANCHOR"}), encoding="utf-8")
            return p

    fake_store = FakeStore()
    fake_service = SimpleNamespace(
        store=fake_store,
        list_accounts=fake_store.list_accounts,
        get_account_auth_path=fake_store.get_auth_path,
    )
    fake_state = SimpleNamespace(account_service=fake_service)
    res = await extension_bridge.sync_pool_cookies_only(
        [
            {"name": "SAPISID", "value": "NEW_ANCHOR_AFTER_RELOGIN_123456", "domain": ".google.com"},
            {"name": "__Secure-1PAPISID", "value": "NEW_1PAPISID_123456", "domain": ".google.com"},
            {"name": "__Secure-3PAPISID", "value": "NEW_3PAPISID_123456", "domain": ".google.com"},
            {"name": "SID", "value": "NEW_SID_123456", "domain": ".google.com"},
            {"name": "__Secure-1PSID", "value": "NEW_1PSID_123456", "domain": ".google.com"},
            {"name": "__Secure-3PSID", "value": "NEW_3PSID_123456", "domain": ".google.com"},
            {"name": "HSID", "value": "NEW_HSID_123456", "domain": ".google.com"},
            {"name": "SSID", "value": "NEW_SSID_123456", "domain": ".google.com"},
        ],
        runtime_state=fake_state,  # type: ignore[arg-type]
        instance_id="inst_1",
        browser_label="Chrome",
        reason="cookie-changed",
        emails_map={},  # 模拟网络慢未读到邮箱
    )
    assert res["ok"] is True
    assert res["skipped_unmatched"] is True
    assert res["identity_unverified"] is True


# ---------------------------------------------------------------------------
# BUG 7: 深层 $ref 链式嵌套工具 Schema 优雅截断不报 32 层错
# ---------------------------------------------------------------------------


def test_bug7_deep_ref_schema_truncates_gracefully_while_raw_deep_nesting_still_blocked() -> None:
    defs: dict[str, object] = {}
    for i in range(25):
        if i == 24:
            defs[f"Node{i}"] = {
                "type": "object",
                "description": "leaf node",
                "properties": {"val": {"type": "string"}},
            }
        else:
            defs[f"Node{i}"] = {
                "type": "object",
                "description": f"level {i}",
                "properties": {"next": {"$ref": f"#/$defs/Node{i + 1}"}},
            }
    schema = {"$defs": defs, "$ref": "#/$defs/Node0"}

    sanitized = sanitize_json_schema_for_gemini(schema)
    assert isinstance(sanitized, dict)
    wire = encode_schema_to_wire(schema)
    assert isinstance(wire, list) and wire[0] == 6  # OBJECT

    # 恶意非 $ref 36 层纯嵌套仍受深度保护
    raw_deep: dict[str, object] = {"type": "string"}
    for _ in range(36):
        raw_deep = {"type": "object", "properties": {"c": raw_deep}}
    with pytest.raises(ValueError, match="depth exceeds maximum limit"):
        sanitize_json_schema_for_gemini(raw_deep)


# ---------------------------------------------------------------------------
# BUG 8: Key 用完最后 1 次额度后，断线重连缓存预检放行回放、新请求拦截 429
# ---------------------------------------------------------------------------


def test_bug8_exhausted_key_allowed_for_replay_preflight_but_blocked_on_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        (
            "api_keys:\n"
            "  - name: OneShot\n"
            "    key: sk-oneshot-bug8\n"
            "    enabled: true\n"
            "    daily_limit: 1\n"
            "    allowed_models:\n"
            "      - gemini-3-flash\n"
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg))
    monkeypatch.setattr(settings, "data_dir", str(data_dir))
    api_key_usage_store.clear_memory()
    model_defaults.invalidate_config_cache()

    req = SimpleNamespace(state=SimpleNamespace(api_key_token="sk-oneshot-bug8", is_admin_api_token=False))
    # 消耗掉今天唯一的 1 次额度
    enforce_api_key_policy(req, "gemini-3-flash", consume=True)

    # 1) 缓存回放预检（check_limits=False, consume=False）应放行，以便取回刚才断线的回复
    enforce_api_key_policy(
        req, "gemini-3-flash", consume=False, record_rpm=False, check_limits=False
    )

    # 2) 不在模型白名单里的模型即使预检也必须 403 拦截
    with pytest.raises(HTTPException) as exc_model:
        enforce_api_key_policy(
            req, "gemini-4-neon", consume=False, record_rpm=False, check_limits=False
        )
    assert exc_model.value.status_code == 403

    # 3) 缓存未命中走 on_miss (consume=True) 必须严格 429 拦截
    with pytest.raises(HTTPException) as exc_429:
        enforce_api_key_policy(req, "gemini-3-flash", consume=True)
    assert exc_429.value.status_code == 429
    api_key_usage_store.clear_memory()


# ---------------------------------------------------------------------------
# BUG 9: Python 3.11 无 Task.get_context() 时仍精确同步换号后的账号 B
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug9_attempt_account_sync_works_without_task_get_context() -> None:
    attempt_context.set_attempt_account(account_id="acc_A", email="a@example.com", auth_user="0")

    async def worker() -> None:
        # 模拟任务中途切到账号 B 然后报错
        attempt_context.set_attempt_account(account_id="acc_B", email="b@example.com", auth_user="1")
        raise RuntimeError("upstream failed on B")

    task = attempt_context.create_tracked_task(worker())
    with pytest.raises(RuntimeError):
        await task

    # 构造一个剥离掉 get_context 的包装器模拟 Python 3.11 Task
    py311_task = SimpleNamespace(_aistudio_attempt_slot=getattr(task, "_aistudio_attempt_slot"))
    assert not hasattr(py311_task, "get_context")

    synced = attempt_context.sync_attempt_account_from_task(py311_task)
    assert synced is not None
    assert synced["account_id"] == "acc_B"
    assert synced["account_email"] == "b@example.com"
    assert attempt_context.current_attempt_account()["account_id"] == "acc_B"  # type: ignore[index]
    attempt_context.clear_attempt_account()


# ---------------------------------------------------------------------------
# BUG 10: storage_cleanup 能扫出并清理 .<name>.<pid>.<tid>.<hex>.tmp 格式临时文件
# ---------------------------------------------------------------------------


def test_bug10_storage_cleanup_detects_atomic_dot_tmp_files(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    data = root / "data"
    data.mkdir(parents=True)
    stale = data / ".stats.json.1234.5678.deadbeef.tmp"
    stale.write_text("leftover", encoding="utf-8")
    old_ts = time.time() - 900
    os.utime(stale, (old_ts, old_ts))

    fresh = data / ".stats.json.1234.5678.cafebabe.tmp"
    fresh.write_text("writing now", encoding="utf-8")

    snap = sc.inspect_storage(root=root, data_dir=data, include_system_tmp=False)
    by_id = {c["id"]: c for c in snap["categories"]}
    assert by_id["orphan_temp_files"]["item_count"] == 1

    res = sc.cleanup_storage(["orphan_temp_files"], root=root, data_dir=data, include_system_tmp=False)
    assert res["deleted_items"] == 1
    assert not stale.exists()
    assert fresh.is_file()


# ---------------------------------------------------------------------------
# BUG 11: /v1/images/generations 超长 size 400、3840x2160 命中 4K、n="1"/1.0 兼容
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug11_images_generations_size_4k_and_n_parsing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from aistudio_api.api.state import runtime_state

    captured_reqs: list[object] = []

    async def fake_generate_complete(model_id, gemini_req, client, flags):
        captured_reqs.append(gemini_req)
        return SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[
                            SimpleNamespace(
                                inlineData=SimpleNamespace(
                                    mimeType="image/png",
                                    data="iVBORw0KGgo=",
                                ),
                                text=None,
                            )
                        ]
                    )
                )
            ]
        )

    monkeypatch.setattr(runtime_state, "client", MagicMock())
    monkeypatch.setattr(
        "aistudio_api.application.api_service_gemini.generate_complete",
        fake_generate_complete,
    )
    monkeypatch.setattr(
        "aistudio_api.application.api_service_gemini.resolve_model_path",
        AsyncMock(return_value="models/gemini-3.1-flash-image-preview"),
    )
    monkeypatch.setattr(
        "aistudio_api.application.enhancements.get_image_model_capabilities",
        lambda _m: {"aspect_ratios": ["1:1", "16:9"], "resolutions": ["1K", "2K", "4K"]},
    )

    transport = httpx.ASGITransport(app=app_module.app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as c:
        # 1) 超长几百位数字 size -> 400 而非 500
        r_huge = await c.post(
            "/v1/images/generations",
            json={"prompt": "cat", "size": f"{'9' * 400}x1024"},
        )
        assert r_huge.status_code == 400

        # 2) 标准 4K (3840x2160) + n="1" -> 200 且 imageSize == "4K"
        r_4k = await c.post(
            "/v1/images/generations",
            json={"prompt": "cat", "size": "3840x2160", "n": "1"},
        )
        assert r_4k.status_code == 200, r_4k.text
        assert captured_reqs[-1].generationConfig.imageConfig["imageSize"] == "4K"  # type: ignore[attr-defined]

        # 3) n=1.0 -> 200；n=1.5 / n="2" / n=True -> 400
        r_f1 = await c.post("/v1/images/generations", json={"prompt": "cat", "n": 1.0})
        assert r_f1.status_code == 200
        r_f15 = await c.post("/v1/images/generations", json={"prompt": "cat", "n": 1.5})
        assert r_f15.status_code == 400
        r_s2 = await c.post("/v1/images/generations", json={"prompt": "cat", "n": "2"})
        assert r_s2.status_code == 400
        r_bool = await c.post("/v1/images/generations", json={"prompt": "cat", "n": True})
        assert r_bool.status_code == 400


# ---------------------------------------------------------------------------
# BUG 12: error_log 不把 maxOutputTokens / totalTokenCount 等普通字段打码
# ---------------------------------------------------------------------------


def test_bug12_error_log_preserves_token_count_fields_while_redacting_secrets() -> None:
    payload = {
        "maxOutputTokens": 8192,
        "max_tokens": 4096,
        "max_completion_tokens": 2048,
        "totalTokenCount": 12345,
        "promptTokenCount": 10000,
        "candidatesTokenCount": 2000,
        "thoughtsTokenCount": 345,
        "cachedContentTokenCount": 5000,
        # 真正敏感字段仍必须打码
        "token": "secret_tok_123",
        "access_token": "ya29.secret",
        "refresh_token": "1//secret",
        "api_key": "sk-secret",
        "password": "my-password",
        "cookie": "SAPISID=abc",
    }
    clean = error_log._sanitize_value(payload)
    assert clean["maxOutputTokens"] == 8192
    assert clean["max_tokens"] == 4096
    assert clean["max_completion_tokens"] == 2048
    assert clean["totalTokenCount"] == 12345
    assert clean["promptTokenCount"] == 10000
    assert clean["candidatesTokenCount"] == 2000
    assert clean["thoughtsTokenCount"] == 345
    assert clean["cachedContentTokenCount"] == 5000

    for secret_key in ("token", "access_token", "refresh_token", "api_key", "password", "cookie"):
        assert clean[secret_key] == "***", f"{secret_key} must be redacted!"


# ---------------------------------------------------------------------------
# BUG 13: CookiesView.vue 开关提示名与真实按钮名一致
# ---------------------------------------------------------------------------


def test_bug13_cookies_view_direct_rotate_hint_matches_button_label() -> None:
    proj_root = Path(__file__).resolve().parents[2]
    vue = (proj_root / "web" / "src" / "views" / "CookiesView.vue").read_text(encoding="utf-8")
    assert "无扩展 VPS 直连续期（慎开）" not in vue
    assert "纯 VPS 无人值守直连续期（默认关）" in vue


# ---------------------------------------------------------------------------
# 新功能：跨平台开机自启动模块、API 路由与控制台集成
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_autostart_windows_sandbox_docker_and_api_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Docker 环境返回 supported=False 且友好提示
    monkeypatch.setenv("AISTUDIO_IN_DOCKER", "1")
    st_docker = autostart.get_autostart_status(tmp_path)
    assert st_docker["supported"] is False
    assert st_docker["method"] == "docker_restart_policy"
    res_docker = autostart.set_autostart(True, tmp_path)
    assert res_docker["ok"] is False
    monkeypatch.setenv("AISTUDIO_IN_DOCKER", "0")

    # 2) Windows 沙箱 APPDATA 实测开启/关闭状态同步（绝不触碰真实系统启动文件夹）
    fake_appdata = tmp_path / "roaming"
    monkeypatch.setenv("APPDATA", str(fake_appdata))
    monkeypatch.setattr(autostart.sys, "platform", "win32")

    proj = tmp_path / "win_proj"
    (proj / "scripts").mkdir(parents=True)
    (proj / "start.bat").write_text("@echo off\n", encoding="utf-8")
    real_proj = Path(__file__).resolve().parents[2]
    shutil.copy2(
        real_proj / "scripts" / "create-desktop-shortcut.ps1",
        proj / "scripts" / "create-desktop-shortcut.ps1",
    )

    st0 = autostart.get_autostart_status(proj)
    assert st0["supported"] is True and st0["enabled"] is False

    if os.name == "nt":
        r_on = autostart.set_autostart(True, proj)
        assert r_on["ok"] is True and r_on["enabled"] is True
        assert Path(r_on["target_path"]).is_file()

        r_off = autostart.set_autostart(False, proj)
        assert r_off["ok"] is True and r_off["enabled"] is False
        assert not Path(r_off["target_path"]).exists()

    # 3) Web 后台 /system/autostart GET + POST 接口验证
    monkeypatch.setattr(autostart, "_resolve_project_root", lambda _r=None: proj)
    transport = httpx.ASGITransport(app=app_module.app, client=("127.0.0.1", 50000))
    headers = {"host": "127.0.0.1:8080", "origin": "http://127.0.0.1:8080"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as c:
        g1 = await c.get("/system/autostart", headers=headers)
        assert g1.status_code == 200
        assert g1.json()["supported"] is True
        if os.name == "nt":
            p_on = await c.post("/system/autostart", json={"enabled": True}, headers=headers)
            assert p_on.status_code == 200 and p_on.json()["enabled"] is True
            p_off = await c.post("/system/autostart", json={"enabled": False}, headers=headers)
            assert p_off.status_code == 200 and p_off.json()["enabled"] is False

    # 4) 引导控制台菜单集成契约检查
    launcher_ps1 = (real_proj / "scripts" / "launcher.ps1").read_text(encoding="utf-8")
    assert "Invoke-ToggleAutostart" in launcher_ps1 and "开机自启动开关" in launcher_ps1
    linux_py = (real_proj / "scripts" / "linux_console.py").read_text(encoding="utf-8")
    assert "_prompt_autostart_toggle" in linux_py and "开机自启动开关" in linux_py
