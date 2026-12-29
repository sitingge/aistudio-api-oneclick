"""浏览器扩展桥接与「只更新号池已有账号」同步逻辑单元测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request

from aistudio_api.api.state import RuntimeState
from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.application.account_service import AccountService
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.cookie_parser import (
    AccountProbeError,
    load_cookies_from_auth_file,
)
from aistudio_api.infrastructure.browser import extension_bridge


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


def _make_runtime(tmp_path, monkeypatch):
    accounts_dir = tmp_path / "accounts"
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("AISTUDIO_ACCOUNTS_DIR", str(accounts_dir))
    fake_settings = SimpleNamespace(data_dir=str(data_dir), proxy_url=None)
    monkeypatch.setattr("aistudio_api.config.settings", fake_settings, raising=False)

    store = AccountStore(accounts_dir=accounts_dir)
    service = AccountService(store)
    rotator = AccountRotator(store)
    rt = RuntimeState()
    rt.account_service = service
    rt.rotator = rotator
    rt.client = None
    return store, service, rotator, rt


def test_extension_sync_updates_only_existing_pool_accounts_by_anchor(
    tmp_path, monkeypatch
):
    store, service, rotator, rt = _make_runtime(tmp_path, monkeypatch)
    acc = store.save_account(
        name="PG Account",
        email="pg@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "anchor-pg"},
                {"name": "SID", "value": "sid-old"},
                {"name": "HSID", "value": "hsid-old"},
                {"name": "__Secure-1PSIDTS", "value": "psidts-old"},
            ]
        },
        auth_user="0",
        cookie_id="cid_pg",
    )
    rotator.record_session_expired(acc.id)

    payload = [
        {"name": "SAPISID", "value": "anchor-pg", "domain": ".google.com"},
        {"name": "SID", "value": "sid-new", "domain": ".google.com"},
        {"name": "HSID", "value": "hsid-old", "domain": ".google.com"},
        {"name": "__Secure-1PSIDTS", "value": "psidts-new", "domain": ".google.com"},
    ]
    res = asyncio.run(
        extension_bridge.sync_pool_cookies_only(
            payload,
            runtime_state=rt,
            reason="test_anchor",
            version="2.0.0",
            browser_hint="edge",
        )
    )
    assert res["ok"] is True
    assert res["update_only"] is True
    assert res["updated_count"] == 1
    assert res["skipped_unmatched"] is False
    assert len(service.list_accounts()) == 1
    stats = rotator.get_account_stats(acc.id)
    assert stats is not None
    assert stats.session_expired is False

    stored = load_cookies_from_auth_file(service.get_account_auth_path(acc.id))
    assert stored["__Secure-1PSIDTS"] == "psidts-new"
    assert stored["SID"] == "sid-new"


def test_extension_sync_matches_by_email_when_anchor_rotated(tmp_path, monkeypatch):
    store, service, _, rt = _make_runtime(tmp_path, monkeypatch)
    acc = store.save_account(
        name="ReLogin Account",
        email="user@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "old-anchor"},
                {"name": "SID", "value": "old-sid"},
                {"name": "HSID", "value": "old-hsid"},
            ]
        },
    )

    async def _fake_probe_emails(_cookies, auth_user="0", **_kw):
        return {"0": "USER@example.com"}

    monkeypatch.setattr(
        "aistudio_api.infrastructure.account.cookie_parser.probe_account_emails_map",
        _fake_probe_emails,
    )

    payload = [
        {"name": "SAPISID", "value": "brand-new-anchor", "domain": ".google.com"},
        {"name": "SID", "value": "brand-new-sid", "domain": ".google.com"},
        {"name": "HSID", "value": "brand-new-hsid", "domain": ".google.com"},
    ]
    res = asyncio.run(
        extension_bridge.sync_pool_cookies_only(
            payload, runtime_state=rt, reason="test_email_fallback"
        )
    )
    assert res["ok"] is True
    assert res["updated_count"] == 1
    assert len(service.list_accounts()) == 1

    stored = load_cookies_from_auth_file(service.get_account_auth_path(acc.id))
    assert stored["SAPISID"] == "brand-new-anchor"


def test_extension_sync_skips_unmatched_account_without_creating(tmp_path, monkeypatch):
    store, service, _, rt = _make_runtime(tmp_path, monkeypatch)
    store.save_account(
        name="Only In Pool",
        email="pool@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "pool-anchor"},
                {"name": "SID", "value": "pool-sid"},
                {"name": "HSID", "value": "pool-hsid"},
            ]
        },
    )

    async def _fake_probe_emails(_cookies, auth_user="0", **_kw):
        return {"0": "stranger@example.com"}

    monkeypatch.setattr(
        "aistudio_api.infrastructure.account.cookie_parser.probe_account_emails_map",
        _fake_probe_emails,
    )

    payload = [
        {"name": "SAPISID", "value": "stranger-anchor", "domain": ".google.com"},
        {"name": "SID", "value": "stranger-sid", "domain": ".google.com"},
        {"name": "HSID", "value": "stranger-hsid", "domain": ".google.com"},
    ]
    res = asyncio.run(
        extension_bridge.sync_pool_cookies_only(
            payload, runtime_state=rt, reason="test_skip"
        )
    )
    assert res["ok"] is True
    assert res["updated_count"] == 0
    assert res["skipped_unmatched"] is True
    assert len(service.list_accounts()) == 1


def test_extension_request_refresh_and_wait_roundtrip(tmp_path, monkeypatch):
    _, _, _, rt = _make_runtime(tmp_path, monkeypatch)

    async def _scenario():
        extension_bridge.mark_extension_seen(version="2.0.0", browser_hint="chrome")

        async def _ext_worker():
            cmd = await extension_bridge.wait_for_command(
                timeout=2.0, version="2.0.0", browser_hint="chrome"
            )
            assert cmd["refresh_requested"] is True
            extension_bridge.report_from_extension(
                request_id=cmd["request_id"],
                ok=False,
                logged_in=False,
                message="浏览器未登录",
            )

        worker = asyncio.create_task(_ext_worker())
        await asyncio.sleep(0.05)
        res = await extension_bridge.request_refresh(
            force_tab=True, reason="unit", timeout=3.0
        )
        await worker
        assert res["ok"] is False
        assert res["needs_login"] is True
        assert rt.account_service is not None

    asyncio.run(_scenario())


def test_launcher_prefs_roundtrip(tmp_path, monkeypatch):
    _make_runtime(tmp_path, monkeypatch)
    assert extension_bridge.load_launcher_prefs() == {}
    saved = extension_bridge.save_launcher_prefs(
        {"consent": "accepted", "browser": "chrome"}
    )
    assert saved["consent"] == "accepted"
    assert saved["browser"] == "chrome"
    assert saved["extension_id"] == extension_bridge.EXTENSION_ID
    loaded = extension_bridge.load_launcher_prefs()
    assert loaded["browser"] == "chrome"


def test_extension_import_all_imports_new_and_updates_existing(tmp_path, monkeypatch):
    store, service, _, rt = _make_runtime(tmp_path, monkeypatch)
    existing = store.save_account(
        name="Existing u0",
        email="u0@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "old-anchor"},
                {"name": "SID", "value": "old-sid"},
                {"name": "HSID", "value": "old-hsid"},
            ]
        },
        auth_user="0",
    )

    async def _fake_probe_infinite(_cookies, **_kw):
        return [
            {
                "auth_user": "0",
                "email": "u0@example.com",
                "tier": "Pro",
                "status_code": 200,
            },
            {
                "auth_user": "1",
                "email": "u1@example.com",
                "tier": "Free",
                "status_code": 200,
            },
        ]

    monkeypatch.setattr(
        "aistudio_api.infrastructure.account.cookie_parser.probe_google_accounts_infinite",
        _fake_probe_infinite,
    )

    stores = [
        [
            {"name": "SAPISID", "value": "fresh-anchor", "domain": ".google.com"},
            {"name": "SID", "value": "fresh-sid", "domain": ".google.com"},
            {"name": "HSID", "value": "fresh-hsid", "domain": ".google.com"},
        ]
    ]
    res = asyncio.run(
        extension_bridge.import_all_from_extension(
            stores, runtime_state=rt, name_prefix="Batch", group="default"
        )
    )
    assert res["ok"] is True
    assert res["updated_count"] == 1
    assert res["imported_count"] == 1
    all_accounts = service.list_accounts()
    assert len(all_accounts) == 2
    assert (
        load_cookies_from_auth_file(service.get_account_auth_path(existing.id))[
            "SAPISID"
        ]
        == "fresh-anchor"
    )
    added = next(a for a in all_accounts if a.id != existing.id)
    assert added.email == "u1@example.com"
    assert added.auth_user == "1"


def test_extension_import_all_surfaces_probe_failure_and_proxy(tmp_path, monkeypatch):
    _store, service, _rotator, rt = _make_runtime(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "aistudio_api.config.settings.proxy_url", "http://127.0.0.1:8889"
    )

    async def _fake_probe_failure(_cookies, **_kw):
        raise AccountProbeError(
            "账号探活失败（当前代理：http://127.0.0.1:8889）：ConnectError"
        )

    monkeypatch.setattr(
        "aistudio_api.infrastructure.account.cookie_parser.probe_google_accounts_infinite",
        _fake_probe_failure,
    )
    stores = [
        [
            {"name": "SAPISID", "value": "fresh-anchor", "domain": ".google.com"},
            {"name": "SID", "value": "fresh-sid", "domain": ".google.com"},
            {"name": "HSID", "value": "fresh-hsid", "domain": ".google.com"},
        ]
    ]

    res = asyncio.run(
        extension_bridge.import_all_from_extension(
            stores, runtime_state=rt, name_prefix="Batch", group="default"
        )
    )
    assert res["ok"] is True
    assert res["probe_failed"] is True
    assert res["proxy_url"] == "http://127.0.0.1:8889"
    assert res["warnings"]
    assert "8889" in res["warnings"][0]
    assert "账号探活失败" in res["message"]
    accounts = service.list_accounts()
    assert len(accounts) == 1
    assert accounts[0].email is None


def test_open_account_in_bound_browser_targets_profile_and_u_index(
    tmp_path, monkeypatch
):
    store, _service, _rotator, rt = _make_runtime(tmp_path, monkeypatch)
    account = store.save_account(
        name="Bound u2",
        email="u2@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "bound-sapisid"},
                {"name": "SID", "value": "bound-sid"},
            ]
        },
        auth_user="2",
        cookie_id="cid_bound",
    )
    extension_bridge._record_instance_binding(
        instance_id="inst_edge",
        browser_hint="edge",
        browser_label="Edge Work",
        cookie_ids={"cid_bound"},
        account_ids=[account.id],
        anchor="",
    )
    profiles = [
        {
            "profile_key": "edge:Profile 1",
            "browser": "edge",
            "browser_name": "Microsoft Edge",
            "profile_dir": "Profile 1",
            "profile_name": "Profile 1",
            "display_name": "Edge Work",
            "gaia_email": "",
            "extension_installed": True,
            "extension_enabled": True,
            "auto_launch": True,
            "instance_ids": ["inst_edge"],
        }
    ]
    monkeypatch.setattr(
        extension_bridge, "discover_extension_profiles", lambda: profiles
    )
    calls: list[tuple[str, str | None, str | None]] = []

    def _fake_open(
        url: str,
        *,
        preferred_browser: str | None = None,
        profile_dir: str | None = None,
    ):
        calls.append((url, preferred_browser, profile_dir))
        return {
            "ok": True,
            "browser_exe": "msedge.exe",
            "profile_dir": profile_dir,
            "url": url,
        }

    monkeypatch.setattr(extension_bridge, "open_pg_in_real_browser", _fake_open)
    res = extension_bridge.open_account_in_bound_browser(
        account_id=account.id,
        auth_user=account.auth_user,
        runtime_state=rt,
    )
    assert res["ok"] is True
    assert res["profile_key"] == "edge:Profile 1"
    assert res["browser_label"] == "Edge Work"
    assert res["auth_user"] == "2"
    assert calls == [
        (
            "https://aistudio.google.com/u/2/prompts/new_chat",
            "edge",
            "Profile 1",
        )
    ]


def test_open_account_in_bound_browser_rejects_missing_binding(tmp_path, monkeypatch):
    store, _service, _rotator, rt = _make_runtime(tmp_path, monkeypatch)
    account = store.save_account(
        name="No Binding",
        email="nobind@example.com",
        storage_state={"cookies": [{"name": "SAPISID", "value": "nobind"}]},
        auth_user="1",
    )
    monkeypatch.setattr(extension_bridge, "discover_extension_profiles", list)
    monkeypatch.setattr(
        extension_bridge,
        "open_pg_in_real_browser",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("无绑定时不应落到默认浏览器")
        ),
    )
    res = extension_bridge.open_account_in_bound_browser(
        account_id=account.id,
        auth_user=account.auth_user,
        runtime_state=rt,
    )
    assert res["ok"] is False
    assert "未找到该账号绑定的浏览器配置" in res["error"]


def test_open_pg_does_not_fallback_when_bound_browser_executable_missing(monkeypatch):
    monkeypatch.setattr(
        extension_bridge,
        "find_real_browser_executable",
        lambda _name=None, **_kw: (None, None),
    )
    res = extension_bridge.open_pg_in_real_browser(
        "https://aistudio.google.com/u/2/prompts/new_chat",
        preferred_browser="edge",
        profile_dir="Profile 1",
    )
    assert res["ok"] is False
    assert "未找到指定浏览器" in res["error"]


def test_open_account_browser_route_returns_bound_browser_metadata(
    tmp_path, monkeypatch
):
    from aistudio_api.api import routes_accounts

    store, service, _rotator, rt = _make_runtime(tmp_path, monkeypatch)
    account = store.save_account(
        name="Route u3",
        email="u3@example.com",
        storage_state={"cookies": [{"name": "SAPISID", "value": "route"}]},
        auth_user="3",
    )
    seen: dict[str, object] = {}

    def _fake_open(**kwargs):
        seen.update(kwargs)
        return {
            "ok": True,
            "account_id": account.id,
            "auth_user": "3",
            "profile_key": "edge:Profile 2",
            "browser_label": "Edge Work",
            "url": "https://aistudio.google.com/u/3/prompts/new_chat",
        }

    monkeypatch.setattr(extension_bridge, "open_account_in_bound_browser", _fake_open)
    local_req = Request(
        {
            "type": "http",
            "client": ("127.0.0.1", 12345),
            "headers": [(b"host", b"127.0.0.1:8080")],
        }
    )
    res = asyncio.run(
        routes_accounts.open_account_browser(
            local_req,
            account.id,
            account_service=service,
            runtime_state=rt,
        )
    )
    assert res["ok"] is True
    assert res["browser_label"] == "Edge Work"
    assert res["auth_user"] == "3"
    assert seen["account_id"] == account.id
    assert seen["auth_user"] == "3"
    assert seen["runtime_state"] is rt


def test_parse_raw_cookies_accepts_flat_dict():
    from aistudio_api.infrastructure.account.cookie_parser import parse_raw_cookies

    parsed = parse_raw_cookies({"SAPISID": "abc", "SID": "def"})
    assert parsed == {"SAPISID": "abc", "SID": "def"}


def test_pool_logs_and_model_quotas_endpoints(tmp_path, monkeypatch):
    from aistudio_api.api.routes_system import pool_logs, pool_model_quotas
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
    from aistudio_api.infrastructure.utils.logger import get_logger, setup_logging

    store, _service, _rotator, rt = _make_runtime(tmp_path, monkeypatch)
    setup_logging("INFO")
    get_logger("test.diag").info("diag-log-line-check")
    logs_res: dict[str, Any] = asyncio.run(pool_logs(limit=50, level="INFO"))
    assert int(logs_res["count"]) >= 1
    assert any("diag-log-line-check" in str(x["message"]) for x in logs_res["items"])

    store.save_account(
        name="Quota Free",
        email="free@example.com",
        storage_state={"cookies": [{"name": "SAPISID", "value": "q1"}]},
        tier="Free",
    )

    async def _fake_get_models(session=None, force_refresh=False):
        del session, force_refresh
        return [
            {"id": "gemini-3.5-flash", "displayName": "Gemini 3.5 Flash"},
            {"id": "gemini-4-argon", "displayName": "Gemini 4 Argon"},
        ]

    monkeypatch.setattr(model_discovery, "get_models", _fake_get_models)
    quotas_res: dict[str, Any] = asyncio.run(
        pool_model_quotas(runtime_state=rt, chat_only=True)
    )
    assert quotas_res["ok"] is True
    by_id = {m["id"]: m for m in quotas_res["models"]}
    from aistudio_api.infrastructure.gateway.model_defaults import (
        resolve_tier_quota_limits,
    )

    expected_q = int(resolve_tier_quota_limits("Free", "gemini-3.5-flash").daily_limit)
    assert by_id["gemini-3.5-flash"]["total_quota"] == expected_q
    assert by_id["gemini-3.5-flash"]["remaining_requests"] == expected_q
    assert by_id["gemini-3.5-flash"]["remain_pct"] == 100.0
    assert by_id["gemini-4-argon"]["status"] == "locked"


def test_multi_instance_browser_binding_notify_and_skip_cooldown(tmp_path, monkeypatch):
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.account import cookie_parser
    from aistudio_api.infrastructure.browser import extension_bridge

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    extension_bridge._instances.clear()
    extension_bridge._pending_futures.clear()

    _, _, rotator, rt = _make_runtime(tmp_path, monkeypatch)
    monkeypatch.setattr(extension_bridge, "discover_extension_profiles", list)

    async def _fake_probe_emails(*_args, **_kwargs):
        return {0: "multi@example.com"}

    async def _fake_probe_infinite(*_args, **_kwargs):
        return [{"auth_user": "0", "email": "multi@example.com", "tier": "Free"}]

    monkeypatch.setattr(cookie_parser, "probe_account_emails_map", _fake_probe_emails)
    monkeypatch.setattr(
        cookie_parser, "probe_google_accounts_infinite", _fake_probe_infinite
    )

    cookies = [
        {"name": "SAPISID", "value": "sap_1", "domain": ".google.com", "path": "/"},
        {
            "name": "__Secure-1PSID",
            "value": "psid_1",
            "domain": ".google.com",
            "path": "/",
        },
        {
            "name": "__Secure-3PSID",
            "value": "psid3_1",
            "domain": ".google.com",
            "path": "/",
        },
        {
            "name": "__Secure-1PAPISID",
            "value": "papi_1",
            "domain": ".google.com",
            "path": "/",
        },
        {
            "name": "__Secure-3PAPISID",
            "value": "papi3_1",
            "domain": ".google.com",
            "path": "/",
        },
        {"name": "SID", "value": "sid_1", "domain": ".google.com", "path": "/"},
        {"name": "HSID", "value": "hsid_1", "domain": ".google.com", "path": "/"},
        {"name": "SSID", "value": "ssid_1", "domain": ".google.com", "path": "/"},
        {"name": "APISID", "value": "apisid_1", "domain": ".google.com", "path": "/"},
    ]

    # 1. 注册两个独立浏览器实例，并测试 notify_config_changed 唤醒 wait_for_command
    extension_bridge.mark_extension_seen(
        version="2.1.0",
        browser_hint="edge",
        instance_id="br_edge_1",
        browser_label="Edge 个人1",
    )
    extension_bridge.mark_extension_seen(
        version="2.1.0",
        browser_hint="chrome",
        instance_id="br_chrome_1",
        browser_label="Chrome 工作",
    )

    async def _run_wait_with_notify():
        wait_task = asyncio.create_task(
            extension_bridge.wait_for_command(
                timeout=2.0,
                version="2.1.0",
                browser_hint="edge",
                instance_id="br_edge_1",
                browser_label="Edge 个人1",
            )
        )
        await asyncio.sleep(0.05)
        extension_bridge.notify_config_changed()
        return await wait_task

    wait_res = asyncio.run(_run_wait_with_notify())
    assert wait_res["config_updated"] is True

    # 2. 导入账号并记录浏览器实例绑定
    imp_res = asyncio.run(
        extension_bridge.import_all_from_extension(
            cookies,
            runtime_state=rt,
            version="2.1.0",
            browser_hint="edge",
            instance_id="br_edge_1",
            browser_label="Edge 个人1",
        )
    )
    assert imp_res["ok"] is True
    assert imp_res["imported_count"] == 1

    overview = extension_bridge.get_browsers_overview(rt)
    assert overview["connected_count"] == 2
    assert len(overview["cookie_id_to_browser"]) == 1
    assert next(iter(overview["cookie_id_to_browser"].values())) == "Edge 个人1"
    edge_inst = next(
        i for i in overview["instances"] if i["instance_id"] == "br_edge_1"
    )
    assert edge_inst["browser_label"] == "Edge 个人1"
    assert len(edge_inst["accounts"]) == 1

    # 3. Cookie 无变化且账号未冷却时，sync_pool_cookies_only 不应重复调用 clear_cooldown
    clear_calls: list[str] = []
    orig_clear = rotator.clear_cooldown

    def _spy_clear(account_id: str, model: str | None = None):
        clear_calls.append(account_id)
        return orig_clear(account_id, model=model)

    monkeypatch.setattr(rotator, "clear_cooldown", _spy_clear)
    sync_res = asyncio.run(
        extension_bridge.sync_pool_cookies_only(
            cookies,
            runtime_state=rt,
            reason="alarm",
            version="2.1.0",
            browser_hint="edge",
            instance_id="br_edge_1",
            browser_label="Edge 个人1",
        )
    )
    assert sync_res["ok"] is True
    assert sync_res["updated_count"] == 1
    assert sync_res["changed_count"] == 0
    assert clear_calls == []


def test_update_browser_profile_setting_persists_prefs(tmp_path, monkeypatch):
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.browser import extension_bridge

    monkeypatch.setattr(settings, "data_dir", tmp_path)

    res = extension_bridge.update_browser_profile_setting(
        "edge:Profile 1",
        auto_launch=False,
        display_name="Edge 配置2",
    )
    assert res["ok"] is True
    assert res["disabled_profiles"] == ["edge:Profile 1"]
    assert res["profile_aliases"] == {"edge:Profile 1": "Edge 配置2"}

    prefs = extension_bridge.load_launcher_prefs()
    assert prefs["disabled_profiles"] == ["edge:Profile 1"]
    assert prefs["profile_aliases"] == {"edge:Profile 1": "Edge 配置2"}


def test_same_browser_two_profiles_match_exact_instance_ids(tmp_path, monkeypatch):
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.browser import extension_bridge

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    extension_bridge._instances.clear()
    extension_bridge._pending_futures.clear()

    _, _, _, rt = _make_runtime(tmp_path, monkeypatch)

    fake_root = tmp_path / "EdgeUserData"
    for prof_dir, iid in [
        ("Default", "br_aaaa1111bbbb"),
        ("Profile 1", "br_cccc2222dddd"),
    ]:
        p = fake_root / prof_dir
        (p / "Local Extension Settings" / extension_bridge.EXTENSION_ID).mkdir(
            parents=True
        )
        (
            p
            / "Local Extension Settings"
            / extension_bridge.EXTENSION_ID
            / "000003.log"
        ).write_bytes(f'{{"instanceId":"{iid}"}}'.encode())
        (p / "Secure Preferences").write_text(
            f'{{"extensions":{{"settings":{{"{extension_bridge.EXTENSION_ID}":{{"location":4}}}}}}}}',
            encoding="utf-8",
        )
    (fake_root / "Local State").write_text(
        '{"profile":{"info_cache":{"Default":{"name":"配置1"},"Profile 1":{"name":"配置2"}}}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        extension_bridge,
        "_browser_roots",
        lambda: [("edge", "Microsoft Edge", fake_root)],
    )

    extension_bridge.mark_extension_seen(
        version="2.1.0",
        browser_hint="edge",
        instance_id="br_aaaa1111bbbb",
        browser_label="Microsoft Edge",
    )
    extension_bridge.mark_extension_seen(
        version="2.1.0",
        browser_hint="edge",
        instance_id="br_cccc2222dddd",
        browser_label="Microsoft Edge",
    )

    overview = extension_bridge.get_browsers_overview(rt)
    assert len(overview["profiles"]) == 2
    by_dir = {p["profile_dir"]: p for p in overview["profiles"]}
    assert by_dir["Default"]["connected"] is True
    assert by_dir["Default"]["instance_id"] == "br_aaaa1111bbbb"
    assert by_dir["Profile 1"]["connected"] is True
    assert by_dir["Profile 1"]["instance_id"] == "br_cccc2222dddd"


def test_uninstalled_extension_storage_remnants_are_ignored(tmp_path, monkeypatch):
    import json

    from aistudio_api.infrastructure.browser import extension_bridge

    # 1. Edge: Profile 1 卸载了扩展，但残留 Local Extension Settings/<ID>；Profile 2 仍装有扩展但禁用(state=0)；Profile 3 正常启用
    edge_root = tmp_path / "EdgeUserData"
    p1 = edge_root / "Profile 1"
    (p1 / "Local Extension Settings" / extension_bridge.EXTENSION_ID).mkdir(
        parents=True
    )
    (p1 / "Secure Preferences").write_text(
        '{"extensions":{"settings":{}}}', encoding="utf-8"
    )

    p2 = edge_root / "Profile 2"
    p2.mkdir(parents=True)
    (p2 / "Secure Preferences").write_text(
        json.dumps(
            {
                "extensions": {
                    "settings": {
                        extension_bridge.EXTENSION_ID: {"location": 4, "state": 0}
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    p3 = edge_root / "Profile 3"
    p3.mkdir(parents=True)
    (p3 / "Secure Preferences").write_text(
        json.dumps(
            {
                "extensions": {
                    "settings": {extension_bridge.EXTENSION_ID: {"location": 4}}
                }
            }
        ),
        encoding="utf-8",
    )

    # 2. Firefox: 卸载扩展后仅残留 browser-extension-data/<FF_ID>
    ff_prof = tmp_path / "FirefoxProfiles" / "abc.default-release"
    (ff_prof / "browser-extension-data" / extension_bridge.FIREFOX_EXTENSION_ID).mkdir(
        parents=True
    )
    (ff_prof / "extensions.json").write_text('{"addons":[]}', encoding="utf-8")

    monkeypatch.setattr(
        extension_bridge,
        "_browser_roots",
        lambda: [("edge", "Microsoft Edge", edge_root)],
    )
    monkeypatch.setattr(
        extension_bridge,
        "_iter_firefox_profiles",
        lambda: [("default-release", ff_prof)],
    )
    monkeypatch.setattr(extension_bridge, "load_launcher_prefs", dict)

    profiles = extension_bridge.discover_extension_profiles()
    keys = [p["profile_key"] for p in profiles]
    assert "edge:Profile 1" not in keys
    assert "firefox:default-release" not in keys
    assert keys == ["edge:Profile 2", "edge:Profile 3"]

    launched: list[str] = []
    monkeypatch.setattr(
        extension_bridge,
        "open_pg_in_real_browser",
        lambda url, *, preferred_browser=None, profile_dir=None: (
            launched.append(f"{preferred_browser}:{profile_dir}") or {"ok": True}
        ),
    )
    res = extension_bridge.launch_enabled_extension_browsers()
    assert launched == ["edge:Profile 3"]
    assert "edge:Profile 2" in res["skipped"]


def test_parse_emails_from_ogs_html_extra_attrs_and_no_primary_overwrite():
    from aistudio_api.infrastructure.account.cookie_parser import (
        parse_emails_from_ogs_html,
    )

    html = (
        '"oPEP7c":"fallback@gmail.com" '
        '<a href="/?authuser=0" data-au="0" class="item" data-email="alpha@gmail.com">A</a>'
        "<a data-email='beta&#64;gmail.com' tabindex='0' data-au='1'>B</a>"
    )
    assert parse_emails_from_ogs_html(html, "0") == {
        "0": "alpha@gmail.com",
        "1": "beta@gmail.com",
    }


def test_extension_sync_repairs_duplicate_u0_slots_on_anchor_match(
    tmp_path, monkeypatch
):
    store, service, _, rt = _make_runtime(tmp_path, monkeypatch)
    storage = {
        "cookies": [
            {"name": "SAPISID", "value": "same-anchor"},
            {"name": "SID", "value": "same-sid"},
            {"name": "HSID", "value": "same-hsid"},
            {"name": "__Secure-1PSIDTS", "value": "ts-old"},
        ]
    }
    acc_a = store.save_account(
        name="Acc A",
        email="a@gmail.com",
        storage_state=storage,
        auth_user="0",
        cookie_id="cid_shared",
    )
    acc_b = store.save_account(
        name="Acc B",
        email="b@gmail.com",
        storage_state=storage,
        auth_user="0",  # 模拟两个号都被误写成 u/0
        cookie_id="cid_shared",
    )

    refreshed_paths: list[tuple[str, bool]] = []

    class _FakeSession:
        def __init__(self, path):
            self.active_context = SimpleNamespace(auth_file=str(path))

        async def transition_to_account(self, auth_file, force_refresh=False):
            refreshed_paths.append((str(auth_file), bool(force_refresh)))

    rt.client = SimpleNamespace(
        session=_FakeSession(service.get_account_auth_path(acc_b.id))
    )

    payload = [
        {"name": "SAPISID", "value": "same-anchor", "domain": ".google.com"},
        {"name": "SID", "value": "same-sid", "domain": ".google.com"},
        {"name": "HSID", "value": "same-hsid", "domain": ".google.com"},
        {"name": "__Secure-1PSIDTS", "value": "ts-new", "domain": ".google.com"},
    ]
    res = asyncio.run(
        extension_bridge.sync_pool_cookies_only(
            payload,
            runtime_state=rt,
            reason="popup-manual",
            emails_map={"0": "a@gmail.com", "1": "b@gmail.com"},
        )
    )
    assert res["ok"] is True
    assert store.get_account(acc_a.id).auth_user == "0"
    assert store.get_account(acc_b.id).auth_user == "1"
    assert refreshed_paths and refreshed_paths[0][1] is True


def test_extension_sync_manual_probes_when_duplicate_u0_and_no_emails_map(
    tmp_path, monkeypatch
):
    store, _, _, rt = _make_runtime(tmp_path, monkeypatch)
    storage = {
        "cookies": [
            {"name": "SAPISID", "value": "same-anchor-2"},
            {"name": "SID", "value": "same-sid-2"},
            {"name": "HSID", "value": "same-hsid-2"},
            {"name": "__Secure-1PSIDTS", "value": "ts-1"},
        ]
    }
    acc_a = store.save_account(
        name="Acc A",
        email="a@gmail.com",
        storage_state=storage,
        auth_user="0",
        cookie_id="cid_dup",
    )
    acc_b = store.save_account(
        name="Acc B",
        email="b@gmail.com",
        storage_state=storage,
        auth_user="0",
        cookie_id="cid_dup",
    )

    async def _fake_probe(*args, **kwargs):
        return {"0": "a@gmail.com", "1": "b@gmail.com"}

    monkeypatch.setattr(
        "aistudio_api.infrastructure.account.cookie_parser.probe_account_emails_map",
        _fake_probe,
    )
    payload = [
        {"name": "SAPISID", "value": "same-anchor-2", "domain": ".google.com"},
        {"name": "SID", "value": "same-sid-2", "domain": ".google.com"},
        {"name": "HSID", "value": "same-hsid-2", "domain": ".google.com"},
        {"name": "__Secure-1PSIDTS", "value": "ts-2", "domain": ".google.com"},
    ]
    res = asyncio.run(
        extension_bridge.sync_pool_cookies_only(
            payload, runtime_state=rt, reason="popup-manual"
        )
    )
    assert res["ok"] is True
    assert store.get_account(acc_a.id).auth_user == "0"
    assert store.get_account(acc_b.id).auth_user == "1"


def test_extension_sync_blocks_partial_emails_map_from_creating_duplicate_u0(
    tmp_path, monkeypatch
):
    store, _, _, rt = _make_runtime(tmp_path, monkeypatch)
    storage = {
        "cookies": [
            {"name": "SAPISID", "value": "same-anchor-3"},
            {"name": "SID", "value": "same-sid-3"},
            {"name": "HSID", "value": "same-hsid-3"},
            {"name": "__Secure-1PSIDTS", "value": "ts-1"},
        ]
    }
    acc_a = store.save_account(
        name="Acc A",
        email="a@gmail.com",
        storage_state=storage,
        auth_user="0",
        cookie_id="cid_safe",
    )
    acc_b = store.save_account(
        name="Acc B",
        email="b@gmail.com",
        storage_state=storage,
        auth_user="1",
        cookie_id="cid_safe",
    )

    payload = [
        {"name": "SAPISID", "value": "same-anchor-3", "domain": ".google.com"},
        {"name": "SID", "value": "same-sid-3", "domain": ".google.com"},
        {"name": "HSID", "value": "same-hsid-3", "domain": ".google.com"},
        {"name": "__Secure-1PSIDTS", "value": "ts-2", "domain": ".google.com"},
    ]
    # 模拟异常/不完整的 emails_map 仅上报 B -> 0（缺失 A），绝不能把 B 也写成 u/0 与 A 撞槽！
    res = asyncio.run(
        extension_bridge.sync_pool_cookies_only(
            payload,
            runtime_state=rt,
            reason="popup-manual",
            emails_map={"0": "b@gmail.com"},
        )
    )
    assert res["ok"] is True
    assert store.get_account(acc_a.id).auth_user == "0"
    assert store.get_account(acc_b.id).auth_user == "1"


def test_extension_import_all_uses_browser_fallback_emails_map_and_distinct_slots(
    tmp_path, monkeypatch
):
    store, _, _, rt = _make_runtime(tmp_path, monkeypatch)
    seen_fb: list[Any] = []

    async def _fake_probe_infinite(cookie_dict, *, fallback_emails_map=None, **kwargs):
        seen_fb.append(fallback_emails_map)
        fb = fallback_emails_map or {}
        return [
            {
                "auth_user": "0",
                "email": fb.get("0"),
                "tier": "Pro",
            },
            {
                "auth_user": "1",
                "email": fb.get("1"),
                "tier": "Free",
            },
        ]

    monkeypatch.setattr(
        "aistudio_api.infrastructure.account.cookie_parser.probe_google_accounts_infinite",
        _fake_probe_infinite,
    )
    stores = [
        [
            {"name": "SAPISID", "value": "imp-anchor", "domain": ".google.com"},
            {"name": "SID", "value": "imp-sid", "domain": ".google.com"},
            {"name": "HSID", "value": "imp-hsid", "domain": ".google.com"},
        ]
    ]
    res = asyncio.run(
        extension_bridge.import_all_from_extension(
            stores,
            runtime_state=rt,
            emails_map={"0": "a@gmail.com", "1": "b@gmail.com"},
            emails_map_store_index=0,
        )
    )
    assert res["ok"] is True
    assert seen_fb == [{"0": "a@gmail.com", "1": "b@gmail.com"}]
    by_email = {a.email: a.auth_user for a in store.list_accounts()}
    assert by_email == {"a@gmail.com": "0", "b@gmail.com": "1"}
