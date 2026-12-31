#!/usr/bin/env python3
"""Zero-intrusion Windows Desktop gateway bootstrapper.

Wraps the upstream FastAPI application in-memory without modifying any file
under ``src/`` or root ``main.py``:
1. Mounts ``windows-desktop/dist-static`` when present in dev/staging builds
   (falling back to ``src/aistudio_api/static`` in packaged ZIPs).
2. Enforces a pure-local passwordless admin console guard while keeping
   ``/v1/*`` and ``/v1beta/*`` API endpoints accessible to both localhost and
   LAN clients simultaneously by default (``0.0.0.0``).
3. Overrides ``/system/update/check`` and exposes ``/api/desktop/version`` with
   independent desktop version metadata (no upstream GitHub update polling).
4. Enhances Windows Edge / Chrome unpacked extension profile discovery (handling
   ``FILE_SHARE_DELETE`` locked ``Preferences``, ``protection.macs`` entries, and
   active/bound instance linkage so Edge cards always render in UI).
5. Isolates browser auto-wakeup strictly to the target browser profile or account
   owner (never launching Firefox when pulling/renewing an Edge account), forces
   newly spawned Firefox windows minimized to the taskbar via Win32 ``ShowWindowAsync``,
   and exposes ``DELETE /api/desktop/extension/instances/{instance_id}`` for manual
   ``×`` deletion of offline 0-account extension records.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel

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
_SW_SHOWNOACTIVATE = 4
_SW_MINIMIZE = 6
_SW_SHOWMINNOACTIVE = 7
_MAX_SHARED_PREF_READ_BYTES = 16 * 1024 * 1024
_INSTANCE_ID_SCAN_RE = re.compile(r"br_[0-9a-f]{8,24}")

# Saved original upstream callables so install_desktop_hooks() is 100% idempotent
_ORIG_APP_IS_AUTH_NOISE: Any = None
_ORIG_EXT_IS_CONNECTED: Any = None
_ORIG_EXT_GET_CONNECTED_INSTANCES: Any = None
_ORIG_EXT_GET_STATUS: Any = None
_ORIG_EXT_DISCOVER_PROFILES: Any = None
_ORIG_EXT_REQUEST_REFRESH: Any = None
_ORIG_CK_REFRESH_ALL: Any = None
_ORIG_CK_SILENT_LOOP: Any = None

_NO_ACTIVE_ACCOUNT_ERROR_INTERVAL_SECONDS = 60.0
_NO_ACTIVE_ACCOUNT_PATHS: frozenset[str] = frozenset(
    {"/api/accounts/active", "/accounts/active"}
)
_no_active_account_lock = threading.Lock()
_last_no_active_account_error_at: float | None = None


def reset_no_active_account_error_throttle() -> None:
    """Reset the 60-second '/api/accounts/active' 404 error log throttle state."""
    global _last_no_active_account_error_at
    with _no_active_account_lock:
        _last_no_active_account_error_at = None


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


class _DesktopExtensionTriggerRequest(BaseModel):
    account_id: str | None = None
    instance_id: str | None = None
    profile_key: str | None = None
    force_tab: bool = True
    open_browser: bool = False
    mode: str = "update_only"
    name_prefix: str = "Google Account"
    group: str = "default"
    reason: str = "manual_ui"


def _read_file_bytes_shared(fp: Path) -> bytes | None:
    """Read a file even if Chromium/Edge holds a Windows FILE_SHARE_DELETE handle on it."""
    try:
        if not fp.is_file():
            return None
    except OSError:
        return None

    try:
        return fp.read_bytes()
    except OSError:
        if sys.platform != "win32":
            return None

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        GENERIC_READ = 0x80000000
        FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
        OPEN_EXISTING = 3
        FILE_ATTRIBUTE_NORMAL = 0x00000080
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.GetFileSizeEx.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.LARGE_INTEGER),
        ]
        k32.GetFileSizeEx.restype = wintypes.BOOL
        k32.ReadFile.argtypes = [
            wintypes.HANDLE,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        k32.ReadFile.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        handle = k32.CreateFileW(
            str(fp),
            GENERIC_READ,
            FILE_SHARE_ALL,
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if not handle or handle == INVALID_HANDLE_VALUE:
            return None
        try:
            fsize = wintypes.LARGE_INTEGER()
            if not k32.GetFileSizeEx(handle, ctypes.byref(fsize)):
                return None
            nbytes = int(fsize.value)
            if nbytes <= 0:
                return b""
            if nbytes > _MAX_SHARED_PREF_READ_BYTES:
                nbytes = _MAX_SHARED_PREF_READ_BYTES
            buf = ctypes.create_string_buffer(nbytes)
            read_n = wintypes.DWORD(0)
            if not k32.ReadFile(
                handle, buf, nbytes, ctypes.byref(read_n), None
            ):
                return None
            return buf.raw[: int(read_n.value)]
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return None


def _read_chromium_profile_instance_ids_shared(
    profile_dir: Path, extension_id: str
) -> list[str]:
    """Scan Chromium Local Extension Settings using shared-handle reads."""
    ext_storage_dir = profile_dir / "Local Extension Settings" / extension_id
    try:
        if not ext_storage_dir.is_dir():
            return []
        files = sorted(
            ext_storage_dir.iterdir(),
            key=lambda p: p.stat().st_mtime if p.is_file() else 0.0,
        )
    except OSError:
        return []

    found: list[str] = []
    seen: set[str] = set()
    for fp in files:
        if fp.suffix.lower() not in (".log", ".ldb", ".sst"):
            continue
        raw_bytes = _read_file_bytes_shared(fp)
        if not raw_bytes:
            continue
        raw_text = raw_bytes.decode("utf-8", errors="ignore")
        for match in _INSTANCE_ID_SCAN_RE.findall(raw_text):
            if match not in seen:
                seen.add(match)
                found.append(match)
    return found


def _get_pids_by_browser_family() -> dict[str, set[int]] | None:
    """Return active browser PIDs grouped by family via Toolhelp32 (<0.5ms)."""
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
            by_fam: dict[str, set[int]] = {}
            if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                while True:
                    exe_name = str(entry.szExeFile or "").strip().lower()
                    fam = _EXE_TO_BROWSER_FAMILY.get(exe_name)
                    if fam:
                        by_fam.setdefault(fam, set()).add(int(entry.th32ProcessID))
                    if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                        break
            return by_fam
        finally:
            kernel32.CloseHandle(snap)
    except Exception:
        return None


def _get_running_browser_families() -> set[str] | None:
    """Return active browser families on Windows via Toolhelp32 (<0.5ms, zero subprocess).

    Returns ``None`` on non-Windows platforms, when under pytest (unless explicitly
    monkeypatched by tests), or if snapshot enumeration is unavailable.
    """
    by_fam = _get_pids_by_browser_family()
    return set(by_fam.keys()) if by_fam is not None else None


def _snapshot_browser_hwnds(window_class: str) -> set[int]:
    """Return all currently existing top-level HWNDs of ``window_class`` on Windows."""
    if sys.platform != "win32" or os.getenv("PYTEST_CURRENT_TEST"):
        return set()
    try:
        user32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        hwnds: set[int] = set()
        cls_buf = ctypes.create_unicode_buffer(64)

        def _cb(hwnd: int, _lparam: int) -> bool:
            length = user32.GetClassNameW(hwnd, cls_buf, 64)
            if length > 0 and cls_buf.value == window_class:
                hwnds.add(int(hwnd))
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        return hwnds
    except Exception:
        return set()


def _start_browser_minimize_watcher(
    pre_existing_hwnds: set[int],
    window_class: str,
    browser_family: str,
    visible_hold_seconds: float = 3.5,
) -> None:
    """Display newly created browser ``about:blank`` window for ``visible_hold_seconds`` without stealing focus, then minimize to taskbar.

    Strictly verifies that the window PID belongs to ``browser_family`` (``msedge.exe``,
    ``chrome.exe``, or ``firefox.exe``) so Electron / WebView2 windows are never touched.
    """
    if sys.platform != "win32" or os.getenv("PYTEST_CURRENT_TEST"):
        return

    def _worker() -> None:
        try:
            user32 = ctypes.windll.user32
            WNDENUMPROC = ctypes.WINFUNCTYPE(
                wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
            )
            cls_buf = ctypes.create_unicode_buffer(64)
            hold_secs = max(0.0, float(visible_hold_seconds))
            deadline = time.monotonic() + 14.0
            first_seen_at: float | None = None

            while time.monotonic() < deadline:
                time.sleep(0.08)
                by_fam = _get_pids_by_browser_family() or {}
                family_pids = by_fam.get(browser_family) or set()
                if not family_pids:
                    continue

                def _cb(hwnd: int, _lparam: int) -> bool:
                    nonlocal first_seen_at
                    h_int = int(hwnd)
                    if h_int in pre_existing_hwnds:
                        return True
                    if not user32.IsWindowVisible(hwnd):
                        return True
                    length = user32.GetClassNameW(hwnd, cls_buf, 64)
                    if length > 0 and cls_buf.value == window_class:
                        win_pid = wintypes.DWORD(0)
                        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
                        if int(win_pid.value) not in family_pids:
                            return True
                        now_cb = time.monotonic()
                        if first_seen_at is None:
                            first_seen_at = now_cb
                        if (now_cb - first_seen_at) >= hold_secs:
                            if not user32.IsIconic(hwnd):
                                user32.ShowWindowAsync(hwnd, _SW_MINIMIZE)
                    return True

                user32.EnumWindows(WNDENUMPROC(_cb), 0)
                if first_seen_at is not None:
                    if (time.monotonic() - first_seen_at) >= (hold_secs + 1.0):
                        break
        except Exception:
            pass

    threading.Thread(
        target=_worker,
        name=f"browser-minimizer-{browser_family}",
        daemon=True,
    ).start()


def _get_open_browser_window_families(
    pids_by_family: dict[str, set[int]] | None,
) -> set[str] | None:
    """Return browser families (firefox/edge/chrome/chromium) that own >=1 open top-level window.

    Minimized taskbar windows still have ``IsWindowVisible == True`` in Win32, whereas a
    windowless Windows 11 Edge 'Startup Boost' background stub has zero visible windows.
    """
    if (
        pids_by_family is None
        or sys.platform != "win32"
        or os.getenv("PYTEST_CURRENT_TEST")
    ):
        return None
    try:
        chromium_pid_to_fam: dict[int, str] = {}
        for fam in ("edge", "chrome", "chromium"):
            for pid in pids_by_family.get(fam, ()):
                chromium_pid_to_fam[pid] = fam
        firefox_pids: set[int] = set(pids_by_family.get(
            "firefox", ()
        ))
        if not chromium_pid_to_fam and not firefox_pids:
            return set()

        user32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        cls_buf = ctypes.create_unicode_buffer(64)
        vis_families: set[str] = set()

        def _cb(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetClassNameW(hwnd, cls_buf, 64)
            if length <= 0:
                return True
            cls_name = cls_buf.value
            if cls_name == "Chrome_WidgetWin_1" and chromium_pid_to_fam:
                win_pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
                fam = chromium_pid_to_fam.get(int(win_pid.value))
                if fam:
                    vis_families.add(fam)
            elif cls_name == "MozillaWindowClass" and firefox_pids:
                win_pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
                if int(win_pid.value) in firefox_pids:
                    vis_families.add("firefox")
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        return vis_families
    except Exception:
        return None


def _get_visible_chromium_window_families(
    pids_by_family: dict[str, set[int]] | None,
) -> set[str] | None:
    """Return Chromium families (edge/chrome/chromium) that own >=1 visible top-level window."""
    open_fams = _get_open_browser_window_families(pids_by_family)
    if open_fams is None:
        return None
    return open_fams & {"edge", "chrome", "chromium"}


def sync_live_extension_process_state() -> set[str] | None:
    """Clear stale in-memory 90s online timestamps if the browser process/window exited.

    Does NOT delete any records from ``data/browser_instances.json`` on disk.
    """
    from aistudio_api.infrastructure.browser import extension_bridge

    running = _get_running_browser_families()
    if running is None:
        return None

    vis_chromium = _get_visible_chromium_window_families(_get_pids_by_browser_family())
    now = time.time()
    any_still_online = False
    for inst in list(extension_bridge._instances.values()):
        if not isinstance(inst, dict):
            continue
        hint = str(inst.get("browser_hint") or "").strip().lower()
        proc_dead = hint in _KNOWN_BROWSER_FAMILIES and hint not in running
        chromium_windowless_stub = (
            vis_chromium is not None
            and hint in ("edge", "chrome", "chromium")
            and hint not in vis_chromium
            and not _has_active_wait_poll(inst)
        )
        if proc_dead or chromium_windowless_stub:
            inst["last_seen_at"] = 0.0
        else:
            ts = inst.get("last_seen_at")
            if isinstance(ts, (int, float)) and (now - float(ts)) <= 90.0:
                any_still_online = True

    state_hint = str(extension_bridge._state.get("browser_hint") or "").strip().lower()
    if not any_still_online and (
        not state_hint
        or (state_hint in _KNOWN_BROWSER_FAMILIES and state_hint not in running)
        or (
            vis_chromium is not None
            and state_hint in ("edge", "chrome", "chromium")
            and state_hint not in vis_chromium
        )
    ):
        extension_bridge._state["last_seen_at"] = 0.0

    return running


def _has_active_wait_poll(inst: dict[str, Any]) -> bool:
    ev = inst.get("wait_event")
    waiters = getattr(ev, "_waiters", None)
    return bool(waiters and any(not w.done() for w in waiters))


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
            if not _has_active_wait_poll(older) and older is not newest:
                older["last_seen_at"] = 0.0


def _discover_windows_chromium_profiles_supplement(
    existing_profiles: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Supplement upstream discover_extension_profiles() for Windows Edge / Chrome.

    Upstream ``fp.read_text(encoding='utf-8')`` fails when Edge holds a Windows
    ``FILE_SHARE_DELETE`` lock or Browser Data Protection on ``Secure Preferences`` /
    ``Preferences``, or when Edge stores unpacked developer extensions under
    ``protection.macs.extensions.settings`` instead of ``extensions.settings``.
    """
    from aistudio_api.infrastructure.browser import extension_bridge

    ext_id = extension_bridge.EXTENSION_ID
    prefs = extension_bridge.load_launcher_prefs()
    disabled = {str(x) for x in (prefs.get("disabled_profiles") or []) if x}
    raw_aliases = prefs.get("profile_aliases")
    aliases: dict[str, Any] = raw_aliases if isinstance(raw_aliases, dict) else {}

    found: list[dict[str, Any]] = [
        dict(p) for p in existing_profiles if isinstance(p, dict)
    ]
    found_by_key: dict[str, dict[str, Any]] = {
        str(p.get("profile_key") or ""): p for p in found if p.get("profile_key")
    }

    now = time.time()
    records = extension_bridge._load_instance_records()
    known_iids_by_family: dict[str, list[str]] = {}
    active_or_bound_families: set[str] = set()

    for iid, inst in list(extension_bridge._instances.items()):
        if not isinstance(inst, dict):
            continue
        fam = extension_bridge._normalize_browser_family(inst.get("browser_hint"))
        ts = inst.get("last_seen_at")
        is_online = isinstance(ts, (int, float)) and (now - float(ts)) <= 90.0
        if fam in ("edge", "chrome") and is_online:
            active_or_bound_families.add(fam)
            lst = known_iids_by_family.setdefault(fam, [])
            if iid and iid not in lst:
                lst.append(iid)

    for iid, rec in records.items():
        if not isinstance(rec, dict):
            continue
        fam = extension_bridge._normalize_browser_family(rec.get("browser_hint"))
        if fam not in ("edge", "chrome"):
            continue
        lst = known_iids_by_family.setdefault(fam, [])
        if iid and iid != "default" and iid not in lst:
            lst.append(iid)
        if (rec.get("account_ids") or []) or (rec.get("cookie_ids") or []):
            active_or_bound_families.add(fam)

    for b_type, b_name, root in extension_bridge._browser_roots():
        if b_type not in ("edge", "chrome"):
            continue
        try:
            if not root.is_dir():
                continue
        except OSError:
            continue

        info_cache: dict[str, Any] = {}
        ls_bytes = _read_file_bytes_shared(root / "Local State")
        if ls_bytes:
            with contextlib.suppress(Exception):
                ls_data = json.loads(ls_bytes.decode("utf-8", errors="ignore"))
                if isinstance(ls_data, dict):
                    raw_ic = (ls_data.get("profile") or {}).get("info_cache")
                    if isinstance(raw_ic, dict):
                        info_cache = raw_ic

        try:
            candidate_dirs = [
                entry
                for entry in sorted(root.iterdir())
                if entry.is_dir()
                and (entry.name == "Default" or entry.name.startswith("Profile "))
            ]
        except OSError:
            candidate_dirs = []

        storage_dirs_for_browser: list[Path] = []
        for entry in candidate_dirs:
            try:
                if (entry / "Local Extension Settings" / ext_id).is_dir() or (
                    entry / "Sync Extension Settings" / ext_id
                ).is_dir():
                    storage_dirs_for_browser.append(entry)
            except OSError:
                continue

        for entry in candidate_dirs:
            profile_key = f"{b_type}:{entry.name}"
            if profile_key in found_by_key:
                existing_prof = found_by_key[profile_key]
                if not existing_prof.get("instance_ids"):
                    shared_iids = _read_chromium_profile_instance_ids_shared(
                        entry, ext_id
                    )
                    if shared_iids:
                        existing_prof["instance_ids"] = shared_iids
                continue

            has_ext = False
            ext_enabled = False
            any_pref_parsed = False
            explicitly_disabled = False
            raw_id_mentioned = False

            ext_install_dir = entry / "Extensions" / ext_id
            with contextlib.suppress(OSError):
                if ext_install_dir.is_dir() and any(ext_install_dir.iterdir()):
                    has_ext = True
                    ext_enabled = True

            for fname in ("Secure Preferences", "Preferences"):
                fp = entry / fname
                raw_bytes = _read_file_bytes_shared(fp)
                if raw_bytes is None:
                    continue
                text = raw_bytes.decode("utf-8", errors="ignore")
                if ext_id in text:
                    raw_id_mentioned = True
                try:
                    pdata = json.loads(text)
                except Exception:
                    continue
                if not isinstance(pdata, dict):
                    continue
                any_pref_parsed = True

                ext_cfg = (pdata.get("extensions") or {}).get("settings") or {}
                if isinstance(ext_cfg, dict):
                    matched_entry: dict[str, Any] | None = None
                    if ext_id in ext_cfg and isinstance(ext_cfg[ext_id], dict):
                        matched_entry = ext_cfg[ext_id]
                    else:
                        for cfg_val in ext_cfg.values():
                            if not isinstance(cfg_val, dict):
                                continue
                            manifest = cfg_val.get("manifest")
                            m_name = (
                                str(manifest.get("name") or "")
                                if isinstance(manifest, dict)
                                else ""
                            )
                            p_val = (
                                str(cfg_val.get("path") or "")
                                .replace("\\", "/")
                                .rstrip("/")
                            )
                            if "AI Studio PG" in m_name or p_val.endswith(
                                "/extension"
                            ):
                                matched_entry = cfg_val
                                break

                    if matched_entry is not None:
                        has_ext = True
                        state_val = matched_entry.get("state")
                        dis_reasons = matched_entry.get("disable_reasons")
                        ext_enabled = (
                            state_val is None or state_val == 1
                        ) and not dis_reasons
                        if not ext_enabled:
                            explicitly_disabled = True
                        break

                mac_settings = (
                    (((pdata.get("protection") or {}).get("macs") or {}).get("extensions") or {}).get("settings")
                    or {}
                )
                if (
                    not has_ext
                    and isinstance(mac_settings, dict)
                    and ext_id in mac_settings
                ):
                    has_ext = True
                    ext_enabled = not explicitly_disabled

            prof_iids = _read_chromium_profile_instance_ids_shared(entry, ext_id)
            has_storage = entry in storage_dirs_for_browser

            if not has_ext and not explicitly_disabled and has_storage:
                fam_known_iids = set(known_iids_by_family.get(b_type, ()))
                if (
                    raw_id_mentioned
                    or (not any_pref_parsed)
                    or bool(set(prof_iids) & fam_known_iids)
                    or (
                        b_type in active_or_bound_families
                        and len(storage_dirs_for_browser) == 1
                    )
                ):
                    has_ext = True
                    ext_enabled = True

            if not has_ext:
                continue

            meta = (
                info_cache.get(entry.name, {})
                if isinstance(info_cache, dict)
                else {}
            )
            meta_dict = meta if isinstance(meta, dict) else {}
            prof_name = str(meta_dict.get("name") or entry.name)
            short_browser = "Edge" if b_type == "edge" else "Chrome"
            default_display = f"{short_browser} · {prof_name}"
            display_name = str(aliases.get(profile_key) or default_display)

            prof_record: dict[str, Any] = {
                "profile_key": profile_key,
                "browser": b_type,
                "browser_name": b_name,
                "profile_dir": entry.name,
                "profile_name": prof_name,
                "display_name": display_name,
                "gaia_email": str(meta_dict.get("user_name") or ""),
                "extension_installed": True,
                "extension_enabled": ext_enabled,
                "auto_launch": profile_key not in disabled,
                "instance_ids": prof_iids,
            }
            found.append(prof_record)
            found_by_key[profile_key] = prof_record

        # Safety net: if an Edge/Chrome extension is actively connected or bound to pool
        # accounts on this machine, ensure Default profile card is visible even before storage flushes.
        has_any_for_family = any(
            str(p.get("browser") or "").strip().lower() == b_type for p in found
        )
        default_dir = root / "Default"
        if (
            not has_any_for_family
            and b_type in active_or_bound_families
            and default_dir.is_dir()
        ):
            profile_key = f"{b_type}:Default"
            meta = (
                info_cache.get("Default", {})
                if isinstance(info_cache, dict)
                else {}
            )
            meta_dict = meta if isinstance(meta, dict) else {}
            prof_name = str(meta_dict.get("name") or "Default")
            short_browser = "Edge" if b_type == "edge" else "Chrome"
            default_display = f"{short_browser} · {prof_name}"
            display_name = str(aliases.get(profile_key) or default_display)
            prof_record = {
                "profile_key": profile_key,
                "browser": b_type,
                "browser_name": b_name,
                "profile_dir": "Default",
                "profile_name": prof_name,
                "display_name": display_name,
                "gaia_email": str(meta_dict.get("user_name") or ""),
                "extension_installed": True,
                "extension_enabled": True,
                "auto_launch": profile_key not in disabled,
                "instance_ids": list(known_iids_by_family.get(b_type, ())),
            }
            found.append(prof_record)
            found_by_key[profile_key] = prof_record

        # When there is a single discovered profile for Edge/Chrome and LevelDB lock prevented
        # reading instance_ids directly from disk, attach known same-family instance_ids.
        same_family_profiles = [
            p for p in found if str(p.get("browser") or "").strip().lower() == b_type
        ]
        if len(same_family_profiles) == 1 and known_iids_by_family.get(b_type):
            only_prof = same_family_profiles[0]
            merged_iids = list(only_prof.get("instance_ids") or [])
            for kiid in known_iids_by_family[b_type]:
                if kiid not in merged_iids:
                    merged_iids.append(kiid)
            only_prof["instance_ids"] = merged_iids

    return found


def _resolve_bound_browser_targets_for_accounts(
    account_ids: list[str],
) -> tuple[set[str], set[str]]:
    """Resolve exact bound (profile_keys, browser_families) for the given pool account IDs.

    Checks both ``find_account_browser_profile`` AND ``data/browser_instances.json``
    (matching ``account_ids``, ``cookie_ids``, and ``anchors``) so an Edge-bound account
    NEVER falls back to launching Firefox!
    """
    from aistudio_api.api.state import runtime_state
    from aistudio_api.infrastructure.account.cookie_parser import (
        compute_session_anchor,
        load_cookies_from_auth_file,
    )
    from aistudio_api.infrastructure.browser import extension_bridge

    if not account_ids:
        return set(), set()

    service = runtime_state.account_service
    records = extension_bridge._load_instance_records()
    profile_keys: set[str] = set()
    families: set[str] = set()

    for aid in account_ids:
        clean_aid = str(aid or "").strip()
        if not clean_aid:
            continue

        with contextlib.suppress(Exception):
            prof = extension_bridge.find_account_browser_profile(
                clean_aid, runtime_state
            )
            if isinstance(prof, dict):
                pk = str(prof.get("profile_key") or "").strip()
                bf = extension_bridge._normalize_browser_family(prof.get("browser"))
                if pk:
                    profile_keys.add(pk)
                if bf:
                    families.add(bf)

        acc_cid: str | None = None
        acc_anchor: str = ""
        if service is not None:
            acc_meta = service.get_account(clean_aid)
            if acc_meta is not None and getattr(acc_meta, "cookie_id", None):
                acc_cid = str(acc_meta.cookie_id)
            get_apath = getattr(service, "get_account_auth_path", None)
            if callable(get_apath):
                apath = get_apath(clean_aid)
                if isinstance(apath, (str, Path)):
                    with contextlib.suppress(Exception):
                        acc_anchor = compute_session_anchor(
                            load_cookies_from_auth_file(apath)
                        )

        for rec in records.values():
            if not isinstance(rec, dict):
                continue
            rec_aids = {str(x) for x in (rec.get("account_ids") or []) if x}
            rec_cids = {str(x) for x in (rec.get("cookie_ids") or []) if x}
            rec_anchors = {str(x) for x in (rec.get("anchors") or []) if x}
            if isinstance(rec.get("anchor"), str) and rec["anchor"]:
                rec_anchors.add(rec["anchor"])

            if (
                clean_aid in rec_aids
                or (acc_cid is not None and acc_cid in rec_cids)
                or (acc_anchor and acc_anchor in rec_anchors)
            ):
                bf = extension_bridge._normalize_browser_family(
                    rec.get("browser_hint")
                )
                if bf:
                    families.add(bf)

    return profile_keys, families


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
            "Windows 桌面版安全策略已启用：管理控制台仅限本机免密访问 (http://127.0.0.1:%d)，本机与局域网 API 默认同时开启",
            port,
        )

    app_mod._announce_admin_password = _desktop_announce_admin_password


def _install_error_noise_throttle(app_mod: Any) -> None:
    """Rate-limit '/api/accounts/active' 404 ('没有活跃账号') error records to at most once per 60s."""
    global _ORIG_APP_IS_AUTH_NOISE

    if _ORIG_APP_IS_AUTH_NOISE is None or not getattr(
        app_mod._is_auth_noise, "_is_desktop_hook", False
    ):
        _ORIG_APP_IS_AUTH_NOISE = app_mod._is_auth_noise

    orig_is_auth_noise = _ORIG_APP_IS_AUTH_NOISE

    def _desktop_is_auth_noise(request: Request, status: int) -> bool:
        global _last_no_active_account_error_at

        norm_path = (request.url.path or "").rstrip("/")
        if norm_path in _NO_ACTIVE_ACCOUNT_PATHS:
            if status < 400:
                with _no_active_account_lock:
                    _last_no_active_account_error_at = None
                return False
            if status == 404:
                cached = getattr(request.state, "_desktop_no_active_noise", None)
                if cached is not None:
                    return bool(cached)
                with _no_active_account_lock:
                    now = time.monotonic()
                    is_noisy = (
                        _last_no_active_account_error_at is not None
                        and (now - _last_no_active_account_error_at)
                        < _NO_ACTIVE_ACCOUNT_ERROR_INTERVAL_SECONDS
                    )
                    if not is_noisy:
                        _last_no_active_account_error_at = now
                request.state._desktop_no_active_noise = is_noisy
                return is_noisy

        return bool(orig_is_auth_noise(request, status))

    setattr(_desktop_is_auth_noise, "_is_desktop_hook", True)
    app_mod._is_auth_noise = _desktop_is_auth_noise


def launch_extension_browsers_silently(
    *,
    profile_key: str | None = None,
    only_families: set[str] | None = None,
) -> dict[str, Any]:
    """Launch enabled browser extension profiles in the background with NO URL tab.

    - Chromium / Edge / Chrome: ``--no-startup-window`` (100% windowless background).
    - Firefox: ``-P <profile>`` with Win32 ``SW_SHOWMINNOACTIVE`` + post-spawn
      ``MozillaWindowClass`` ``ShowWindowAsync(SW_MINIMIZE)`` enforcer.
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
            b_fam = extension_bridge._normalize_browser_family(prof.get("browser"))
            if (
                not prof.get("auto_launch", True)
                or prof.get("extension_enabled") is False
            ):
                skipped.append(pkey)
                continue
            if only_families is not None and b_fam not in only_families:
                continue
            target_profiles.append(prof)

        # Fallback: if caller explicitly requested specific Chromium families (e.g. "edge")
        # that weren't in discovered profiles (and weren't explicitly disabled), launch Default silently.
        if only_families and not target_profiles:
            prefs = extension_bridge.load_launcher_prefs()
            disabled_keys = {
                str(x) for x in (prefs.get("disabled_profiles") or []) if x
            }
            for req_fam in sorted(only_families):
                if req_fam not in ("edge", "chrome"):
                    continue
                fallback_key = f"{req_fam}:Default"
                if fallback_key in disabled_keys:
                    continue
                exe_chk, fam_chk = extension_bridge.find_real_browser_executable(
                    req_fam, strict=True
                )
                if exe_chk and fam_chk == req_fam:
                    target_profiles.append(
                        {
                            "profile_key": fallback_key,
                            "browser": req_fam,
                            "profile_dir": "Default",
                            "auto_launch": True,
                            "extension_enabled": True,
                        }
                    )

    launched: list[dict[str, Any]] = []
    already_open: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    open_window_families = _get_open_browser_window_families(
        _get_pids_by_browser_family()
    )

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

        # Never spawn a second blank browser window if this browser already has an open window!
        if open_window_families is not None and actual_family in open_window_families:
            already_open.append(
                {
                    "profile_key": pkey,
                    "browser_family": actual_family,
                    "profile_dir": safe_profile,
                    "reason": "window_already_open",
                }
            )
            if pkey and pkey not in skipped:
                skipped.append(pkey)
            continue

        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt" and hasattr(subprocess, "STARTUPINFO"):
            si = subprocess.STARTUPINFO()
            si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
            si.wShowWindow = _SW_SHOWNOACTIVATE
            popen_kwargs["startupinfo"] = si

        win_cls = (
            "MozillaWindowClass"
            if actual_family == "firefox"
            else "Chrome_WidgetWin_1"
        )
        pre_hwnds = _snapshot_browser_hwnds(win_cls)

        if actual_family == "firefox":
            args = [exe, "-P", safe_profile, "about:blank"]
        else:
            # NOTE: Upstream MV3 extension/manifest.json has no "background" permission,
            # so "--no-startup-window" causes Edge/Chrome to exit in ~200ms with 0 keepalives!
            # Launching a clean blank window ("--new-window about:blank") with SW_SHOWNOACTIVATE
            # displays calmly for 3.5s without stealing focus and then minimizes to the taskbar.
            args = [
                exe,
                f"--profile-directory={safe_profile}",
                "--new-window",
                "about:blank",
            ]

        try:
            subprocess.Popen(args, **popen_kwargs)
            _start_browser_minimize_watcher(pre_hwnds, win_cls, actual_family)
            launched.append(
                {
                    "profile_key": pkey,
                    "ok": True,
                    "silent": True,
                    "minimized": True,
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
        "already_open": already_open,
        "skipped": skipped,
        "total_profiles": len(profiles),
    }
    if failed:
        result["failed"] = failed
    return result


async def _wait_for_launched_extensions_ready(
    *,
    expected_families: set[str],
    instance_id: str | None,
    wait_seconds: float,
) -> None:
    """Wait until freshly launched browser extension(s) connect AND open /pool/extension/wait."""
    from aistudio_api.infrastructure.browser import extension_bridge

    get_conn = _ORIG_EXT_GET_CONNECTED_INSTANCES or extension_bridge.get_connected_instances
    deadline = time.monotonic() + max(1.0, float(wait_seconds))
    connected_at: float | None = None

    while time.monotonic() < deadline:
        await asyncio.sleep(0.2)
        sync_live_extension_process_state()
        now_conn = get_conn()
        now_by_id = {str(c.get("instance_id") or ""): c for c in now_conn}
        now_fams = {
            extension_bridge._normalize_browser_family(c.get("browser_hint"))
            for c in now_conn
            if c.get("browser_hint")
        }

        matched_conn = False
        if instance_id and instance_id in now_by_id:
            matched_conn = True
        elif expected_families and expected_families.issubset(now_fams):
            matched_conn = True

        if not matched_conn:
            continue

        if connected_at is None:
            connected_at = time.monotonic()

        # On real Windows runtime, wait up to 2.5s after initial /sync so background.js
        # finishes opening its /pool/extension/wait long-poll listener on cold boot.
        if os.getenv("PYTEST_CURRENT_TEST"):
            break

        relevant_insts = [
            inst
            for iid, inst in list(extension_bridge._instances.items())
            if isinstance(inst, dict)
            and (
                (instance_id and iid == instance_id)
                or (
                    extension_bridge._normalize_browser_family(inst.get("browser_hint"))
                    in expected_families
                )
            )
            and iid in now_by_id
        ]
        if any(_has_active_wait_poll(inst) for inst in relevant_insts):
            break
        if (time.monotonic() - connected_at) >= 2.5:
            break


async def ensure_browsers_awake_for_extension(
    *,
    profile_key: str | None = None,
    instance_id: str | None = None,
    account_id: str | None = None,
    only_account_ids: list[str] | None = None,
    mode: str = "update_only",
    wait_seconds: float = 20.0,
) -> str | None:
    """Auto-relaunch ONLY the relevant closed browser(s) before import or scheduled renewal.

    Strict browser isolation rules:
    1. ``profile_key`` given (card "导入账号"): wake ONLY ``profile_key`` and target its ``instance_id``.
    2. ``instance_id`` given: wake ONLY that instance's browser profile/family.
    3. ``account_id`` / ``only_account_ids`` / ``mode == 'update_only'`` (account renewal):
       wake ONLY the browser(s) bound to those pool accounts (never waking Firefox for an Edge account!).
    4. Global ``mode == 'import_all'`` (top "一键导入扩展 Cookie"):
       if >=1 browser is ALREADY open & connected, import from it immediately WITHOUT launching closed browsers;
       only launch enabled profiles when ZERO browsers are currently connected.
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
        extension_bridge._normalize_browser_family(c.get("browser_hint"))
        for c in connected_list
        if c.get("browser_hint")
    }

    clean_pkey = str(profile_key or "").strip() or None
    clean_iid = str(instance_id or "").strip() or None

    # --- Rule 1: Specific browser card profile_key ---
    if clean_pkey:
        req_family = extension_bridge._normalize_browser_family(
            clean_pkey.partition(":")[0]
        )
        overview = extension_bridge.get_browsers_overview(runtime_state)
        matched_prof = next(
            (
                p
                for p in (overview.get("profiles") or [])
                if isinstance(p, dict)
                and str(p.get("profile_key") or "") == clean_pkey
            ),
            None,
        )
        if matched_prof is not None and matched_prof.get("connected"):
            prof_iid = str(matched_prof.get("instance_id") or "").strip()
            if prof_iid and prof_iid in connected_by_id:
                return prof_iid
            if clean_iid and clean_iid in connected_by_id:
                return clean_iid

        launch_res = launch_extension_browsers_silently(profile_key=clean_pkey)
        launched_items = [
            item
            for item in (launch_res.get("launched") or [])
            if isinstance(item, dict) and item.get("ok")
        ]
        already_open_items = [
            item
            for item in (launch_res.get("already_open") or [])
            if isinstance(item, dict)
        ]
        if launched_items or already_open_items:
            expected = {
                extension_bridge._normalize_browser_family(item.get("browser_family"))
                for item in (launched_items or already_open_items)
                if item.get("browser_family")
            }
            await _wait_for_launched_extensions_ready(
                expected_families=expected,
                instance_id=clean_iid,
                wait_seconds=wait_seconds if launched_items else min(wait_seconds, 6.0),
            )
            _expire_superseded_in_memory_instances()

        refreshed_overview = extension_bridge.get_browsers_overview(runtime_state)
        refreshed_prof = next(
            (
                p
                for p in (refreshed_overview.get("profiles") or [])
                if isinstance(p, dict)
                and str(p.get("profile_key") or "") == clean_pkey
            ),
            None,
        )
        if refreshed_prof is not None and refreshed_prof.get("connected"):
            resolved_iid = str(refreshed_prof.get("instance_id") or "").strip()
            if resolved_iid:
                return resolved_iid

        final_conn = get_conn()
        same_fam = [
            str(c.get("instance_id") or "")
            for c in final_conn
            if extension_bridge._normalize_browser_family(c.get("browser_hint"))
            == req_family
            and c.get("instance_id")
        ]
        if len(same_fam) == 1:
            return same_fam[0]
        return clean_iid

    # --- Rule 2: Specific instance_id ---
    if clean_iid:
        if clean_iid in connected_by_id:
            return clean_iid

        target_family: str | None = None
        target_profile_key: str | None = None

        mem_inst = extension_bridge._instances.get(clean_iid)
        if isinstance(mem_inst, dict) and mem_inst.get("browser_hint"):
            target_family = extension_bridge._normalize_browser_family(
                mem_inst.get("browser_hint")
            )
        if not target_family:
            rec = extension_bridge._load_instance_records().get(clean_iid)
            if isinstance(rec, dict) and rec.get("browser_hint"):
                target_family = extension_bridge._normalize_browser_family(
                    rec.get("browser_hint")
                )

        overview = extension_bridge.get_browsers_overview(runtime_state)
        for p in overview.get("profiles") or []:
            if not isinstance(p, dict):
                continue
            p_iids = {str(x) for x in (p.get("instance_ids") or []) if x}
            if p.get("instance_id"):
                p_iids.add(str(p["instance_id"]))
            if clean_iid in p_iids:
                target_profile_key = str(p.get("profile_key") or "").strip() or None
                target_family = (
                    extension_bridge._normalize_browser_family(p.get("browser"))
                    or target_family
                )
                break

        if not target_profile_key and not target_family:
            return clean_iid

        if target_profile_key:
            launch_res = launch_extension_browsers_silently(
                profile_key=target_profile_key
            )
        elif target_family and target_family not in connected_families:
            launch_res = launch_extension_browsers_silently(
                only_families={target_family}
            )
        else:
            return clean_iid

        launched_items = [
            item
            for item in (launch_res.get("launched") or [])
            if isinstance(item, dict) and item.get("ok")
        ]
        already_open_items = [
            item
            for item in (launch_res.get("already_open") or [])
            if isinstance(item, dict)
        ]
        if launched_items or already_open_items:
            expected = {
                extension_bridge._normalize_browser_family(item.get("browser_family"))
                for item in (launched_items or already_open_items)
                if item.get("browser_family")
            }
            await _wait_for_launched_extensions_ready(
                expected_families=expected,
                instance_id=clean_iid,
                wait_seconds=wait_seconds if launched_items else min(wait_seconds, 6.0),
            )
            _expire_superseded_in_memory_instances()

        final_conn = get_conn()
        if any(str(c.get("instance_id") or "") == clean_iid for c in final_conn):
            return clean_iid
        if target_family:
            same_fam = [
                str(c.get("instance_id") or "")
                for c in final_conn
                if extension_bridge._normalize_browser_family(c.get("browser_hint"))
                == target_family
                and c.get("instance_id")
            ]
            if len(same_fam) == 1:
                return same_fam[0]
        return clean_iid

    # --- Rule 3: Account renewal (single account_id, only_account_ids, or update_only) ---
    if account_id or only_account_ids or mode != "import_all":
        if account_id:
            target_aids = [account_id]
        elif only_account_ids:
            target_aids = [str(x) for x in only_account_ids if x]
        else:
            service = runtime_state.account_service
            all_accs = service.list_accounts() if service is not None else []
            target_aids = [
                str(a.id)
                for a in all_accs
                if getattr(a, "enabled", True)
                and not getattr(a, "needs_verification", False)
            ]

        bound_pkeys, bound_families = _resolve_bound_browser_targets_for_accounts(
            target_aids
        )
        if not bound_pkeys and not bound_families:
            return None

        offline_families = {
            fam for fam in bound_families if fam and fam not in connected_families
        }
        if not offline_families and not bound_pkeys:
            return None

        launched_items = []
        if bound_pkeys:
            overview = extension_bridge.get_browsers_overview(runtime_state)
            conn_pkeys = {
                str(p.get("profile_key") or "")
                for p in (overview.get("profiles") or [])
                if isinstance(p, dict) and p.get("connected")
            }
            covered_fams: set[str] = set()
            for pk in sorted(bound_pkeys):
                pk_fam = extension_bridge._normalize_browser_family(
                    pk.partition(":")[0]
                )
                covered_fams.add(pk_fam)
                if pk in conn_pkeys:
                    continue
                with contextlib.suppress(HTTPException):
                    res_pk = launch_extension_browsers_silently(profile_key=pk)
                    launched_items.extend(
                        item
                        for item in (res_pk.get("launched") or [])
                        if isinstance(item, dict) and item.get("ok")
                    )
            rem_fams = offline_families - covered_fams
            if rem_fams:
                res_rem = launch_extension_browsers_silently(only_families=rem_fams)
                launched_items.extend(
                    item
                    for item in (res_rem.get("launched") or [])
                    if isinstance(item, dict) and item.get("ok")
                )
        elif offline_families:
            res_fam = launch_extension_browsers_silently(
                only_families=offline_families
            )
            launched_items.extend(
                item
                for item in (res_fam.get("launched") or [])
                if isinstance(item, dict) and item.get("ok")
            )

        if launched_items:
            expected = {
                extension_bridge._normalize_browser_family(item.get("browser_family"))
                for item in launched_items
                if item.get("browser_family")
            }
            await _wait_for_launched_extensions_ready(
                expected_families=expected,
                instance_id=None,
                wait_seconds=wait_seconds,
            )
            _expire_superseded_in_memory_instances()
        return None

    # --- Rule 4: Global import_all (top "一键导入扩展 Cookie") ---
    # If >= 1 browser extension is ALREADY connected (e.g., user has Edge open right now),
    # import directly from the open browser(s) WITHOUT launching closed Firefox!
    if connected_list:
        return None

    launch_res = launch_extension_browsers_silently()
    launched_items = [
        item
        for item in (launch_res.get("launched") or [])
        if isinstance(item, dict) and item.get("ok")
    ]
    already_open_items = [
        item
        for item in (launch_res.get("already_open") or [])
        if isinstance(item, dict)
    ]
    if launched_items or already_open_items:
        expected = {
            extension_bridge._normalize_browser_family(item.get("browser_family"))
            for item in (launched_items or already_open_items)
            if item.get("browser_family")
        }
        await _wait_for_launched_extensions_ready(
            expected_families=expected,
            instance_id=None,
            wait_seconds=wait_seconds if launched_items else min(wait_seconds, 6.0),
        )
        _expire_superseded_in_memory_instances()
    return None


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
    """Install Windows Chromium profile discovery, live process check, and isolated auto-wake hooks."""
    global _ORIG_EXT_IS_CONNECTED
    global _ORIG_EXT_GET_CONNECTED_INSTANCES
    global _ORIG_EXT_GET_STATUS
    global _ORIG_EXT_DISCOVER_PROFILES
    global _ORIG_EXT_REQUEST_REFRESH
    global _ORIG_CK_REFRESH_ALL
    global _ORIG_CK_SILENT_LOOP

    from aistudio_api.api.state import runtime_state
    from aistudio_api.application import cookie_keepalive
    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cookie_keepalive,
    )

    if _ORIG_EXT_IS_CONNECTED is None or not getattr(
        extension_bridge.is_connected, "_is_desktop_hook", False
    ):
        _ORIG_EXT_IS_CONNECTED = extension_bridge.is_connected
    if _ORIG_EXT_GET_CONNECTED_INSTANCES is None or not getattr(
        extension_bridge.get_connected_instances, "_is_desktop_hook", False
    ):
        _ORIG_EXT_GET_CONNECTED_INSTANCES = extension_bridge.get_connected_instances
    if _ORIG_EXT_GET_STATUS is None or not getattr(
        extension_bridge.get_status, "_is_desktop_hook", False
    ):
        _ORIG_EXT_GET_STATUS = extension_bridge.get_status
    if _ORIG_EXT_DISCOVER_PROFILES is None or not getattr(
        extension_bridge.discover_extension_profiles, "_is_desktop_hook", False
    ):
        _ORIG_EXT_DISCOVER_PROFILES = extension_bridge.discover_extension_profiles
    if _ORIG_EXT_REQUEST_REFRESH is None or not getattr(
        extension_bridge.request_refresh, "_is_desktop_hook", False
    ):
        _ORIG_EXT_REQUEST_REFRESH = extension_bridge.request_refresh
    if _ORIG_CK_REFRESH_ALL is None or not getattr(
        cookie_keepalive.refresh_all, "_is_desktop_hook", False
    ):
        _ORIG_CK_REFRESH_ALL = cookie_keepalive.refresh_all
    if _ORIG_CK_SILENT_LOOP is None or not getattr(
        cookie_keepalive.silent_browser_keepalive_loop, "_is_desktop_hook", False
    ):
        _ORIG_CK_SILENT_LOOP = cookie_keepalive.silent_browser_keepalive_loop

    orig_is_conn = _ORIG_EXT_IS_CONNECTED
    orig_get_conn = _ORIG_EXT_GET_CONNECTED_INSTANCES
    orig_get_status = _ORIG_EXT_GET_STATUS
    orig_discover = _ORIG_EXT_DISCOVER_PROFILES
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

    def _desktop_discover_extension_profiles() -> list[dict[str, Any]]:
        base_profiles = list(orig_discover())
        return _discover_windows_chromium_profiles_supplement(base_profiles)

    async def _desktop_request_refresh(
        *,
        account_id: str | None = None,
        instance_id: str | None = None,
        profile_key: str | None = None,
        strict_account_binding: bool = False,
        force_tab: bool = False,
        mode: str = "update_only",
        name_prefix: str = "Google Account",
        group: str = "default",
        reason: str = "manual",
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        effective_iid = await ensure_browsers_awake_for_extension(
            profile_key=profile_key,
            instance_id=instance_id,
            account_id=account_id,
            mode=mode,
        )
        _expire_superseded_in_memory_instances()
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
            target_aids = [
                str(acc.id)
                for acc in accounts
                if (acc.id in only_ids if only_ids else getattr(acc, "enabled", True))
                and (force or not getattr(acc, "needs_verification", False))
            ]
            if target_aids:
                await ensure_browsers_awake_for_extension(
                    account_id=target_aids[0] if len(target_aids) == 1 else None,
                    only_account_ids=target_aids,
                    mode="update_only",
                )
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
                    enabled_aids = [
                        str(a.id)
                        for a in accounts
                        if getattr(a, "enabled", True)
                        and not getattr(a, "needs_verification", False)
                    ]
                    if enabled_aids:
                        await ensure_browsers_awake_for_extension(
                            only_account_ids=enabled_aids,
                            mode="update_only",
                        )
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

    for _hook_fn in (
        _desktop_is_connected,
        _desktop_get_connected_instances,
        _desktop_get_status,
        _desktop_discover_extension_profiles,
        _desktop_request_refresh,
        _desktop_refresh_all,
        _desktop_silent_browser_keepalive_loop,
    ):
        setattr(_hook_fn, "_is_desktop_hook", True)

    extension_bridge.is_connected = _desktop_is_connected  # type: ignore[assignment]
    extension_bridge.get_connected_instances = _desktop_get_connected_instances  # type: ignore[assignment]
    extension_bridge.get_status = _desktop_get_status  # type: ignore[assignment]
    extension_bridge.discover_extension_profiles = (  # type: ignore[assignment]
        _desktop_discover_extension_profiles
    )
    extension_bridge.request_refresh = _desktop_request_refresh  # type: ignore[assignment]
    cookie_keepalive.refresh_all = _desktop_refresh_all  # type: ignore[assignment]
    cookie_keepalive.silent_browser_keepalive_loop = (  # type: ignore[assignment]
        _desktop_silent_browser_keepalive_loop
    )


def _register_desktop_routes(app_mod: Any) -> None:
    """Register priority desktop version, silent browser, trigger & instance cleanup routes."""
    from aistudio_api.api import dependencies as deps_mod
    from aistudio_api.infrastructure.browser import extension_bridge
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

    @desktop_router.post(
        "/pool/extension/trigger",
        dependencies=[Depends(deps_mod.require_web_auth)],
    )
    async def desktop_pool_extension_trigger(
        request: Request,
        req: _DesktopExtensionTriggerRequest = Body(
            default_factory=_DesktopExtensionTriggerRequest
        ),
    ) -> dict[str, Any]:
        if req.open_browser:
            if not is_direct_local_request(request):
                raise HTTPException(
                    status_code=403,
                    detail="仅允许在本机（127.0.0.1）控制台拉起宿主机浏览器",
                )
            opened = extension_bridge.launch_enabled_extension_browsers()
            if not opened.get("launched"):
                opened = extension_bridge.open_pg_in_real_browser()
            if extension_bridge.is_connected():
                res = await extension_bridge.request_refresh(
                    account_id=req.account_id,
                    force_tab=False,
                    reason=req.reason,
                    timeout=20.0,
                )
                return {**res, "opened_browser": opened}
            return {
                "ok": True,
                "opened_browser": opened,
                "message": "已在已启用的真实浏览器打开 Google AI Studio PG，请确认已登录并开启同步扩展",
            }
        return await extension_bridge.request_refresh(
            account_id=req.account_id,
            instance_id=req.instance_id,
            profile_key=req.profile_key,
            force_tab=req.force_tab,
            mode=req.mode,
            name_prefix=req.name_prefix,
            group=req.group,
            reason=req.reason,
            timeout=35.0 if req.mode == "import_all" else 25.0,
        )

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

    @desktop_router.post("/api/desktop/extension/open-install-guide")
    async def desktop_open_extension_install_guide(
        request: Request,
    ) -> dict[str, Any]:
        if not is_direct_local_request(request):
            raise HTTPException(
                status_code=403,
                detail="仅限本机控制台打开扩展安装目录",
            )

        browser_raw = "chromium"
        raw_body = await request.body()
        if raw_body and raw_body.strip():
            try:
                payload = json.loads(raw_body)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail="请求体不是合法的 JSON"
                ) from exc
            if isinstance(payload, dict) and payload.get("browser") is not None:
                browser_raw = str(payload.get("browser") or "").strip()

        is_firefox = browser_raw.lower() == "firefox"
        if is_firefox:
            target_dir = (PROJECT_ROOT / "extension-firefox").resolve()
            cand_xpi = target_dir / "aistudio-pg-cookie-sync.xpi"
            cand_manifest = target_dir / "manifest.json"
            highlight_path = (
                cand_xpi
                if cand_xpi.is_file()
                else (cand_manifest if cand_manifest.is_file() else target_dir)
            )
        else:
            target_dir = (PROJECT_ROOT / "extension").resolve()
            cand_xpi = None
            highlight_path = target_dir

        if sys.platform == "win32" and not os.getenv("PYTEST_CURRENT_TEST"):
            with contextlib.suppress(Exception):
                if is_firefox and highlight_path.is_file():
                    subprocess.Popen(["explorer.exe", f"/select,{highlight_path}"])
                elif target_dir.is_dir():
                    subprocess.Popen(["explorer.exe", str(target_dir)])

        return {
            "ok": target_dir.is_dir(),
            "browser": "firefox" if is_firefox else "chromium",
            "directory": str(target_dir),
            "target_path": str(highlight_path),
            "xpi_path": str(cand_xpi)
            if (is_firefox and cand_xpi is not None and cand_xpi.is_file())
            else "",
        }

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


def _ensure_default_lan_listen_host() -> None:
    """Ensure config.yaml & settings listen on 0.0.0.0 (localhost + LAN active together)."""
    if os.getenv("AISTUDIO_HOST") or os.getenv("AISTUDIO_BIND_IP"):
        return
    with contextlib.suppress(Exception):
        from aistudio_api.config import settings
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_server_settings,
            update_configured_server_settings,
        )

        cfg = get_configured_server_settings()
        cur_host = str(cfg.get("host") or "").strip().lower()
        if cur_host in ("127.0.0.1", "localhost", "::1"):
            update_configured_server_settings(host="0.0.0.0")
        settings.host = "0.0.0.0"


def install_desktop_hooks(
    *,
    static_dir_override: Path | None = None,
) -> Any:
    """Install all Windows Desktop in-memory hooks onto the FastAPI application.

    Idempotent and safe to invoke repeatedly from unit tests or runtime startup.
    """
    import aistudio_api.api.app as app_mod

    _install_local_admin_guard(app_mod)
    _install_error_noise_throttle(app_mod)
    _install_extension_and_keepalive_hooks()
    _mount_desktop_static(app_mod, static_dir_override=static_dir_override)
    _register_desktop_routes(app_mod)
    return app_mod.app


def main() -> None:
    if PROJECT_ROOT.is_dir():
        os.chdir(PROJECT_ROOT)
    _ensure_default_lan_listen_host()
    install_desktop_hooks()

    try:
        import main as root_main
    except ImportError:
        from aistudio_api import main as root_main  # type: ignore[no-redef]

    root_main.main()


if __name__ == "__main__":
    main()
