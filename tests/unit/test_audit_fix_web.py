"""安全审计修复回归测试（fix-web：扩展、本地桥接、浏览器 Cookie 与前端契约）。"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from aistudio_api.api.state import RuntimeState
from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.application.account_service import AccountService
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.browser import (
    browser_cookies,
    browser_session,
    extension_bridge,
)
from aistudio_api.infrastructure.gateway.session import SessionContext

PROJECT_ROOT = Path(__file__).resolve().parents[2]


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


def _make_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    accounts_dir = tmp_path / "accounts"
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("AISTUDIO_ACCOUNTS_DIR", str(accounts_dir))
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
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


# ---------------------------------------------------------------------------
# Decision 1 (AUTH-02 + WEB-01) & WEB-05: Dual Browser Extensions
# ---------------------------------------------------------------------------


def test_dual_extensions_synced_and_permissions_narrowed() -> None:
    chrome_dir = PROJECT_ROOT / "extension"
    ff_dir = PROJECT_ROOT / "extension-firefox"

    assert (chrome_dir / "background.js").read_bytes() == (
        ff_dir / "background.js"
    ).read_bytes()
    assert (chrome_dir / "popup.html").read_bytes() == (
        ff_dir / "popup.html"
    ).read_bytes()
    assert (chrome_dir / "popup.js").read_bytes() == (ff_dir / "popup.js").read_bytes()

    for mpath in (chrome_dir / "manifest.json", ff_dir / "manifest.json"):
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        perms = manifest["host_permissions"]
        assert "*://*.google.com/*" not in perms
        assert "https://aistudio.google.com/*" in perms
        assert "https://accounts.google.com/*" in perms
        assert "https://alkalimakersuite-pa.clients6.google.com/*" in perms
        assert "http://127.0.0.1/*" in perms
        assert "http://localhost/*" in perms


def test_extension_background_and_popup_security_contracts() -> None:
    bg = (PROJECT_ROOT / "extension" / "background.js").read_text(encoding="utf-8")
    popup_html = (PROJECT_ROOT / "extension" / "popup.html").read_text(encoding="utf-8")
    popup_js = (PROJECT_ROOT / "extension" / "popup.js").read_text(encoding="utf-8")

    # Local pairing token header & 401/extension_token_required pause/recovery
    assert "X-Aistudio-Ext-Token" in bg
    assert "localExtToken" in bg
    assert "extension_token_required" in bg
    assert "localAuthPaused" in bg
    assert "localExtTokenInput" in popup_html
    assert "localExtTokenInput" in popup_js

    # Remote HTTPS enforcement + explicit opt-in checkbox
    assert "allowInsecureRemoteHttp" in bg
    assert "allowInsecureHttpCheckbox" in popup_html
    assert "allowInsecureRemoteHttp" in popup_js
    assert "parsed.protocol !== 'https:'" in bg
    assert "parsed.protocol !== 'http:' && parsed.protocol !== 'https:'" in bg
    assert "parsed.protocol !== 'http:' && parsed.protocol !== 'https:'" in popup_js

    # Long-poll AbortController timeout & immediate abort on settings change/pause
    assert "LONG_POLL_TIMEOUT_MS" in bg
    assert "abortActiveLongPoll()" in bg
    assert "activeLongPollController" in bg

    # Status message never echoes plaintext secrets
    assert "buildPublicSettings(settings)" in bg
    assert "hasLocalExtToken" in bg
    assert "hasRemotePassword" in bg
    assert "keepExistingLocalExtToken" in popup_js
    assert "keepExistingRemotePassword" in popup_js

    # Firefox container isolation & Chrome MV3 storage.session + alarms resilience
    assert "isDefaultCookieStore(storeId)" in bg
    assert "firefox-default" in bg
    assert "storage?.session" in bg
    assert "ALARM_PASSIVE_SYNC" in bg


# ---------------------------------------------------------------------------
# WEB-02: Strict browser executable resolution & launch args
# ---------------------------------------------------------------------------


def test_find_real_browser_executable_strict_never_cross_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_pf = tmp_path / "ProgramFiles"
    fake_pf86 = tmp_path / "ProgramFilesX86"
    fake_local = tmp_path / "LocalAppData"
    edge_exe = fake_pf86 / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    edge_exe.parent.mkdir(parents=True)
    edge_exe.write_bytes(b"")

    monkeypatch.setattr(extension_bridge.sys, "platform", "win32")
    monkeypatch.setenv("PROGRAMFILES", str(fake_pf))
    monkeypatch.setenv("PROGRAMFILES(X86)", str(fake_pf86))
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setattr(extension_bridge, "load_launcher_prefs", dict)

    # Strict mode: requesting Firefox MUST NOT return msedge.exe
    exe, family = extension_bridge.find_real_browser_executable("firefox", strict=True)
    assert (exe, family) == (None, None)

    # Strict mode: requesting Chrome MUST NOT return msedge.exe
    exe_c, fam_c = extension_bridge.find_real_browser_executable("chrome", strict=True)
    assert (exe_c, fam_c) == (None, None)

    # Strict mode: requesting Edge finds Edge with family="edge"
    exe_e, fam_e = extension_bridge.find_real_browser_executable("edge", strict=True)
    assert exe_e == str(edge_exe)
    assert fam_e == "edge"

    # Non-strict mode allows fallback and reports actual family ("edge")
    exe_fb, fam_fb = extension_bridge.find_real_browser_executable(
        "firefox", strict=False
    )
    assert exe_fb == str(edge_exe)
    assert fam_fb == "edge"

    # open_pg_in_real_browser refuses when preferred browser is missing (AGENT.md §4.7)
    res = extension_bridge.open_pg_in_real_browser(
        preferred_browser="firefox", profile_dir="default-release"
    )
    assert res["ok"] is False
    assert "未找到指定浏览器" in res["error"]


def test_profile_dir_validation_rejects_malicious_inputs() -> None:
    for bad in ("../evil", "Profile:1", 'Profile"1', "-flag", "a/b", "a\\b", "x;id"):
        with pytest.raises(ValueError):
            extension_bridge._validate_safe_profile_dir(bad)

    res_dbg = extension_bridge.open_firefox_debug_page(profile_dir="../escape")
    assert res_dbg["ok"] is False
    res_rst = extension_bridge.restart_browser_for_legacy_extension(
        browser_hint="edge", profile_dir="Profile:bad"
    )
    assert res_rst["ok"] is False


# ---------------------------------------------------------------------------
# CORE-04 & AUTH-10: Atomic JSON persistence + lock + bounded _instances
# ---------------------------------------------------------------------------


def test_extension_bridge_atomic_persistence_and_concurrent_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_runtime(tmp_path, monkeypatch)
    write_calls: list[tuple[Path, int | None]] = []
    orig_atomic = extension_bridge.atomic_write_json

    def _spy_atomic(path, data, *, compact=False, mode=None):
        write_calls.append((Path(path), mode))
        return orig_atomic(path, data, compact=compact, mode=mode)

    monkeypatch.setattr(extension_bridge, "atomic_write_json", _spy_atomic)

    extension_bridge.save_launcher_prefs({"consent": "accepted"})
    extension_bridge.mark_pending_post_update_reload()

    errors: list[Exception] = []

    def _worker(idx: int) -> None:
        try:
            extension_bridge._record_instance_binding(
                instance_id=f"br_thread_{idx:02d}",
                browser_hint="chrome",
                browser_label=f"Chrome {idx}",
                cookie_ids={f"cid_{idx}"},
                account_ids=[f"acc_{idx}"],
                anchor=f"anc_{idx}",
            )
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    records = extension_bridge._load_instance_records()
    assert len(records) == 12
    assert all(mode == 0o600 for _, mode in write_calls)
    assert not list((tmp_path / "data").glob("*.json.tmp"))


def test_instances_capacity_bounded_and_evicts_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(extension_bridge, "_instances", {})
    now = 10_000.0
    monkeypatch.setattr(extension_bridge.time, "time", lambda: now)

    for i in range(extension_bridge._MAX_INSTANCES + 20):
        now += 1.0
        extension_bridge._ensure_instance(f"br_inst_{i:03d}", version="2.3.7")

    assert len(extension_bridge._instances) <= extension_bridge._MAX_INSTANCES
    assert (
        f"br_inst_{extension_bridge._MAX_INSTANCES + 19:03d}"
        in extension_bridge._instances
    )
    assert "br_inst_000" not in extension_bridge._instances


# ---------------------------------------------------------------------------
# CORE-07 & CORE-02: Exact path match + atomic transition + locked activation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_uses_exact_path_and_atomic_transition_without_mutating_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, service, _, rt = _make_runtime(tmp_path, monkeypatch)
    acc1 = store.save_account(
        name="Acc 1",
        email="acc1@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "anchor-1"},
                {"name": "SID", "value": "sid-old-1"},
                {"name": "HSID", "value": "hsid-1"},
            ]
        },
        auth_user="0",
        cookie_id="cid_1",
    )
    acc2 = store.save_account(
        name="Acc 2",
        email="acc2@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "anchor-2"},
                {"name": "SID", "value": "sid-old-2"},
                {"name": "HSID", "value": "hsid-2"},
            ]
        },
        auth_user="0",
        cookie_id="cid_2",
    )

    acc1_auth = service.get_account_auth_path(acc1.id)
    acc2_auth = service.get_account_auth_path(acc2.id)
    assert acc1_auth is not None and acc2_auth is not None

    # Active context points to acc1 with an in-flight snapshot dict
    in_flight_cookies = {"SAPISID": "anchor-1", "SID": "sid-old-1"}
    active_ctx = SessionContext(
        auth_file=str(acc1_auth),
        cookies=in_flight_cookies,
        auth_user="0",
        cookie_id="cid_1",
    )
    transition_mock = AsyncMock()
    rt.client = SimpleNamespace(
        session=SimpleNamespace(
            active_context=active_ctx,
            transition_to_account=transition_mock,
        )
    )  # type: ignore[assignment]

    # Syncing acc2 MUST NOT trigger transition for acc1
    res2 = await extension_bridge.sync_pool_cookies_only(
        [
            {"name": "SAPISID", "value": "anchor-2", "domain": ".google.com"},
            {"name": "SID", "value": "sid-new-2", "domain": ".google.com"},
            {"name": "HSID", "value": "hsid-2", "domain": ".google.com"},
        ],
        runtime_state=rt,
        reason="manual",
    )
    assert res2["ok"] is True
    transition_mock.assert_not_awaited()
    assert in_flight_cookies["SID"] == "sid-old-1"

    # Syncing acc1 MUST call transition_to_account(..., force_refresh=True)
    # and MUST NOT mutate the old in-flight snapshot dict in place!
    res1 = await extension_bridge.sync_pool_cookies_only(
        [
            {"name": "SAPISID", "value": "anchor-1", "domain": ".google.com"},
            {"name": "SID", "value": "sid-new-1", "domain": ".google.com"},
            {"name": "HSID", "value": "hsid-1", "domain": ".google.com"},
        ],
        runtime_state=rt,
        reason="manual",
    )
    assert res1["ok"] is True
    transition_mock.assert_awaited_once_with(str(acc1_auth), force_refresh=True)
    assert in_flight_cookies["SID"] == "sid-old-1"


@pytest.mark.asyncio
async def test_import_all_uses_activate_account_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, service, _, rt = _make_runtime(tmp_path, monkeypatch)
    fake_session: Any = SimpleNamespace(active_context=None)
    rt.client = SimpleNamespace(session=fake_session)  # type: ignore[assignment]

    async def _fake_probe_infinite(_cookies, **_kw):
        return [
            {
                "auth_user": "0",
                "email": "first@example.com",
                "tier": "Free",
                "status_code": 200,
            }
        ]

    monkeypatch.setattr(
        "aistudio_api.infrastructure.account.cookie_parser.probe_google_accounts_infinite",
        _fake_probe_infinite,
    )

    locked_spy = AsyncMock()
    monkeypatch.setattr(
        "aistudio_api.application.account_orchestrator.activate_account_locked",
        locked_spy,
    )

    res = await extension_bridge.import_all_from_extension(
        [
            [
                {"name": "SAPISID", "value": "sapi-first", "domain": ".google.com"},
                {"name": "SID", "value": "sid-first", "domain": ".google.com"},
                {"name": "HSID", "value": "hsid-first", "domain": ".google.com"},
            ]
        ],
        runtime_state=rt,
    )
    assert res["ok"] is True
    assert locked_spy.await_count == 1
    assert locked_spy.await_args is not None
    call_kwargs = locked_spy.await_args.kwargs
    assert call_kwargs["account_svc"] is service
    assert call_kwargs["session"] is fake_session
    assert call_kwargs["require_enabled"] is True


# ---------------------------------------------------------------------------
# WEB-08: browser_cookies & browser_session hardening
# ---------------------------------------------------------------------------


def test_browser_cookies_blocks_evilgoogle_and_handles_special_uri_chars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Directory name containing #, ?, %, spaces to test URI escaping
    tricky_dir = tmp_path / "prof #1 %20 special"
    tricky_dir.mkdir(parents=True)

    # 1. Firefox sqlite with evilgoogle.com spoofing attempt
    ff_db = tricky_dir / "cookies.sqlite"
    conn = sqlite3.connect(ff_db)
    try:
        conn.execute("CREATE TABLE moz_cookies (host TEXT, name TEXT, value TEXT)")
        conn.executemany(
            "INSERT INTO moz_cookies (host, name, value) VALUES (?, ?, ?)",
            [
                (".google.com", "SAPISID", "legit_sapisid"),
                ("evilgoogle.com", "SAPISID", "evil_sapisid"),
                (".evilgoogle.com", "SID", "evil_sid"),
                ("google.com", "SID", "legit_sid"),
                ("aistudio.google.com", "SID", "aistudio_sid"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    ff_cookies = browser_cookies.read_google_cookies_from_profile(ff_db)
    assert ff_cookies["SAPISID"] == "legit_sapisid"
    assert ff_cookies["SID"] == "aistudio_sid"

    # 2. Chromium sqlite (plain values for cross-platform check)
    chrome_net = tricky_dir / "Default" / "Network"
    chrome_net.mkdir(parents=True)
    ch_db = chrome_net / "Cookies"
    conn = sqlite3.connect(ch_db)
    try:
        conn.execute(
            "CREATE TABLE cookies (host_key TEXT, name TEXT, encrypted_value BLOB, value TEXT)"
        )
        conn.executemany(
            "INSERT INTO cookies (host_key, name, encrypted_value, value) VALUES (?, ?, ?, ?)",
            [
                (".google.com", "SAPISID", b"", "ch_legit_sapi"),
                ("evilgoogle.com", "SAPISID", b"", "ch_evil_sapi"),
                ("notgoogle.com", "SID", b"", "ch_evil_sid"),
                (".google.com", "SID", b"", "ch_legit_sid"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    ch_cookies = browser_cookies.read_google_cookies_from_profile(ch_db)
    assert ch_cookies["SAPISID"] == "ch_legit_sapi"
    assert ch_cookies["SID"] == "ch_legit_sid"


def test_browser_session_blocks_path_traversal_and_removes_blind_borrow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "aistudio_api.config.settings",
        SimpleNamespace(data_dir=str(tmp_path)),
        raising=False,
    )
    for bad_id in ("", "..", "../escape", "a/b", "a\\b", ".hidden", "x\x00y"):
        with pytest.raises(ValueError):
            browser_session.profile_dir(bad_id)
        assert browser_session.has_profile(bad_id) is False

    src_text = (
        PROJECT_ROOT
        / "src"
        / "aistudio_api"
        / "infrastructure"
        / "browser"
        / "browser_session.py"
    ).read_text(encoding="utf-8")
    assert "pick_profile_with_login" not in src_text


# ---------------------------------------------------------------------------
# WEB-09 / WEB-06 / WEB-07 / WEB-03 / WEB-04: Cleanup & frontend contracts
# ---------------------------------------------------------------------------


def test_deprecated_stubs_removed_and_frontend_contracts_present() -> None:
    assert not hasattr(extension_bridge, "broadcast_password_sync")
    assert not (PROJECT_ROOT / "web" / "src" / "utils" / "extensionBridge.ts").exists()

    vite_cfg = (PROJECT_ROOT / "web" / "vite.config.ts").read_text(encoding="utf-8")
    for prefix in ("'/pool'", "'/admin'", "'/system'"):
        assert prefix in vite_cfg

    pool_ts = (PROJECT_ROOT / "web" / "src" / "api" / "pool.ts").read_text(
        encoding="utf-8"
    )
    assert "`/accounts/" not in pool_ts
    assert "/pool/extension/pairing-token" in pool_ts
    assert "/pool/extension/pairing-token/rotate" in pool_ts

    import_modal = (
        PROJECT_ROOT / "web" / "src" / "components" / "modals" / "CookieImportModal.vue"
    ).read_text(encoding="utf-8")
    assert "/sdcard/Download/aistudio_accounts.json" not in import_modal

    main_ts = (PROJECT_ROOT / "web" / "src" / "main.ts").read_text(encoding="utf-8")
    assert "setUnauthorizedHandler" in main_ts

    safety_grid = (
        PROJECT_ROOT / "web" / "src" / "components" / "config" / "ConfigSafetyGrid.vue"
    ).read_text(encoding="utf-8")
    assert "shortLabel: '较严'" in safety_grid
    assert "shortLabel: '宽松'" in safety_grid

    accounts_ts = (PROJECT_ROOT / "web" / "src" / "types" / "accounts.ts").read_text(
        encoding="utf-8"
    )
    assert "needs_verification?: boolean" in accounts_ts
    assert "verification_reason?: string | null" in accounts_ts
