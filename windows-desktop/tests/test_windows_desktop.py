"""Unit tests for the isolated Windows Pure Local Desktop app (windows-desktop/)."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from starlette.requests import Request

REPO_ROOT = Path(__file__).resolve().parents[2]
DESKTOP_DIR = REPO_ROOT / "windows-desktop"
SRC_DIR = REPO_ROOT / "src"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _load_module_from_path(module_name: str, file_path: Path) -> ModuleType:
    assert file_path.is_file(), f"Expected module file does not exist: {file_path}"
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    assert spec is not None and spec.loader is not None, f"Cannot load spec for {file_path}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _make_asgi_request(
    client_ip: str,
    *,
    host_header: str = "127.0.0.1:8080",
    path: str = "/config",
) -> Request:
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [(b"host", host_header.encode("ascii"))],
        "client": (client_ip, 50000),
        "server": ("127.0.0.1", 8080),
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# 1. File Isolation Test
# ---------------------------------------------------------------------------


def test_desktop_file_isolation() -> None:
    """All Windows Desktop project, runtime, UI, and bundler files live inside windows-desktop/."""
    expected_desktop_files = (
        "AiStudioPgProxy.csproj",
        "desktop_main.py",
        "ui/package.json",
        "scripts/package_windows_desktop.py",
    )
    for rel in expected_desktop_files:
        target = DESKTOP_DIR / rel
        assert target.is_file(), f"Missing isolated desktop file: {target}"
        assert target.stat().st_size > 0, f"Isolated desktop file is empty: {target}"

    # Ensure none of the desktop-specific files leaked into the upstream root or scripts/
    assert not (REPO_ROOT / "AiStudioPgProxy.csproj").exists()
    assert not (REPO_ROOT / "desktop_main.py").exists()
    assert not (REPO_ROOT / "scripts" / "package_windows_desktop.py").exists()


# ---------------------------------------------------------------------------
# 2. Desktop UI Purity Test
# ---------------------------------------------------------------------------


def test_desktop_ui_removed_server_bloat_and_added_simplified_components() -> None:
    """Verify server/VPS/multi-tenant components were removed and simplified desktop cards exist."""
    ui_src = DESKTOP_DIR / "ui" / "src"
    assert ui_src.is_dir(), f"Missing desktop UI src directory: {ui_src}"

    removed_components = (
        "views/LoginView.vue",
        "components/settings/AdminAccessControlCard.vue",
        "components/settings/NetworkAccessCard.vue",
        "components/settings/ApiKeyManagerCard.vue",
        "components/modals/InstallBrowserModal.vue",
        "components/modals/UpdateCheckModal.vue",
        "components/modals/TokenSettingsModal.vue",
        "components/config/VisualConfigEditor.vue",
        "components/dashboard/QuickApiExamples.vue",
    )
    for rel in removed_components:
        assert not (ui_src / rel).exists(), (
            f"Server/multi-tenant bloat component must not exist in desktop UI: {ui_src / rel}"
        )

    required_simplified_components = (
        "components/settings/LocalNetworkCard.vue",
        "components/settings/SimpleApiKeyCard.vue",
        "components/modals/DesktopAboutModal.vue",
    )
    for rel in required_simplified_components:
        comp_path = ui_src / rel
        assert comp_path.is_file(), f"Missing simplified desktop UI component: {comp_path}"
        assert comp_path.stat().st_size > 0, f"Desktop UI component is empty: {comp_path}"

    local_net_card = (
        ui_src / "components" / "settings" / "LocalNetworkCard.vue"
    ).read_text(encoding="utf-8")
    assert "选择允许调用接口的设备范围" not in local_net_card
    assert "仅本机访问" not in local_net_card
    assert "本机 + 局域网默认同时开启" in local_net_card
    assert "host: '0.0.0.0'" in local_net_card

    cookies_view = (ui_src / "views" / "CookiesView.vue").read_text(encoding="utf-8")
    assert "纯 VPS 无人值守直连续期" not in cookies_view
    assert "setup-linux-browser.sh" not in cookies_view
    assert "加载 extension-firefox 目录即可多开另一组 10 账号" not in cookies_view
    assert "会自动打开空白页停留约 3.5 秒后收起至任务栏" in cookies_view
    assert "安装 Chrome/Edge 扩展" in cookies_view
    assert "安装 Firefox 扩展" in cookies_view

    diagnostics_view = (ui_src / "views" / "DiagnosticsView.vue").read_text(encoding="utf-8")
    assert "拦截 / 通过记录" not in diagnostics_view

    accounts_store = (ui_src / "stores" / "accounts.ts").read_text(encoding="utf-8")
    assert "fetchAllInFlight" in accounts_store

    main_form_cs = (DESKTOP_DIR / "MainForm.cs").read_text(encoding="utf-8")
    assert "关闭窗口时" in main_form_cs
    assert "最小化到托盘" in main_form_cs
    assert "直接退出程序" in main_form_cs
    assert "desktop_shell_prefs.json" in main_form_cs
    assert "GetDpiForMonitor" in main_form_cs
    assert "window_width" in main_form_cs
    assert "window_height" in main_form_cs
    assert "window_maximized" in main_form_cs

    launcher_cs = (DESKTOP_DIR / "BrowserSilentLauncher.cs").read_text(encoding="utf-8")
    assert "HasOpenBrowserWindow" in launcher_cs
    assert "already_open" in launcher_cs

    program_cs = (DESKTOP_DIR / "Program.cs").read_text(encoding="utf-8")
    assert "AI Studio PG 反代 · 纯本地端 v1.0.0" in program_cs

    about_modal = (
        ui_src / "components" / "modals" / "DesktopAboutModal.vue"
    ).read_text(encoding="utf-8")
    assert "纯本地端" in about_modal

    readme_md = (DESKTOP_DIR / "README.md").read_text(encoding="utf-8")
    assert "纯本地端" in readme_md
    assert "第四部署形态" not in readme_md


# ---------------------------------------------------------------------------
# 3. desktop_main.py Hook Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_desktop_main_hooks_update_check_and_localhost_only_admin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify desktop_main.py disables online Git updates and enforces localhost-only password-free admin."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text("api_keys: []\n", encoding="utf-8")
    data_dir = tmp_path / "data"
    (data_dir / "accounts").mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(config_file))
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.delenv("AISTUDIO_WEB_PASSWORD", raising=False)
    monkeypatch.delenv("AISTUDIO_LOCAL_HOSTNAMES", raising=False)

    from aistudio_api.api import app as app_module, dependencies, routes_system
    from aistudio_api.application import admin_access, cookie_keepalive
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.gateway import model_defaults
    from aistudio_api.infrastructure.utils import activity_log

    monkeypatch.setattr(activity_log, "_TEST_PEER_NAMES", frozenset())
    monkeypatch.setattr(settings, "web_password", None)
    monkeypatch.setattr(settings, "api_keys", frozenset())
    monkeypatch.setattr(
        admin_access, "admin_access_store", admin_access.AdminAccessStore()
    )
    monkeypatch.setattr(
        admin_access, "auth_rate_limiter", admin_access.AuthRateLimiter()
    )
    model_defaults.invalidate_config_cache()

    orig_dep_eval = dependencies.evaluate_admin_access
    orig_routes_check = getattr(routes_system, "check_system_update", None)
    orig_app_routes = list(app_module.app.router.routes)
    orig_static_dir = getattr(app_module, "static_dir", None)
    orig_index_html_path = getattr(app_module, "index_html_path", None)
    orig_announce = getattr(app_module, "_announce_admin_password", None)
    orig_is_auth_noise = getattr(app_module, "_is_auth_noise", None)
    orig_is_web_auth_enabled = admin_access.is_web_auth_enabled
    orig_get_web_auth_source = admin_access.get_web_auth_source
    orig_is_admin_config_locked = admin_access.is_admin_config_locked
    orig_ensure_initial_password = admin_access.ensure_initial_password
    orig_ext_is_connected = extension_bridge.is_connected
    orig_ext_get_connected = extension_bridge.get_connected_instances
    orig_ext_get_status = extension_bridge.get_status
    orig_ext_discover = extension_bridge.discover_extension_profiles
    orig_ext_request_refresh = extension_bridge.request_refresh
    orig_ck_refresh_all = cookie_keepalive.refresh_all
    orig_ck_silent_loop = cookie_keepalive.silent_browser_keepalive_loop
    prev_desktop_shell = os.environ.get("AISTUDIO_DESKTOP_SHELL")
    prev_cwd = Path.cwd()

    try:
        desktop_mod = _load_module_from_path(
            "windows_desktop_main_under_test",
            DESKTOP_DIR / "desktop_main.py",
        )
        if hasattr(desktop_mod, "install_desktop_hooks") and callable(
            desktop_mod.install_desktop_hooks
        ):
            desktop_mod.install_desktop_hooks()

        # 1) Direct evaluate_admin_access checks: 127.0.0.1 allowed password-free, LAN 192.168.1.50 rejected
        local_decision = dependencies.evaluate_admin_access(
            _make_asgi_request("127.0.0.1", host_header="127.0.0.1:8080")
        )
        assert local_decision["allowed"] is True
        assert local_decision["auth_enabled"] is False

        lan_decision = dependencies.evaluate_admin_access(
            _make_asgi_request("192.168.1.50", host_header="192.168.1.10:8080")
        )
        assert lan_decision["allowed"] is False

        # 2) Live ASGI HTTP route checks against FastAPI app
        local_transport = httpx.ASGITransport(
            app=app_module.app, client=("127.0.0.1", 50000)
        )
        async with httpx.AsyncClient(
            transport=local_transport,
            base_url="http://127.0.0.1:8080",
            headers={"accept": "application/json"},
        ) as local_client:
            upd_resp = await local_client.get("/system/update/check")
            assert upd_resp.status_code == 200
            upd_json: dict[str, Any] = upd_resp.json()
            assert upd_json.get("has_update") is False
            assert "Desktop" in str(upd_json.get("app_version", ""))

            auth_resp = await local_client.get("/auth/check")
            assert auth_resp.status_code == 200
            auth_json = auth_resp.json()
            assert auth_json.get("admin_access_allowed") is True
            assert auth_json.get("auth_enabled") is False

            cr_guide = await local_client.post(
                "/api/desktop/extension/open-install-guide",
                json={"browser": "chromium"},
            )
            assert cr_guide.status_code == 200
            cr_json = cr_guide.json()
            assert isinstance(cr_json.get("ok"), bool)
            assert cr_json.get("browser") == "chromium"
            assert Path(cr_json["directory"]).name == "extension"
            assert cr_json.get("xpi_path") == ""

            ff_guide = await local_client.post(
                "/api/desktop/extension/open-install-guide",
                json={"browser": "firefox"},
            )
            assert ff_guide.status_code == 200
            ff_json = ff_guide.json()
            assert isinstance(ff_json.get("ok"), bool)
            assert ff_json.get("browser") == "firefox"
            assert Path(ff_json["directory"]).name == "extension-firefox"
            assert str(ff_json["target_path"]).startswith(str(ff_json["directory"]))

        lan_transport = httpx.ASGITransport(
            app=app_module.app, client=("192.168.1.50", 50000)
        )
        async with httpx.AsyncClient(
            transport=lan_transport,
            base_url="http://192.168.1.10:8080",
            headers={"accept": "application/json"},
        ) as lan_client:
            lan_auth = await lan_client.get("/auth/check")
            assert lan_auth.status_code == 200
            assert lan_auth.json().get("admin_access_allowed") is False

            lan_cfg = await lan_client.get("/config")
            assert lan_cfg.status_code == 403

            lan_guide = await lan_client.post(
                "/api/desktop/extension/open-install-guide",
                json={"browser": "chromium"},
            )
            assert lan_guide.status_code == 403
    finally:
        dependencies.evaluate_admin_access = orig_dep_eval
        admin_access.is_web_auth_enabled = orig_is_web_auth_enabled
        admin_access.get_web_auth_source = orig_get_web_auth_source
        admin_access.is_admin_config_locked = orig_is_admin_config_locked
        admin_access.ensure_initial_password = orig_ensure_initial_password
        extension_bridge.is_connected = orig_ext_is_connected
        extension_bridge.get_connected_instances = orig_ext_get_connected
        extension_bridge.get_status = orig_ext_get_status
        extension_bridge.discover_extension_profiles = orig_ext_discover
        extension_bridge.request_refresh = orig_ext_request_refresh
        cookie_keepalive.refresh_all = orig_ck_refresh_all
        cookie_keepalive.silent_browser_keepalive_loop = orig_ck_silent_loop
        if orig_routes_check is not None:
            routes_system.check_system_update = orig_routes_check
        if orig_static_dir is not None:
            app_module.static_dir = orig_static_dir
        if orig_index_html_path is not None:
            app_module.index_html_path = orig_index_html_path
        if orig_announce is not None:
            app_module._announce_admin_password = orig_announce
        if orig_is_auth_noise is not None:
            app_module._is_auth_noise = orig_is_auth_noise
        app_module.app.router.routes[:] = orig_app_routes
        app_module.app.openapi_schema = None
        if prev_desktop_shell is None:
            os.environ.pop("AISTUDIO_DESKTOP_SHELL", None)
        else:
            os.environ["AISTUDIO_DESKTOP_SHELL"] = prev_desktop_shell
        os.chdir(prev_cwd)
        model_defaults.invalidate_config_cache()


@pytest.mark.asyncio
async def test_manual_delete_offline_empty_instance_and_closed_browser_auto_wakeup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify manual × deletion of offline 0-account instances and auto-relaunch of closed browsers."""
    import time as time_mod

    config_file = tmp_path / "config.yaml"
    config_file.write_text("api_keys: []\n", encoding="utf-8")
    data_dir = tmp_path / "data"
    (data_dir / "accounts").mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(config_file))
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.delenv("AISTUDIO_WEB_PASSWORD", raising=False)

    from aistudio_api.api import app as app_module, dependencies
    from aistudio_api.application import admin_access, cookie_keepalive
    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.gateway import model_defaults
    from aistudio_api.infrastructure.utils import activity_log

    monkeypatch.setattr(activity_log, "_TEST_PEER_NAMES", frozenset())
    model_defaults.invalidate_config_cache()

    orig_dep_eval = dependencies.evaluate_admin_access
    orig_app_routes = list(app_module.app.router.routes)
    orig_is_auth_noise = app_module._is_auth_noise
    orig_is_web_auth_enabled = admin_access.is_web_auth_enabled
    orig_get_web_auth_source = admin_access.get_web_auth_source
    orig_is_admin_config_locked = admin_access.is_admin_config_locked
    orig_ensure_initial_password = admin_access.ensure_initial_password
    orig_ext_is_connected = extension_bridge.is_connected
    orig_ext_get_connected = extension_bridge.get_connected_instances
    orig_ext_get_status = extension_bridge.get_status
    orig_ext_discover = extension_bridge.discover_extension_profiles
    orig_ext_request_refresh = extension_bridge.request_refresh
    orig_ck_refresh_all = cookie_keepalive.refresh_all
    orig_ck_silent_loop = cookie_keepalive.silent_browser_keepalive_loop
    orig_instances = dict(extension_bridge._instances)
    orig_state = dict(extension_bridge._state)
    prev_cwd = Path.cwd()

    try:
        desktop_mod = _load_module_from_path(
            "windows_desktop_main_wakeup_test",
            DESKTOP_DIR / "desktop_main.py",
        )
        desktop_mod.install_desktop_hooks()

        # Seed two persisted records: one offline 0-account record, one online record
        extension_bridge._save_instance_records(
            {
                "br_dead_ff": {
                    "instance_id": "br_dead_ff",
                    "browser_hint": "firefox",
                    "browser_label": "Mozilla Firefox",
                    "cookie_ids": [],
                    "account_ids": [],
                    "anchors": [],
                    "last_sync_at": time_mod.time() - 300,
                },
                "br_live_ff": {
                    "instance_id": "br_live_ff",
                    "browser_hint": "firefox",
                    "browser_label": "Mozilla Firefox",
                    "cookie_ids": [],
                    "account_ids": [],
                    "anchors": [],
                    "last_sync_at": time_mod.time() - 5,
                },
            }
        )
        extension_bridge._instances.clear()
        extension_bridge._instances["br_live_ff"] = {
            "instance_id": "br_live_ff",
            "browser_hint": "firefox",
            "browser_label": "Mozilla Firefox",
            "extension_version": "2.3.10",
            "last_seen_at": time_mod.time(),
        }

        running_set: set[str] = {"firefox"}
        monkeypatch.setattr(
            desktop_mod, "_get_running_browser_families", lambda: set(running_set)
        )

        # 1) Offline record is NOT auto-deleted; online record cannot be deleted; LAN cannot delete
        lan_transport = httpx.ASGITransport(
            app=app_module.app, client=("192.168.1.50", 50000)
        )
        async with httpx.AsyncClient(
            transport=lan_transport,
            base_url="http://192.168.1.10:8080",
        ) as lan_client:
            lan_del = await lan_client.delete(
                "/api/desktop/extension/instances/br_dead_ff"
            )
            assert lan_del.status_code == 403

        local_transport = httpx.ASGITransport(
            app=app_module.app, client=("127.0.0.1", 50000)
        )
        async with httpx.AsyncClient(
            transport=local_transport,
            base_url="http://127.0.0.1:8080",
        ) as local_client:
            # Online instance rejected with 400
            online_del = await local_client.delete(
                "/api/desktop/extension/instances/br_live_ff"
            )
            assert online_del.status_code == 400

            # Offline 0-account instance manually deleted via × returns 200
            offline_del = await local_client.delete(
                "/api/desktop/extension/instances/br_dead_ff"
            )
            assert offline_del.status_code == 200
            assert offline_del.json()["deleted_instance_id"] == "br_dead_ff"
            assert "br_dead_ff" not in extension_bridge._load_instance_records()
            assert "br_live_ff" in extension_bridge._load_instance_records()

        # 2) Simulate user closing Firefox: running_set becomes empty -> immediate offline (no 90s lag!)
        running_set.clear()
        assert extension_bridge.is_connected() is False

        # 3) Clicking import auto-launches Firefox (-P, minimized) and waits for extension to reconnect
        monkeypatch.setattr(
            extension_bridge,
            "discover_extension_profiles",
            lambda: [
                {
                    "profile_key": "firefox:default-esr",
                    "browser": "firefox",
                    "browser_name": "Mozilla Firefox",
                    "profile_dir": "default-esr",
                    "extension_installed": True,
                    "extension_enabled": True,
                    "auto_launch": True,
                }
            ],
        )
        monkeypatch.setattr(
            extension_bridge,
            "find_real_browser_executable",
            lambda preferred, strict=True: (r"C:\Fake\firefox.exe", "firefox"),
        )

        spawned_cmds: list[list[str]] = []

        def _fake_popen(args: list[str], **kwargs: Any) -> object:
            spawned_cmds.append(list(args))
            # Simulate Firefox starting up and its extension reconnecting
            running_set.add("firefox")
            extension_bridge._instances["br_live_ff"]["last_seen_at"] = time_mod.time()
            return object()

        monkeypatch.setattr(desktop_mod.subprocess, "Popen", _fake_popen)

        captured_calls: list[dict[str, Any]] = []

        async def _fake_orig_refresh(**kwargs: Any) -> dict[str, Any]:
            captured_calls.append(kwargs)
            return {"ok": True, "imported_count": 4, "updated_count": 0}

        monkeypatch.setattr(desktop_mod, "_ORIG_EXT_REQUEST_REFRESH", _fake_orig_refresh)
        desktop_mod._install_extension_and_keepalive_hooks()

        res = await extension_bridge.request_refresh(mode="import_all")
        assert res["ok"] is True
        assert res["imported_count"] == 4
        assert spawned_cmds == [
            [r"C:\Fake\firefox.exe", "-P", "default-esr", "about:blank"]
        ]
        assert desktop_mod._SW_SHOWNOACTIVATE == 4
        assert extension_bridge.is_connected() is True
        assert captured_calls and captured_calls[0]["timeout"] >= 35.0
    finally:
        extension_bridge._instances.clear()
        extension_bridge._instances.update(orig_instances)
        extension_bridge._state.clear()
        extension_bridge._state.update(orig_state)
        dependencies.evaluate_admin_access = orig_dep_eval
        admin_access.is_web_auth_enabled = orig_is_web_auth_enabled
        admin_access.get_web_auth_source = orig_get_web_auth_source
        admin_access.is_admin_config_locked = orig_is_admin_config_locked
        admin_access.ensure_initial_password = orig_ensure_initial_password
        extension_bridge.is_connected = orig_ext_is_connected
        extension_bridge.get_connected_instances = orig_ext_get_connected
        extension_bridge.get_status = orig_ext_get_status
        extension_bridge.discover_extension_profiles = orig_ext_discover
        extension_bridge.request_refresh = orig_ext_request_refresh
        cookie_keepalive.refresh_all = orig_ck_refresh_all
        cookie_keepalive.silent_browser_keepalive_loop = orig_ck_silent_loop
        app_module._is_auth_noise = orig_is_auth_noise
        app_module.app.router.routes[:] = orig_app_routes
        app_module.app.openapi_schema = None
        os.chdir(prev_cwd)
        model_defaults.invalidate_config_cache()


@pytest.mark.asyncio
async def test_edge_profile_discovery_and_strict_browser_wakeup_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify locked Edge profile discovery and that pulling/renewing Edge accounts never opens Firefox."""
    import time as time_mod

    config_file = tmp_path / "config.yaml"
    config_file.write_text("api_keys: []\n", encoding="utf-8")
    data_dir = tmp_path / "data"
    (data_dir / "accounts").mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(config_file))
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.delenv("AISTUDIO_WEB_PASSWORD", raising=False)

    from aistudio_api.api import app as app_module, dependencies
    from aistudio_api.application import admin_access, cookie_keepalive
    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.gateway import model_defaults
    from aistudio_api.infrastructure.utils import activity_log

    monkeypatch.setattr(activity_log, "_TEST_PEER_NAMES", frozenset())
    model_defaults.invalidate_config_cache()

    orig_dep_eval = dependencies.evaluate_admin_access
    orig_app_routes = list(app_module.app.router.routes)
    orig_is_auth_noise = app_module._is_auth_noise
    orig_is_web_auth_enabled = admin_access.is_web_auth_enabled
    orig_get_web_auth_source = admin_access.get_web_auth_source
    orig_is_admin_config_locked = admin_access.is_admin_config_locked
    orig_ensure_initial_password = admin_access.ensure_initial_password
    orig_ext_is_connected = extension_bridge.is_connected
    orig_ext_get_connected = extension_bridge.get_connected_instances
    orig_ext_get_status = extension_bridge.get_status
    orig_ext_discover = extension_bridge.discover_extension_profiles
    orig_ext_request_refresh = extension_bridge.request_refresh
    orig_ck_refresh_all = cookie_keepalive.refresh_all
    orig_ck_silent_loop = cookie_keepalive.silent_browser_keepalive_loop
    orig_instances = dict(extension_bridge._instances)
    orig_state = dict(extension_bridge._state)
    prev_cwd = Path.cwd()

    try:
        # Synthetic Edge User Data root where Preferences cannot be opened (locked/protected),
        # while Local Extension Settings/<EXTENSION_ID> exists on disk, alongside a Firefox profile.
        fake_edge_root = tmp_path / "EdgeUserData"
        edge_ext_storage = (
            fake_edge_root
            / "Default"
            / "Local Extension Settings"
            / extension_bridge.EXTENSION_ID
        )
        edge_ext_storage.mkdir(parents=True, exist_ok=True)
        (edge_ext_storage / "000003.log").write_bytes(b"instance=br_edge_acc1")

        monkeypatch.setattr(
            extension_bridge,
            "_browser_roots",
            lambda: [("edge", "Microsoft Edge", fake_edge_root)],
        )
        # Upstream discover only sees Firefox (simulating upstream failing to parse locked Edge Preferences)
        monkeypatch.setattr(
            extension_bridge,
            "discover_extension_profiles",
            lambda: [
                {
                    "profile_key": "firefox:default-esr",
                    "browser": "firefox",
                    "browser_name": "Mozilla Firefox",
                    "profile_dir": "default-esr",
                    "profile_name": "default-esr",
                    "display_name": "Firefox · default-esr",
                    "gaia_email": "",
                    "extension_installed": True,
                    "extension_enabled": True,
                    "auto_launch": True,
                    "instance_ids": [],
                }
            ],
        )

        desktop_mod = _load_module_from_path(
            "windows_desktop_main_edge_isolation_test",
            DESKTOP_DIR / "desktop_main.py",
        )

        extension_bridge._save_instance_records(
            {
                "br_edge_acc1": {
                    "instance_id": "br_edge_acc1",
                    "browser_hint": "edge",
                    "browser_label": "Microsoft Edge",
                    "cookie_ids": ["cookie_edge_1"],
                    "account_ids": ["acc_edge_1"],
                    "anchors": ["anchor_edge_1"],
                    "last_sync_at": time_mod.time() - 10,
                }
            }
        )
        extension_bridge._instances.clear()
        extension_bridge._instances["br_edge_acc1"] = {
            "instance_id": "br_edge_acc1",
            "browser_hint": "edge",
            "browser_label": "Microsoft Edge",
            "extension_version": "2.3.10",
            "last_seen_at": time_mod.time(),
        }

        running_set: set[str] = {"edge"}
        monkeypatch.setattr(
            desktop_mod, "_get_running_browser_families", lambda: set(running_set)
        )
        monkeypatch.setattr(
            extension_bridge,
            "find_real_browser_executable",
            lambda preferred, strict=True: (
                (r"C:\Fake\msedge.exe", "edge")
                if str(preferred or "").lower() == "edge"
                else (r"C:\Fake\firefox.exe", "firefox")
            ),
        )

        spawned_cmds: list[list[str]] = []

        def _fake_popen(args: list[str], **kwargs: Any) -> object:
            spawned_cmds.append(list(args))
            exe_lower = args[0].lower()
            if "msedge" in exe_lower:
                running_set.add("edge")
                extension_bridge._instances["br_edge_acc1"]["last_seen_at"] = (
                    time_mod.time()
                )
            elif "firefox" in exe_lower:
                running_set.add("firefox")
            return object()

        monkeypatch.setattr(desktop_mod.subprocess, "Popen", _fake_popen)

        captured_calls: list[dict[str, Any]] = []

        async def _fake_orig_refresh(**kwargs: Any) -> dict[str, Any]:
            captured_calls.append(kwargs)
            return {"ok": True, "imported_count": 1, "updated_count": 1}

        desktop_mod.install_desktop_hooks()
        monkeypatch.setattr(desktop_mod, "_ORIG_EXT_REQUEST_REFRESH", _fake_orig_refresh)
        desktop_mod._install_extension_and_keepalive_hooks()

        # 1) Edge profile MUST be discovered and visible in /pool/extension/browsers
        discovered = extension_bridge.discover_extension_profiles()
        discovered_keys = {p["profile_key"] for p in discovered}
        assert "edge:Default" in discovered_keys
        assert "firefox:default-esr" in discovered_keys

        overview = extension_bridge.get_browsers_overview()
        edge_card = next(
            p for p in overview["profiles"] if p["profile_key"] == "edge:Default"
        )
        assert edge_card["connected"] is True
        assert edge_card["instance_id"] == "br_edge_acc1"

        local_transport = httpx.ASGITransport(
            app=app_module.app, client=("127.0.0.1", 50000)
        )
        async with httpx.AsyncClient(
            transport=local_transport,
            base_url="http://127.0.0.1:8080",
        ) as local_client:
            # 2) Global import_all while Edge is ALREADY online & Firefox is closed -> MUST NOT launch Firefox!
            trig_online = await local_client.post(
                "/pool/extension/trigger",
                json={"mode": "import_all", "force_tab": False},
            )
            assert trig_online.status_code == 200
            assert trig_online.json()["ok"] is True
            assert spawned_cmds == []

            # 3) Both browsers closed -> clicking "导入账号" on Edge card (profile_key='edge:Default')
            # MUST launch ONLY Edge (minimized blank window) and NEVER launch Firefox!
            running_set.clear()
            captured_calls.clear()
            trig_edge_card = await local_client.post(
                "/pool/extension/trigger",
                json={
                    "mode": "import_all",
                    "profile_key": "edge:Default",
                    "force_tab": False,
                },
            )
            assert trig_edge_card.status_code == 200
            assert spawned_cmds == [
                [
                    r"C:\Fake\msedge.exe",
                    "--profile-directory=Default",
                    "--new-window",
                    "about:blank",
                ]
            ]
            assert captured_calls[-1]["instance_id"] == "br_edge_acc1"

        # 4) Both browsers closed -> renewing Edge-bound account acc_edge_1 MUST wake ONLY Edge, NEVER Firefox!
        running_set.clear()
        spawned_cmds.clear()
        renew_res = await extension_bridge.request_refresh(
            account_id="acc_edge_1",
            mode="update_only",
        )
        assert renew_res["ok"] is True
        assert spawned_cmds == [
            [
                r"C:\Fake\msedge.exe",
                "--profile-directory=Default",
                "--new-window",
                "about:blank",
            ]
        ]

        # 5) Browser ALREADY has an open top-level window (even if extension temporarily offline) ->
        # MUST NOT spawn a duplicate about:blank window!
        extension_bridge._instances["br_edge_acc1"]["last_seen_at"] = 0.0
        spawned_cmds.clear()
        monkeypatch.setattr(
            desktop_mod,
            "_get_open_browser_window_families",
            lambda _pids: {"edge"},
        )
        already_open_res = desktop_mod.launch_extension_browsers_silently(
            profile_key="edge:Default"
        )
        assert already_open_res["ok"] is True
        assert already_open_res["launched"] == []
        assert len(already_open_res["already_open"]) == 1
        assert already_open_res["already_open"][0]["browser_family"] == "edge"
        assert spawned_cmds == []
    finally:
        extension_bridge._instances.clear()
        extension_bridge._instances.update(orig_instances)
        extension_bridge._state.clear()
        extension_bridge._state.update(orig_state)
        dependencies.evaluate_admin_access = orig_dep_eval
        admin_access.is_web_auth_enabled = orig_is_web_auth_enabled
        admin_access.get_web_auth_source = orig_get_web_auth_source
        admin_access.is_admin_config_locked = orig_is_admin_config_locked
        admin_access.ensure_initial_password = orig_ensure_initial_password
        extension_bridge.is_connected = orig_ext_is_connected
        extension_bridge.get_connected_instances = orig_ext_get_connected
        extension_bridge.get_status = orig_ext_get_status
        extension_bridge.discover_extension_profiles = orig_ext_discover
        extension_bridge.request_refresh = orig_ext_request_refresh
        cookie_keepalive.refresh_all = orig_ck_refresh_all
        cookie_keepalive.silent_browser_keepalive_loop = orig_ck_silent_loop
        app_module._is_auth_noise = orig_is_auth_noise
        app_module.app.router.routes[:] = orig_app_routes
        app_module.app.openapi_schema = None
        os.chdir(prev_cwd)
        model_defaults.invalidate_config_cache()


# ---------------------------------------------------------------------------
# 4. 1-Minute Rate Limit for '/api/accounts/active' 404 Error Logging
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_active_account_404_error_throttled_to_once_per_minute(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify '/api/accounts/active' 404 logs into error_log at most once every 60 seconds."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text("api_keys: []\n", encoding="utf-8")
    data_dir = tmp_path / "data"
    (data_dir / "accounts").mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(config_file))
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.delenv("AISTUDIO_WEB_PASSWORD", raising=False)

    from aistudio_api.api import app as app_module, dependencies
    from aistudio_api.api.state import runtime_state
    from aistudio_api.application import account_service as acc_svc_mod
    from aistudio_api.application import admin_access, cookie_keepalive
    from aistudio_api.infrastructure.account.account_store import AccountStore
    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.gateway import model_defaults
    from aistudio_api.infrastructure.utils import activity_log, error_log

    monkeypatch.setattr(activity_log, "_TEST_PEER_NAMES", frozenset())
    model_defaults.invalidate_config_cache()

    orig_dep_eval = dependencies.evaluate_admin_access
    orig_app_routes = list(app_module.app.router.routes)
    orig_is_auth_noise = app_module._is_auth_noise
    orig_is_web_auth_enabled = admin_access.is_web_auth_enabled
    orig_get_web_auth_source = admin_access.get_web_auth_source
    orig_is_admin_config_locked = admin_access.is_admin_config_locked
    orig_ensure_initial_password = admin_access.ensure_initial_password
    orig_ext_is_connected = extension_bridge.is_connected
    orig_ext_get_connected = extension_bridge.get_connected_instances
    orig_ext_get_status = extension_bridge.get_status
    orig_ext_discover = extension_bridge.discover_extension_profiles
    orig_ext_request_refresh = extension_bridge.request_refresh
    orig_ck_refresh_all = cookie_keepalive.refresh_all
    orig_ck_silent_loop = cookie_keepalive.silent_browser_keepalive_loop
    orig_account_service = runtime_state.account_service
    prev_cwd = Path.cwd()

    try:
        store = AccountStore(data_dir / "accounts")
        runtime_state.account_service = acc_svc_mod.AccountService(store)
        error_log.clear_errors()

        desktop_mod = _load_module_from_path(
            "windows_desktop_main_throttle_test",
            DESKTOP_DIR / "desktop_main.py",
        )
        desktop_mod.install_desktop_hooks()
        desktop_mod.reset_no_active_account_error_throttle()

        fake_clock = [1000.0]
        monkeypatch.setattr(desktop_mod.time, "monotonic", lambda: fake_clock[0])

        local_transport = httpx.ASGITransport(
            app=app_module.app, client=("127.0.0.1", 50000)
        )
        async with httpx.AsyncClient(
            transport=local_transport,
            base_url="http://127.0.0.1:8080",
            headers={"accept": "application/json"},
        ) as local_client:
            # 6 rapid polls within the first 60s -> all return HTTP 404, but ONLY 1 error is persisted!
            for offset in (0.0, 0.0, 8.0, 15.0, 30.0, 59.0):
                fake_clock[0] = 1000.0 + offset
                resp = await local_client.get("/api/accounts/active")
                assert resp.status_code == 404

            errs_first_min = [
                e
                for e in error_log.list_errors(limit=50)
                if e.get("path") == "/api/accounts/active"
            ]
            assert len(errs_first_min) == 1

            # Advance past 60 seconds -> exactly 1 new reminder error is recorded for the next minute
            fake_clock[0] = 1000.0 + 61.0
            resp_next_min = await local_client.get("/api/accounts/active")
            assert resp_next_min.status_code == 404

            fake_clock[0] = 1000.0 + 75.0
            resp_next_min_dup = await local_client.get("/api/accounts/active")
            assert resp_next_min_dup.status_code == 404

            errs_second_min = [
                e
                for e in error_log.list_errors(limit=50)
                if e.get("path") == "/api/accounts/active"
            ]
            assert len(errs_second_min) == 2
    finally:
        error_log.clear_errors()
        runtime_state.account_service = orig_account_service
        dependencies.evaluate_admin_access = orig_dep_eval
        admin_access.is_web_auth_enabled = orig_is_web_auth_enabled
        admin_access.get_web_auth_source = orig_get_web_auth_source
        admin_access.is_admin_config_locked = orig_is_admin_config_locked
        admin_access.ensure_initial_password = orig_ensure_initial_password
        extension_bridge.is_connected = orig_ext_is_connected
        extension_bridge.get_connected_instances = orig_ext_get_connected
        extension_bridge.get_status = orig_ext_get_status
        extension_bridge.discover_extension_profiles = orig_ext_discover
        extension_bridge.request_refresh = orig_ext_request_refresh
        cookie_keepalive.refresh_all = orig_ck_refresh_all
        cookie_keepalive.silent_browser_keepalive_loop = orig_ck_silent_loop
        app_module._is_auth_noise = orig_is_auth_noise
        app_module.app.router.routes[:] = orig_app_routes
        app_module.app.openapi_schema = None
        os.chdir(prev_cwd)
        model_defaults.invalidate_config_cache()


# ---------------------------------------------------------------------------
# 5. Bundler (package_windows_desktop.py) Synthetic Archive Test
# ---------------------------------------------------------------------------


def _build_synthetic_workspace(base: Path) -> tuple[Path, Path, Path, Path]:
    """Create a minimal hermetic repo_root, exe, portable_python, and desktop_static in tmp_path."""
    bundler = _load_module_from_path(
        "package_windows_desktop_under_test",
        DESKTOP_DIR / "scripts" / "package_windows_desktop.py",
    )

    fake_repo = base / "repo"
    (fake_repo / "src" / "aistudio_api" / "static" / "assets").mkdir(parents=True)
    (fake_repo / "defaults").mkdir(parents=True)
    (fake_repo / "waa-signer" / "bin").mkdir(parents=True)
    (fake_repo / "extension").mkdir(parents=True)
    (fake_repo / "extension-firefox").mkdir(parents=True)
    (fake_repo / "scripts").mkdir(parents=True)
    (fake_repo / "windows-desktop" / "ui" / "src").mkdir(parents=True)
    (fake_repo / "windows-desktop" / "scripts").mkdir(parents=True)
    (fake_repo / "windows-desktop" / "tests").mkdir(parents=True)

    (fake_repo / "main.py").write_text("print('entry')\n", encoding="utf-8")
    (fake_repo / "requirements.txt").write_text("fastapi>=0.115.0\n", encoding="utf-8")
    (fake_repo / "defaults" / "config.yaml").write_text(
        "api_keys: []\n", encoding="utf-8"
    )
    (fake_repo / "src" / "aistudio_api" / "__init__.py").write_text(
        "", encoding="utf-8"
    )
    (fake_repo / "src" / "aistudio_api" / "main.py").write_text(
        "def main():\n    pass\n", encoding="utf-8"
    )

    # Plant server-bloat static assets inside repo_root/src/aistudio_api/static to prove they get skipped
    (fake_repo / "src" / "aistudio_api" / "static" / "index.html").write_text(
        "<!doctype html><title>UPSTREAM SERVER STATIC - MUST BE SKIPPED</title>",
        encoding="utf-8",
    )
    (
        fake_repo / "src" / "aistudio_api" / "static" / "assets" / "server-bloat.js"
    ).write_text(
        "console.log('纯 VPS 无人值守直连续期 后台登录与密钥管理黑白名单');",
        encoding="utf-8",
    )

    # Isolated windows-desktop files (only desktop_main.py may be archived; UI and C# must be excluded)
    (fake_repo / "windows-desktop" / "desktop_main.py").write_text(
        "DESKTOP_MARKER = 'Desktop v1.0.0'\n", encoding="utf-8"
    )
    (fake_repo / "windows-desktop" / "Program.cs").write_text(
        "class Program {}", encoding="utf-8"
    )
    (fake_repo / "windows-desktop" / "AiStudioPgProxy.csproj").write_text(
        "<Project />", encoding="utf-8"
    )
    (fake_repo / "windows-desktop" / "ui" / "package.json").write_text(
        '{"name": "desktop-ui"}', encoding="utf-8"
    )
    (fake_repo / "windows-desktop" / "ui" / "src" / "App.vue").write_text(
        "<template><div/></template>", encoding="utf-8"
    )
    (
        fake_repo / "windows-desktop" / "scripts" / "package_windows_desktop.py"
    ).write_text("# bundler\n", encoding="utf-8")
    (fake_repo / "windows-desktop" / "tests" / "test_dummy.py").write_text(
        "# test\n", encoding="utf-8"
    )

    # Extensions & scripts
    (fake_repo / "extension" / "manifest.json").write_text(
        json.dumps({"manifest_version": 3, "name": "sync", "version": "1.0.0"}),
        encoding="utf-8",
    )
    (fake_repo / "extension-firefox" / "manifest.json").write_text(
        json.dumps({"manifest_version": 2, "name": "sync-ff", "version": "1.0.0"}),
        encoding="utf-8",
    )
    xpi_path = fake_repo / "extension-firefox" / "aistudio-pg-cookie-sync.xpi"
    with zipfile.ZipFile(xpi_path, "w", compression=zipfile.ZIP_DEFLATED) as xpi_zf:
        xpi_zf.writestr("manifest.json", '{"manifest_version": 2}')
        xpi_zf.writestr("background.js", "console.log('bg');")

    (fake_repo / "scripts" / "setup-portable.ps1").write_text(
        "Write-Host 'setup'\n", encoding="utf-8"
    )
    (fake_repo / "scripts" / "pack_extensions.py").write_text(
        "print('pack')\n", encoding="utf-8"
    )

    # Incompressible PE binaries satisfying minimum size & MZ magic checks
    (fake_repo / "waa-signer" / "bin" / "waa-signer.exe").write_bytes(
        b"MZ" + os.urandom(bundler.MIN_WAA_SIGNER_EXE_BYTES + 256 * 1024)
    )
    fake_exe = base / bundler.DESKTOP_EXE_NAME
    fake_exe.write_bytes(b"MZ" + os.urandom(bundler.MIN_DESKTOP_EXE_BYTES + 16 * 1024))

    # Relocatable portable Python tree
    portable_py = base / "portable-python"
    site_pkg = portable_py / "Lib" / "site-packages"
    site_pkg.mkdir(parents=True)
    (portable_py / "python.exe").write_bytes(
        b"MZ" + os.urandom(bundler.MIN_PYTHON_EXE_BYTES + 4096)
    )
    for std_mod in bundler.REQUIRED_STDLIB_MODULES:
        (portable_py / "Lib" / f"{std_mod}.py").write_text(
            "# stdlib\n", encoding="utf-8"
        )
    for pkg_alts in bundler.REQUIRED_SITE_PACKAGES:
        pkg_dir = site_pkg / pkg_alts[0]
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")

    # Clean --desktop-static frontend build output
    desktop_static = base / "dist-static"
    (desktop_static / "assets").mkdir(parents=True)
    (desktop_static / "index.html").write_text(
        "<!doctype html><html><head><title>Desktop Clean UI v1.0.0</title></head><body><div id='app'></div></body></html>",
        encoding="utf-8",
    )
    (desktop_static / "assets" / "index-desktop.js").write_text(
        "console.log('AI Studio PG Desktop Clean UI');",
        encoding="utf-8",
    )
    (desktop_static / "assets" / "index-desktop.css").write_text(
        "body { margin: 0; font-family: sans-serif; }",
        encoding="utf-8",
    )

    return fake_repo, fake_exe, portable_py, desktop_static


def test_package_windows_desktop_synthetic_archives(tmp_path: Path) -> None:
    """Verify Full.zip and Lite.zip stage desktop_main.py & --desktop-static while excluding UI and C# sources."""
    bundler = _load_module_from_path(
        "package_windows_desktop_synth",
        DESKTOP_DIR / "scripts" / "package_windows_desktop.py",
    )
    assert bundler._default_repo_root() == REPO_ROOT

    fake_repo, fake_exe, portable_py, desktop_static = _build_synthetic_workspace(
        tmp_path
    )
    out_dir = tmp_path / "dist-release"

    result = bundler.package_windows_desktop(
        exe_path=fake_exe,
        portable_python=portable_py,
        desktop_static=desktop_static,
        out_dir=out_dir,
        repo_root=fake_repo,
    )
    assert result["ok"] is True
    assert (out_dir / "SHA256SUMS.txt").is_file()

    full_zip = out_dir / bundler.FULL_ZIP_NAME
    lite_zip = out_dir / bundler.LITE_ZIP_NAME
    assert full_zip.is_file()
    assert lite_zip.is_file()

    expected_html = (desktop_static / "index.html").read_text(encoding="utf-8")

    for edition, zpath in (("full", full_zip), ("lite", lite_zip)):
        with zipfile.ZipFile(zpath, "r") as zf:
            names = set(zf.namelist())

            assert "windows-desktop/desktop_main.py" in names
            assert "src/aistudio_api/static/index.html" in names
            assert "src/aistudio_api/static/assets/index-desktop.js" in names
            assert "src/aistudio_api/static/assets/index-desktop.css" in names
            assert "src/aistudio_api/static/assets/server-bloat.js" not in names

            staged_html = zf.read("src/aistudio_api/static/index.html").decode("utf-8")
            assert staged_html == expected_html
            assert "UPSTREAM SERVER STATIC" not in staged_html

            ver_txt = zf.read("VERSION.txt").decode("utf-8")
            assert "Desktop v1.0.0" in ver_txt
            assert "纯本地端" in ver_txt
            assert "第四部署形态" not in ver_txt

            guide_txt = zf.read("使用说明.txt").decode("utf-8")
            assert "纯本地端" in guide_txt
            assert "第四部署形态" not in guide_txt
            assert "本机与局域网接入" in guide_txt
            assert "一键安全瘦身" in guide_txt

            # Excluded source/build trees
            assert not any(n.startswith("windows-desktop/ui/") for n in names)
            assert not any(n.startswith("windows-desktop/scripts/") for n in names)
            assert not any(n.startswith("windows-desktop/tests/") for n in names)
            assert not any(n.lower().endswith((".cs", ".csproj")) for n in names)

            if edition == "full":
                assert "runtime/python/python.exe" in names
            else:
                assert not any(n.startswith("runtime/") for n in names)

    # Negative audit check: injecting removed server bloat string into desktop_static JS must fail audit
    (desktop_static / "assets" / "index-desktop.js").write_text(
        "console.log('纯 VPS 无人值守直连续期');",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="纯 VPS 无人值守直连续期"):
        bundler.package_windows_desktop(
            exe_path=fake_exe,
            portable_python=portable_py,
            desktop_static=desktop_static,
            out_dir=tmp_path / "dist-bloated",
            repo_root=fake_repo,
        )
