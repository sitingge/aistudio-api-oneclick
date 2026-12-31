#!/usr/bin/env python3
"""Zero-intrusion Windows Desktop gateway bootstrapper.

Wraps the upstream FastAPI application in-memory without modifying any file
under ``src/`` or root ``main.py``:
1. Mounts ``windows-desktop/dist-static`` when present in dev/staging builds
   (falling back to ``src/aistudio_api/static`` in packaged ZIPs).
2. Enforces a pure-local passwordless admin console guard while keeping
   ``/v1/*`` and ``/v1beta/*`` API endpoints accessible to LAN clients via API Key.
3. Overrides ``/system/update/check`` and exposes ``/api/desktop/version`` with
   independent desktop version metadata (no upstream GitHub update polling).
4. Provides ``POST /api/desktop/browsers/launch-silent`` for windowless
   (Chrome/Edge ``--no-startup-window``) or minimized non-focus (Firefox
   ``SW_SHOWMINNOACTIVE``) browser extension keepalive startup on localhost.
5. Detects closed Windows browser processes in real time (eliminating the 90s
   fake-online lag), auto-relaunches closed keepalive browsers during both
   one-click Cookie import and scheduled Cookie renewal, and exposes
   ``DELETE /api/desktop/extension/instances/{instance_id}`` for manual ``×``
   deletion of offline 0-account extension records (no automatic deletion).
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import ctypes
import json
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if (_SCRIPT_DIR / "src" / "aistudio_api").is_dir():
    PROJECT_ROOT = _SCRIPT_DIR
    DESKTOP_DIR = (
        _SCRIPT_DIR / "windows-desktop"
        if (_SCRIPT_DIR / "windows-desktop").is_dir()
        else _SCRIPT_DIR
    )
else:
    DESKTOP_DIR = _SCRIPT_DIR
    PROJECT_ROOT = DESKTOP_DIR.parent

for _path_entry in (str(PROJECT_ROOT), str(PROJECT_ROOT / "src")):
    if _path_entry in sys.path:
        sys.path.remove(_path_entry)
    sys.path.insert(0, _path_entry)

if PROJECT_ROOT.is_dir():
    os.chdir(PROJECT_ROOT)

os.environ["AISTUDIO_DESKTOP_SHELL"] = "1"
os.environ.pop("AISTUDIO_WEB_PASSWORD", None)

from fastapi import APIRouter, Depends, HTTPException, Request  # noqa: E402

DESKTOP_APP_VERSION = "Desktop 1.0.0"

DESKTOP_VERSION_PAYLOAD: dict[str, Any] = {
    "ok": True,
    "has_update": False,
    "app_version": "Desktop 1.0.0",
    "version_summary": "Windows 桌面版 v1.0.0（本地与局域网专享）",
    "repo": "windows-desktop",
    "branch": "desktop",
    "local": {
        "app_version": "Desktop 1.0.0",
        "commit_sha": "desktop-v1.0.0",
        "short_sha": "v1.0.0",
        "updated_at": "2026-12-31",
        "source": "windows-desktop",
    },
}

_DESKTOP_ROUTE_ATTR = "_aistudio_desktop_route"
_KNOWN_BROWSER_FAMILIES: frozenset[str] = frozenset(
    {"firefox", "edge", "chrome", "chromium"}
)
_EXE_TO_BROWSER_FAMILY: dict[str, str] = {
    "firefox.exe": "firefox",
    "msedge.exe": "edge",
    "chrome.exe": "chrome",
    "chromium.exe": "chromium",
}
_SW_SHOWMINNOACTIVE = 7

# Saved original upstream callables so install_desktop_hooks() is 100% idempotent
_ORIG_EXT_IS_CONNECTED: Any = None
_ORIG_EXT_GET_CONNECTED_INSTANCES: Any = None
_ORIG_EXT_GET_STATUS: Any = None
_ORIG_EXT_REQUEST_REFRESH: Any = None
_ORIG_CK_REFRESH_ALL: Any = None
_ORIG_CK_SILENT_LOOP: Any = None


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _get_running_browser_families() -> set[str] | None:
    """Return active browser families on Windows via Toolhelp32 (<0.5ms, zero subprocess).

    Returns ``None`` on non-Windows platforms, when under pytest (unless explicitly
    monkeypatched by tests), or if snapshot enumeration is unavailable.
    """
    if sys.platform != "win32" or os.getenv("PYTEST_CURRENT_TEST"):
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        TH32CS_SNAPPROCESS = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_PROCESSENTRY32W),
        ]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_PROCESSENTRY32W),
        ]
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return None
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            families: set[str] = set()
            if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                while True:
                    exe_name = str(entry.szExeFile or "").strip().lower()
                    fam = _EXE_TO_BROWSER_FAMILY.get(exe_name)
                    if fam:
                        families.add(fam)
                    if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                        break
            return families
        finally:
            kernel32.CloseHandle(snap)
    except Exception:
        return None


def sync_live_extension_process_state() -> set[str] | None:
    """Clear stale in-memory 90s online timestamps if the browser process exited.

    Does NOT delete any records from ``data/browser_instances.json`` on disk.
    """
    from aistudio_api.infrastructure.browser import extension_bridge

    running = _get_running_browser_families()
    if running is None:
        return None

    now = time.time()
    any_still_online = False
    for inst in list(extension_bridge._instances.values()):
        if not isinstance(inst, dict):
            continue
        hint = str(inst.get("browser_hint") or "").strip().lower()
        if hint in _KNOWN_BROWSER_FAMILIES and hint not in running:
            inst["last_seen_at"] = 0.0
        else:
            ts = inst.get("last_seen_at")
            if isinstance(ts, (int, float)) and (now - float(ts)) <= 90.0:
                any_still_online = True

    state_hint = str(extension_bridge._state.get("browser_hint") or "").strip().lower()
    if not any_still_online and (
        not state_hint
        or (state_hint in _KNOWN_BROWSER_FAMILIES and state_hint not in running)
    ):
        extension_bridge._state["last_seen_at"] = 0.0

    return running


def _expire_superseded_in_memory_instances() -> None:
    """Prevent 25s broadcast timeouts when an extension reload created a newer instance_id.

    If multiple in-memory instances share the same browser_hint within 90s, and a newer
    instance is actively waiting on ``wait_event`` (or synced more recently) while an
    older instance has zero active ``wait_event`` waiters, mark the dead older one
    offline in-memory only (leaving ``browser_instances.json`` untouched on disk).
    """
    from aistudio_api.infrastructure.browser import extension_bridge

    now = time.time()
    by_hint: dict[str, list[dict[str, Any]]] = {}
    for inst in list(extension_bridge._instances.values()):
        if not isinstance(inst, dict):
            continue
        ts = inst.get("last_seen_at")
        if not isinstance(ts, (int, float)) or (now - float(ts)) > 90.0:
            continue
        hint = str(inst.get("browser_hint") or "").strip().lower()
        if hint:
            by_hint.setdefault(hint, []).append(inst)

    profiles = extension_bridge.discover_extension_profiles()
    profile_counts: dict[str, int] = {}
    for p in profiles:
        if isinstance(p, dict):
            b = str(p.get("browser") or "").strip().lower()
            if b:
                profile_counts[b] = profile_counts.get(b, 0) + 1

    for hint, group in by_hint.items():
        if len(group) <= 1 or profile_counts.get(hint, 1) > 1:
            continue
        group.sort(key=lambda item: float(item.get("last_seen_at") or 0.0), reverse=True)
        newest = group[0]
        for older in group[1:]:
            ev = older.get("wait_event")
            waiters = getattr(ev, "_waiters", None)
            has_active_poll = bool(waiters and any(not w.done() for w in waiters))
            if not has_active_poll and older is not newest:
                older["last_seen_at"] = 0.0


def _desktop_AuthDisabledSource() -> str:
    return "none"


def _desktop_AuthDisabledFlag() -> bool:
    return False


def _desktop_NoInitialPassword() -> None:
    return None


def _desktop_PasswordStatus() -> dict[str, Any]:
    return {
        "auth_enabled": False,
        "source": "none",
        "can_edit_in_ui": False,
        "updated_at": "",
        "updated_by_ip": "",
    }


def _desktop_evaluate_admin_access(request: Any) -> dict[str, object]:
    """Pure-local admin console guard for Windows Desktop Edition."""
    from aistudio_api.infrastructure.utils.activity_log import (
        is_direct_local_request,
        resolve_access_ip,
    )

    client_ip = resolve_access_ip(request)
    if is_direct_local_request(request):
        return {
            "allowed": True,
            "auth_enabled": False,
            "code": "",
            "message": "",
            "client_ip": client_ip or "127.0.0.1",
            "mode": "off",
            "reason": "local_desktop",
            "can_request_approval": False,
            "is_pending": False,
        }
    return {
        "allowed": False,
        "auth_enabled": False,
        "code": "desktop_admin_local_only",
        "message": "Windows 桌面版管理控制台仅允许在本机访问",
        "client_ip": client_ip,
        "mode": "off",
        "reason": "desktop_local_only",
        "can_request_approval": False,
        "is_pending": False,
    }


def _mount_desktop_static(app_mod: Any, static_dir_override: Path | None = None) -> bool:
    """Mount windows-desktop/dist-static over /static and /assets if present."""
    from starlette.routing import Mount

    candidate_dir = (
        Path(static_dir_override).resolve()
        if static_dir_override is not None
        else (DESKTOP_DIR / "dist-static")
    )
    candidate_index = candidate_dir / "index.html"
    if not candidate_index.is_file():
        return False

    app_mod.static_dir = candidate_dir
    app_mod.index_html_path = candidate_index

    routes = app_mod.app.router.routes
    insert_idx: int | None = None
    kept_routes: list[Any] = []
    for route in routes:
        if isinstance(route, Mount) and getattr(route, "path", None) in (
            "/static",
            "/assets",
        ):
            if insert_idx is None:
                insert_idx = len(kept_routes)
            continue
        kept_routes.append(route)

    new_mounts: list[Any] = [
        Mount(
            "/static",
            app=app_mod._RevalidatingStaticFiles(directory=str(app_mod.static_dir)),
            name="static",
        )
    ]
    assets_dir = app_mod.static_dir / "assets"
    if assets_dir.is_dir():
        new_mounts.append(
            Mount(
                "/assets",
                app=app_mod._RevalidatingStaticFiles(directory=str(assets_dir)),
                name="assets",
            )
        )

    if insert_idx is None:
        kept_routes.extend(new_mounts)
    else:
        kept_routes[insert_idx:insert_idx] = new_mounts
    routes[:] = kept_routes
    return True


def _install_local_admin_guard(app_mod: Any) -> None:
    """Disable password auth and enforce localhost-only console access in-memory."""
    from aistudio_api.api import dependencies as deps_mod
    from aistudio_api.application import admin_access as admin_mod
    from aistudio_api.config import settings

    os.environ["AISTUDIO_DESKTOP_SHELL"] = "1"
    os.environ.pop("AISTUDIO_WEB_PASSWORD", None)
    settings.web_password = None

    admin_mod.is_web_auth_enabled = _desktop_AuthDisabledFlag  # type: ignore[assignment]
    admin_mod.get_web_auth_source = _desktop_AuthDisabledSource  # type: ignore[assignment]
    admin_mod.is_admin_config_locked = _desktop_AuthDisabledFlag  # type: ignore[assignment]
    admin_mod.ensure_initial_password = _desktop_NoInitialPassword  # type: ignore[assignment]

    admin_mod.admin_access_store.has_ui_password = _desktop_AuthDisabledFlag  # type: ignore[method-assign]
    admin_mod.admin_access_store.get_password_status = _desktop_PasswordStatus  # type: ignore[method-assign]

    deps_mod.evaluate_admin_access = _desktop_evaluate_admin_access  # type: ignore[assignment]

    def _desktop_announce_admin_password(port: int) -> None:
        app_mod.logger.info(
            "Windows 桌面版安全策略已启用：管理控制台仅限本机免密访问 (http://127.0.0.1:%d)，对外 API 接口按 API Key 鉴权",
            port,
        )

    app_mod._announce_admin_password = _desktop_announce_admin_password


def launch_extension_browsers_silently(
    *,
    profile_key: str | None = None,
    only_families: set[str] | None = None,
) -> dict[str, Any]:
    """Launch enabled browser extension profiles in the background with NO URL tab.

    - Chromium / Edge / Chrome: ``--no-startup-window`` (100% windowless background).
    - Firefox: ``-P <profile>`` with Win32 ``SW_SHOWMINNOACTIVE`` (minimized, no focus steal).
    """
    from aistudio_api.infrastructure.browser import extension_bridge

    profiles = extension_bridge.discover_extension_profiles()
    target_profiles: list[dict[str, Any]]
    skipped: list[str] = []

    if profile_key:
        matched = [
            p
            for p in profiles
            if isinstance(p, dict) and str(p.get("profile_key") or "") == profile_key
        ]
        if not matched:
            raise HTTPException(
                status_code=400,
                detail="未知或未授权的浏览器配置 profile_key，请先刷新已安装扩展浏览器列表",
            )
        target_profiles = matched
    else:
        target_profiles = []
        for prof in profiles:
            if not isinstance(prof, dict):
                continue
            pkey = str(prof.get("profile_key") or "")
            b_fam = str(prof.get("browser") or "").strip().lower()
            if (
                not prof.get("auto_launch", True)
                or prof.get("extension_enabled") is False
            ):
                skipped.append(pkey)
                continue
            if only_families is not None and b_fam not in only_families:
                continue
            target_profiles.append(prof)

    launched: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    no_window_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    for prof in target_profiles:
        pkey = str(prof.get("profile_key") or "")
        preferred_browser = str(prof.get("browser") or "").strip() or None
        raw_profile_dir = str(prof.get("profile_dir") or "").strip() or None

        try:
            safe_profile = extension_bridge._validate_safe_profile_dir(raw_profile_dir)
        except ValueError as exc:
            if profile_key:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            failed.append({"profile_key": pkey, "ok": False, "error": str(exc)})
            continue

        if not safe_profile:
            failed.append(
                {"profile_key": pkey, "ok": False, "error": "缺少浏览器配置目录名"}
            )
            continue

        exe, actual_family = extension_bridge.find_real_browser_executable(
            preferred_browser,
            strict=True,
        )
        if not exe or not actual_family:
            failed.append(
                {
                    "profile_key": pkey,
                    "ok": False,
                    "error": f"未找到指定浏览器（{preferred_browser or '未知'}）可执行文件",
                }
            )
            continue

        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if actual_family == "firefox":
            args = [exe, "-P", safe_profile]
            if os.name == "nt" and hasattr(subprocess, "STARTUPINFO"):
                si = subprocess.STARTUPINFO()
                si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
                si.wShowWindow = _SW_SHOWMINNOACTIVE
                popen_kwargs["startupinfo"] = si
        else:
            args = [exe, f"--profile-directory={safe_profile}", "--no-startup-window"]
            popen_kwargs["creationflags"] = no_window_flag

        try:
            subprocess.Popen(args, **popen_kwargs)
            launched.append(
                {
                    "profile_key": pkey,
                    "ok": True,
                    "silent": True,
                    "minimized": actual_family == "firefox",
                    "browser_exe": exe,
                    "browser_family": actual_family,
                    "profile_dir": safe_profile,
                }
            )
        except Exception as exc:
            failed.append(
                {
                    "profile_key": pkey,
                    "ok": False,
                    "error": f"静默启动浏览器失败: {exc}",
                }
            )

    result: dict[str, Any] = {
        "ok": True,
        "silent": True,
        "launched": launched,
        "skipped": skipped,
        "total_profiles": len(profiles),
    }
    if failed:
        result["failed"] = failed
    return result


async def ensure_browsers_awake_for_extension(
    *,
    instance_id: str | None = None,
    account_id: str | None = None,
    wait_seconds: float = 15.0,
) -> str | None:
    """Auto-relaunch closed keepalive browsers before import or scheduled Cookie renewal.

    Returns the effective ``instance_id`` to target (remapping to a newly connected
    same-family instance if the user reinstalled the extension while the browser was closed).
    """
    from aistudio_api.api.state import runtime_state
    from aistudio_api.infrastructure.browser import extension_bridge

    sync_live_extension_process_state()
    _expire_superseded_in_memory_instances()

    prefs = extension_bridge.load_launcher_prefs()
    if str(prefs.get("consent") or "").strip().lower() == "declined":
        return instance_id

    get_conn = _ORIG_EXT_GET_CONNECTED_INSTANCES or extension_bridge.get_connected_instances
    connected_list = get_conn()
    connected_by_id = {str(c.get("instance_id") or ""): c for c in connected_list}
    connected_families = {
        str(c.get("browser_hint") or "").strip().lower()
        for c in connected_list
        if c.get("browser_hint")
    }

    if instance_id and instance_id in connected_by_id:
        return instance_id

    target_family: str | None = None
    target_profile_key: str | None = None

    if instance_id:
        mem_inst = extension_bridge._instances.get(instance_id)
        if isinstance(mem_inst, dict) and mem_inst.get("browser_hint"):
            target_family = str(mem_inst["browser_hint"]).strip().lower()
        if not target_family:
            rec = extension_bridge._load_instance_records().get(instance_id)
            if isinstance(rec, dict) and rec.get("browser_hint"):
                target_family = str(rec["browser_hint"]).strip().lower()
    elif account_id:
        with contextlib.suppress(Exception):
            prof = extension_bridge.find_account_browser_profile(
                account_id, runtime_state
            )
            if isinstance(prof, dict):
                if prof.get("connected"):
                    return instance_id
                target_profile_key = str(prof.get("profile_key") or "").strip() or None
                target_family = str(prof.get("browser") or "").strip().lower() or None

    enabled_profiles = [
        p
        for p in extension_bridge.discover_extension_profiles()
        if isinstance(p, dict)
        and p.get("auto_launch", True)
        and p.get("extension_enabled") is not False
    ]
    if not enabled_profiles:
        return instance_id

    families_to_launch: set[str] = set()
    if target_profile_key:
        launch_res = launch_extension_browsers_silently(profile_key=target_profile_key)
    else:
        if target_family:
            if target_family not in connected_families:
                families_to_launch.add(target_family)
        else:
            for p in enabled_profiles:
                fam = str(p.get("browser") or "").strip().lower()
                if fam and fam not in connected_families:
                    families_to_launch.add(fam)

        if not families_to_launch:
            return instance_id

        launch_res = launch_extension_browsers_silently(
            only_families=families_to_launch
        )

    launched_items = [
        item
        for item in (launch_res.get("launched") or [])
        if isinstance(item, dict) and item.get("ok")
    ]
    if not launched_items:
        return instance_id

    expected_families = {
        str(item.get("browser_family") or "").strip().lower()
        for item in launched_items
        if item.get("browser_family")
    }

    deadline = time.monotonic() + max(1.0, float(wait_seconds))
    while time.monotonic() < deadline:
        await asyncio.sleep(0.25)
        sync_live_extension_process_state()
        now_conn = get_conn()
        now_by_id = {str(c.get("instance_id") or ""): c for c in now_conn}
        now_fams = {
            str(c.get("browser_hint") or "").strip().lower()
            for c in now_conn
            if c.get("browser_hint")
        }
        if instance_id and instance_id in now_by_id:
            await asyncio.sleep(0.2)
            return instance_id
        if expected_families and expected_families.issubset(now_fams):
            await asyncio.sleep(0.2)
            break

    _expire_superseded_in_memory_instances()
    if instance_id:
        final_conn = get_conn()
        if any(str(c.get("instance_id") or "") == instance_id for c in final_conn):
            return instance_id
        if target_family:
            same_fam = [
                str(c.get("instance_id") or "")
                for c in final_conn
                if str(c.get("browser_hint") or "").strip().lower() == target_family
                and c.get("instance_id")
            ]
            if len(same_fam) == 1:
                return same_fam[0]
    return instance_id


def delete_offline_empty_extension_instance(instance_id: str) -> dict[str, Any]:
    """Manually delete an offline 0-account extension instance record (clicked via UI ×)."""
    from aistudio_api.api.state import runtime_state
    from aistudio_api.infrastructure.browser import extension_bridge

    cleaned_id = str(instance_id or "").strip()
    if not cleaned_id:
        raise HTTPException(status_code=400, detail="缺少扩展实例 ID")

    sync_live_extension_process_state()
    overview = extension_bridge.get_browsers_overview(runtime_state)
    instances_view = [
        item
        for item in (overview.get("instances") or [])
        if isinstance(item, dict)
    ]
    matched_view = next(
        (
            item
            for item in instances_view
            if str(item.get("instance_id") or "") == cleaned_id
        ),
        None,
    )

    records = extension_bridge._load_instance_records()
    in_memory = cleaned_id in extension_bridge._instances
    if matched_view is None and cleaned_id not in records and not in_memory:
        raise HTTPException(status_code=404, detail="未找到该扩展实例记录")

    if matched_view is not None:
        if bool(matched_view.get("connected")):
            raise HTTPException(
                status_code=400,
                detail="该扩展实例当前处于在线状态，仅允许删除离线的空记录",
            )
        bound_accounts = matched_view.get("accounts") or []
        if len(bound_accounts) > 0:
            raise HTTPException(
                status_code=400,
                detail="该扩展实例名下仍关联着号池账号，仅允许删除 0 账号的离线空记录",
            )

    with extension_bridge._STORAGE_LOCK:
        latest_records = extension_bridge._load_instance_records()
        if cleaned_id in latest_records:
            latest_records.pop(cleaned_id, None)
            extension_bridge._save_instance_records(latest_records)
        extension_bridge._instances.pop(cleaned_id, None)

    return {
        "ok": True,
        "deleted_instance_id": cleaned_id,
    }


def _install_extension_and_keepalive_hooks() -> None:
    """Install real-time browser process check and closed-browser auto-wake hooks."""
    global _ORIG_EXT_IS_CONNECTED
    global _ORIG_EXT_GET_CONNECTED_INSTANCES
    global _ORIG_EXT_GET_STATUS
    global _ORIG_EXT_REQUEST_REFRESH
    global _ORIG_CK_REFRESH_ALL
    global _ORIG_CK_SILENT_LOOP

    from aistudio_api.api.state import runtime_state
    from aistudio_api.application import cookie_keepalive
    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cookie_keepalive,
    )

    if _ORIG_EXT_IS_CONNECTED is None:
        _ORIG_EXT_IS_CONNECTED = extension_bridge.is_connected
    if _ORIG_EXT_GET_CONNECTED_INSTANCES is None:
        _ORIG_EXT_GET_CONNECTED_INSTANCES = extension_bridge.get_connected_instances
    if _ORIG_EXT_GET_STATUS is None:
        _ORIG_EXT_GET_STATUS = extension_bridge.get_status
    if _ORIG_EXT_REQUEST_REFRESH is None:
        _ORIG_EXT_REQUEST_REFRESH = extension_bridge.request_refresh
    if _ORIG_CK_REFRESH_ALL is None:
        _ORIG_CK_REFRESH_ALL = cookie_keepalive.refresh_all
    if _ORIG_CK_SILENT_LOOP is None:
        _ORIG_CK_SILENT_LOOP = cookie_keepalive.silent_browser_keepalive_loop

    orig_is_conn = _ORIG_EXT_IS_CONNECTED
    orig_get_conn = _ORIG_EXT_GET_CONNECTED_INSTANCES
    orig_get_status = _ORIG_EXT_GET_STATUS
    orig_req_refresh = _ORIG_EXT_REQUEST_REFRESH
    orig_refresh_all = _ORIG_CK_REFRESH_ALL

    def _desktop_is_connected(*, max_age_seconds: float = 90.0) -> bool:
        sync_live_extension_process_state()
        return bool(orig_is_conn(max_age_seconds=max_age_seconds))

    def _desktop_get_connected_instances(
        *, max_age_seconds: float = 90.0
    ) -> list[dict[str, Any]]:
        sync_live_extension_process_state()
        return list(orig_get_conn(max_age_seconds=max_age_seconds))

    def _desktop_get_status() -> dict[str, Any]:
        sync_live_extension_process_state()
        return dict(orig_get_status())

    async def _desktop_request_refresh(
        *,
        account_id: str | None = None,
        instance_id: str | None = None,
        strict_account_binding: bool = False,
        force_tab: bool = False,
        mode: str = "update_only",
        name_prefix: str = "Google Account",
        group: str = "default",
        reason: str = "manual",
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        effective_iid = await ensure_browsers_awake_for_extension(
            instance_id=instance_id,
            account_id=account_id,
        )
        _expire_superseded_in_memory_instances()
        # Keep timeout >= 35s so Firefox MV3's 30s event-page keepalive alarm can wake & reply
        effective_timeout = max(float(timeout), 35.0)
        return await orig_req_refresh(
            account_id=account_id,
            instance_id=effective_iid,
            strict_account_binding=strict_account_binding,
            force_tab=force_tab,
            mode=mode,
            name_prefix=name_prefix,
            group=group,
            reason=reason,
            timeout=effective_timeout,
        )

    async def _desktop_refresh_all(
        *,
        reason: str = "keepalive",
        only_ids: list[str] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        cfg = get_configured_cookie_keepalive()
        if not bool(cfg.get("allow_direct_rotate", False)):
            service = runtime_state.account_service
            accounts = service.list_accounts() if service is not None else []
            has_targets = any(
                (acc.id in only_ids if only_ids else getattr(acc, "enabled", True))
                and (force or not getattr(acc, "needs_verification", False))
                for acc in accounts
            )
            if has_targets:
                target_aid = only_ids[0] if (only_ids and len(only_ids) == 1) else None
                await ensure_browsers_awake_for_extension(account_id=target_aid)
        return await orig_refresh_all(reason=reason, only_ids=only_ids, force=force)

    async def _desktop_silent_browser_keepalive_loop() -> None:
        await asyncio.sleep(30.0)
        wake = cookie_keepalive._get_silent_browser_wake()
        skip_next_refresh = False
        while True:
            wake.clear()
            cfg = get_configured_cookie_keepalive()
            raw_mode = cfg.get("browser_mode")
            mode = "off" if raw_mode is False else str(raw_mode or "off").strip().lower()
            interval = cookie_keepalive._safe_interval_minutes(
                cfg.get("browser_interval_minutes"), 60.0, 3.0
            )
            if (
                not cfg.get("enabled", True)
                or mode == "off"
                or bool(cfg.get("allow_direct_rotate", False))
            ):
                skip_next_refresh = False
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout=120.0)
                continue
            if not skip_next_refresh:
                try:
                    service = runtime_state.account_service
                    accounts = service.list_accounts() if service is not None else []
                    has_enabled = any(
                        getattr(a, "enabled", True)
                        and not getattr(a, "needs_verification", False)
                        for a in accounts
                    )
                    if has_enabled and not extension_bridge.is_connected():
                        await ensure_browsers_awake_for_extension()
                    if extension_bridge.is_connected():
                        res = await extension_bridge.request_refresh(
                            force_tab=False,
                            reason="silent_keepalive",
                            timeout=35.0,
                        )
                        cookie_keepalive.logger.info(
                            "扩展无感知刷新: ok=%s, updated=%s, needs_login=%s",
                            res.get("ok"),
                            res.get("updated_count"),
                            res.get("needs_login"),
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    cookie_keepalive.logger.warning("扩展无感知保活异常: %s", exc)
            skip_next_refresh = False
            woken = False
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), timeout=interval * 60.0)
                woken = True
            if woken:
                skip_next_refresh = True

    extension_bridge.is_connected = _desktop_is_connected  # type: ignore[assignment]
    extension_bridge.get_connected_instances = _desktop_get_connected_instances  # type: ignore[assignment]
    extension_bridge.get_status = _desktop_get_status  # type: ignore[assignment]
    extension_bridge.request_refresh = _desktop_request_refresh  # type: ignore[assignment]
    cookie_keepalive.refresh_all = _desktop_refresh_all  # type: ignore[assignment]
    cookie_keepalive.silent_browser_keepalive_loop = (  # type: ignore[assignment]
        _desktop_silent_browser_keepalive_loop
    )


def _register_desktop_routes(app_mod: Any) -> None:
    """Register priority desktop version, silent browser & instance cleanup routes."""
    from aistudio_api.api import dependencies as deps_mod
    from aistudio_api.infrastructure.utils.activity_log import is_direct_local_request

    desktop_router = APIRouter()

    @desktop_router.get(
        "/system/update/check",
        dependencies=[Depends(deps_mod.require_web_auth)],
    )
    async def desktop_system_update_check(
        fast: bool = False,
        channel: str | None = None,
    ) -> dict[str, Any]:
        _ = (fast, channel)
        return copy.deepcopy(DESKTOP_VERSION_PAYLOAD)

    @desktop_router.get(
        "/api/desktop/version",
        dependencies=[Depends(deps_mod.require_web_auth)],
    )
    async def desktop_version_info() -> dict[str, Any]:
        return copy.deepcopy(DESKTOP_VERSION_PAYLOAD)

    @desktop_router.post("/api/desktop/browsers/launch-silent")
    async def desktop_launch_browsers_silent(request: Request) -> dict[str, Any]:
        if not is_direct_local_request(request):
            raise HTTPException(status_code=403, detail="仅限本机调用")

        profile_key: str | None = None
        raw_body = await request.body()
        if raw_body and raw_body.strip():
            try:
                payload = json.loads(raw_body)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail="请求体不是合法的 JSON"
                ) from exc
            if isinstance(payload, dict) and payload.get("profile_key") is not None:
                cleaned = str(payload.get("profile_key") or "").strip()
                profile_key = cleaned or None

        return launch_extension_browsers_silently(profile_key=profile_key)

    @desktop_router.delete("/api/desktop/extension/instances/{instance_id}")
    async def desktop_delete_offline_instance(
        instance_id: str,
        request: Request,
    ) -> dict[str, Any]:
        if not is_direct_local_request(request):
            raise HTTPException(status_code=403, detail="仅限本机管理控制台执行清理操作")
        return delete_offline_empty_extension_instance(instance_id)

    new_routes = list(desktop_router.routes)
    for route in new_routes:
        setattr(route, _DESKTOP_ROUTE_ATTR, True)

    existing_routes = [
        r
        for r in app_mod.app.router.routes
        if not getattr(r, _DESKTOP_ROUTE_ATTR, False)
    ]
    app_mod.app.router.routes[:] = [*new_routes, *existing_routes]
    app_mod.app.openapi_schema = None


def install_desktop_hooks(
    *,
    static_dir_override: Path | None = None,
) -> Any:
    """Install all Windows Desktop in-memory hooks onto the FastAPI application.

    Idempotent and safe to invoke repeatedly from unit tests or runtime startup.
    """
    import aistudio_api.api.app as app_mod

    _install_local_admin_guard(app_mod)
    _install_extension_and_keepalive_hooks()
    _mount_desktop_static(app_mod, static_dir_override=static_dir_override)
    _register_desktop_routes(app_mod)
    return app_mod.app


def main() -> None:
    if PROJECT_ROOT.is_dir():
        os.chdir(PROJECT_ROOT)
    install_desktop_hooks()

    try:
        import main as root_main
    except ImportError:
        from aistudio_api import main as root_main  # type: ignore[no-redef]

    root_main.main()


if __name__ == "__main__":
    main()
