"""防 Google 设备风控全号登出回归测试。

验证：
1. 启动自检与后台保活在扩展离线时绝不用 Python httpx 直连 accounts.google.com/RotateCookies；
2. 403 重试默认不触发 Python 直连 RotateCookies；
3. 被动扩展同步（cookie-changed / pg-tab-loaded / alarm 等）在未命中 anchor 时：
   - 优先按 instance_id 本地绑定匹配（0 次请求 Google）；
   - 未绑定配置文件直接跳过，绝不调用 probe_account_emails_map() 探测 ogs.google.com；
4. probe_account_emails_map() 严格剔除设备绑定 Cookie（OSID/AEC/NID/DV/__Host-GAPS）。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from aistudio_api.api.state import RuntimeState
from aistudio_api.application import api_service_gemini, cookie_keepalive
from aistudio_api.application.account_service import AccountService
from aistudio_api.infrastructure.account import cookie_parser
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.browser import extension_bridge
from aistudio_api.infrastructure.gateway import model_defaults


@pytest.fixture(autouse=True)
def _isolate_extension_bridge_globals():
    """隔离并还原 extension_bridge 模块级全局状态，防止污染同进程后续测试。"""
    orig_state = dict(extension_bridge._state)
    orig_instances = dict(extension_bridge._instances)
    orig_futures = dict(extension_bridge._pending_futures)
    orig_reloaded = set(extension_bridge._auto_reload_dispatched)
    orig_consent = {
        **extension_bridge._consent_cache,
        "declined_instances": set(
            extension_bridge._consent_cache.get("declined_instances") or ()
        ),
    }
    extension_bridge._state.update(
        {
            "last_seen_at": None,
            "extension_version": None,
            "browser_hint": None,
            "last_sync_at": None,
            "last_sync_result": None,
        }
    )
    extension_bridge._instances.clear()
    extension_bridge._pending_futures.clear()
    extension_bridge._auto_reload_dispatched.clear()
    extension_bridge._consent_cache["mtime"] = -1.0
    try:
        yield
    finally:
        extension_bridge._state.clear()
        extension_bridge._state.update(orig_state)
        extension_bridge._instances.clear()
        extension_bridge._instances.update(orig_instances)
        extension_bridge._pending_futures.clear()
        extension_bridge._pending_futures.update(orig_futures)
        extension_bridge._auto_reload_dispatched.clear()
        extension_bridge._auto_reload_dispatched.update(orig_reloaded)
        extension_bridge._consent_cache.clear()
        extension_bridge._consent_cache.update(orig_consent)


def _setup_pool(tmp_path, monkeypatch):
    accounts_dir = tmp_path / "accounts"
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setattr(
        "aistudio_api.config.settings",
        SimpleNamespace(data_dir=str(data_dir), proxy_url=None),
        raising=False,
    )
    monkeypatch.setattr(extension_bridge, "_instances", {})
    store = AccountStore(accounts_dir=accounts_dir)
    service = AccountService(store)
    rt = RuntimeState()
    rt.account_service = service
    return store, service, rt


@pytest.mark.asyncio
async def test_startup_and_keepalive_never_call_python_rotate_by_default(
    tmp_path, monkeypatch
) -> None:
    store, service, rt = _setup_pool(tmp_path, monkeypatch)
    store.save_account(
        name="Edge Main",
        email="user@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "anchor-1"},
                {"name": "SID", "value": "sid-1"},
                {"name": "HSID", "value": "hsid-1"},
                {"name": "LSID", "value": "lsid-1"},
            ]
        },
    )
    from aistudio_api.api import state as state_mod

    monkeypatch.setattr(state_mod, "runtime_state", rt)
    monkeypatch.setattr(extension_bridge, "is_connected", lambda: False)
    monkeypatch.setattr(
        model_defaults,
        "get_configured_cookie_keepalive",
        lambda *_a, **_kw: {
            "enabled": True,
            "interval_minutes": 60,
            "allow_direct_rotate": False,
        },
    )

    async def _fast_sleep(_sec):
        return None

    monkeypatch.setattr(cookie_keepalive.asyncio, "sleep", _fast_sleep)

    rotate_spy = AsyncMock(
        side_effect=AssertionError("禁止默认调用 Python RotateCookies")
    )
    monkeypatch.setattr(service, "rotate_account_cookies", rotate_spy)
    refresh_acc_spy = AsyncMock(
        side_effect=AssertionError("禁止默认触发 refresh_account 直连 Google")
    )
    monkeypatch.setattr(cookie_keepalive, "refresh_account", refresh_acc_spy)

    boot = await cookie_keepalive.bootstrap_browser_cookies_on_startup()
    assert boot["ok"] is True
    assert boot["refreshed"] == 0

    keep = await cookie_keepalive.refresh_all(reason="keepalive")
    assert keep["ok"] is True
    rotate_spy.assert_not_awaited()
    refresh_acc_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_passive_extension_sync_never_probes_ogs_and_matches_by_instance_id(
    tmp_path, monkeypatch
) -> None:
    store, service, rt = _setup_pool(tmp_path, monkeypatch)
    acc = store.save_account(
        name="Edge Main",
        email="owner@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "old-anchor"},
                {"name": "SID", "value": "old-sid"},
                {"name": "HSID", "value": "old-hsid"},
            ]
        },
    )

    probe_spy = AsyncMock(side_effect=AssertionError("被动同步禁止探测 ogs.google.com"))
    monkeypatch.setattr(cookie_parser, "probe_account_emails_map", probe_spy)

    # 1. 未绑定的第二个 Edge 配置文件推送未知 Cookie -> 0 次探测 Google，直接跳过
    stranger_payload = [
        {"name": "SAPISID", "value": "other-profile-anchor", "domain": ".google.com"},
        {"name": "SID", "value": "other-sid", "domain": ".google.com"},
        {"name": "HSID", "value": "other-hsid", "domain": ".google.com"},
    ]
    res_other = await extension_bridge.sync_pool_cookies_only(
        stranger_payload,
        runtime_state=rt,
        reason="cookie-changed",
        instance_id="br_unimported_profile",
    )
    assert res_other["ok"] is True
    assert res_other["skipped_unmatched"] is True
    assert res_other["updated_count"] == 0
    probe_spy.assert_not_awaited()

    # 2. 先建立该浏览器实例绑定（模拟之前已同步过该 Edge 配置文件）
    extension_bridge._record_instance_binding(
        instance_id="br_main_edge",
        browser_hint="edge",
        browser_label="Microsoft Edge",
        cookie_ids={acc.cookie_id} if acc.cookie_id else set(),
        account_ids=[acc.id],
        anchor="old-anchor",
    )

    # 3. 用户在同一 Edge 配置文件重登后 SAPISID 变了：
    # 3a. 若被动同步未携带邮箱映射，严禁盲覆写原绑定账号（防止切换账号串号），同时绝不探测 Google
    relogin_payload = [
        {
            "name": "SAPISID",
            "value": "new-anchor-after-relogin",
            "domain": ".google.com",
        },
        {"name": "SID", "value": "new-sid", "domain": ".google.com"},
        {"name": "HSID", "value": "new-hsid", "domain": ".google.com"},
    ]
    res_unverified = await extension_bridge.sync_pool_cookies_only(
        relogin_payload,
        runtime_state=rt,
        reason="cookie-changed",
        instance_id="br_main_edge",
    )
    assert res_unverified["ok"] is True
    assert res_unverified["updated_count"] == 0
    assert res_unverified["anchor_mismatch"] is True
    probe_spy.assert_not_awaited()

    # 3b. 当浏览器扩展随包上报匹配邮箱时，本地核对通过直接更新（仍 0 次后端探测 Google）
    res_relogin = await extension_bridge.sync_pool_cookies_only(
        relogin_payload,
        runtime_state=rt,
        reason="cookie-changed",
        instance_id="br_main_edge",
        emails_map={"0": "owner@example.com"},
    )
    assert res_relogin["ok"] is True
    assert res_relogin["updated_count"] == 1
    probe_spy.assert_not_awaited()

    stored = cookie_parser.load_cookies_from_auth_file(
        service.get_account_auth_path(acc.id)
    )
    assert stored["SAPISID"] == "new-anchor-after-relogin"


@pytest.mark.asyncio
async def test_probe_account_emails_strips_device_bound_cookies() -> None:
    captured_headers: dict[str, str] = {}

    class _FakeResp:
        status_code = 200
        text = '{"oPEP7c":"tester@example.com"}'

    class _FakeClient:
        async def get(self, _url, *, headers=None, **_kw):
            captured_headers.update(headers or {})
            return _FakeResp()

    raw_cookies = {
        "SID": "sid-val",
        "SAPISID": "sapisid-val",
        "OSID": "edge-device-osid",
        "__Secure-OSID": "edge-secure-osid",
        "AEC": "edge-aec",
        "NID": "edge-nid",
        "DV": "edge-dv",
        "__Host-GAPS": "edge-gaps",
    }
    emails = await cookie_parser.probe_account_emails_map(
        raw_cookies,
        auth_user="0",
        client=_FakeClient(),  # type: ignore[arg-type]
    )
    assert emails == {"0": "tester@example.com"}
    cookie_hdr = captured_headers.get("Cookie", "")
    assert "SID=sid-val" in cookie_hdr
    assert "SAPISID=sapisid-val" in cookie_hdr
    for forbidden in ("OSID=", "__Secure-OSID=", "AEC=", "NID=", "DV=", "__Host-GAPS="):
        assert forbidden not in cookie_hdr


@pytest.mark.asyncio
async def test_403_retry_skips_direct_rotate_when_disabled(monkeypatch) -> None:
    monkeypatch.setattr(
        model_defaults,
        "get_configured_cookie_keepalive",
        lambda *_a, **_kw: {"allow_direct_rotate": False},
    )
    fake_svc = MagicMock()
    fake_svc.rotate_account_cookies = AsyncMock(
        side_effect=AssertionError("403 重试不应默认调用 Python RotateCookies")
    )
    fake_acc = SimpleNamespace(id="acc_1", cookie_id="c1", auth_user="0")
    monkeypatch.setattr(api_service_gemini.runtime_state, "account_service", fake_svc)
    monkeypatch.setattr(
        api_service_gemini, "_request_account", lambda _ctx: (fake_acc, "acc_1")
    )

    mgr = api_service_gemini.Auth403RetryManager()
    mgr.count = 2  # 下一次调用即第 3 次 403
    ok = await mgr.handle_403(
        RuntimeError("403"),
        model="gemini-4-neon",
        client=MagicMock(),
        request_ctx=None,
    )
    assert ok is True
    assert mgr.force_recreate_signer is True
    fake_svc.rotate_account_cookies.assert_not_awaited()
