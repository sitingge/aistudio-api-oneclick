"""浏览器扩展桥接与多浏览器/多配置文件管理（替代会触发 Google 安全拦截的 Playwright）。

核心职责：
1. 支持同时连接多个浏览器（Chrome / Edge）及同一浏览器的多个配置文件（Profile 1/2/3...），
   突破单浏览器最多登录 10 个 Google 账号的限制；不同浏览器会话各自归属独立 Cookie 凭证组。
2. 接收扩展采集的 Google PG Cookie：
   - 常规同步与刷新（/pool/extension/sync）严格「只更新号池已有账号」；
   - 一键导入（/pool/extension/import-all）全量探活 u/0..u/N，已有更新、未入池新建。
3. 扫描本机 Chrome / Edge 中已安装本扩展的配置文件，支持 Web 前台开关是否自动启动对应浏览器。
"""

from __future__ import annotations

import asyncio
import configparser
import contextlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aistudio_api.infrastructure.utils.common import atomic_write_json, redact_proxy_url
from aistudio_api.infrastructure.utils.logger import get_logger

if TYPE_CHECKING:
    from aistudio_api.api.state import RuntimeState

logger = get_logger("browser.extension")

EXTENSION_ID = "pofkahaefknkpngnlamncaghpekkdola"
FIREFOX_EXTENSION_ID = "aistudio-pg-cookie-sync@aistudio-api.local"
PG_URL = "https://aistudio.google.com/prompts/new_chat"
_PREFS_FILENAME = "launcher_prefs.json"
_INSTANCES_FILENAME = "browser_instances.json"
_PENDING_RELOAD_FILENAME = "pending_ext_reload.json"
_SERVER_BOOT_ID = f"boot_{uuid.uuid4().hex[:10]}"
_MAX_INSTANCES = 64
_INSTANCE_OFFLINE_TTL_SECONDS = 300.0
_MAX_AUTO_RELOAD_TRACKED = 256
_STORAGE_LOCK = threading.RLock()

_state: dict[str, Any] = {
    "last_seen_at": None,
    "extension_version": None,
    "browser_hint": None,
    "last_sync_at": None,
    "last_sync_result": None,
}
# 按 instance_id 独立追踪每个浏览器/配置文件实例，避免多浏览器抢同一条指令
_instances: dict[str, dict[str, Any]] = {}
_pending_futures: dict[str, asyncio.Future[dict[str, Any]]] = {}
_auto_reload_dispatched: set[tuple[str, str]] = set()
_consent_cache: dict[str, Any] = {
    "path": "",
    "mtime": -1.0,
    "consent": None,
    "declined_instances": set(),
}


def _prefs_path() -> Path:
    from aistudio_api.config import settings

    return Path(settings.data_dir) / _PREFS_FILENAME


def _instances_path() -> Path:
    from aistudio_api.config import settings

    return Path(settings.data_dir) / _INSTANCES_FILENAME


def _pending_reload_path() -> Path:
    from aistudio_api.config import settings

    return Path(settings.data_dir) / _PENDING_RELOAD_FILENAME


def load_launcher_prefs() -> dict[str, Any]:
    """读取启动确认、浏览器偏好、禁用自动拉起列表与浏览器别名。"""
    with _STORAGE_LOCK:
        path = _prefs_path()
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def save_launcher_prefs(prefs: dict[str, Any]) -> dict[str, Any]:
    """保存用户偏好到 data/launcher_prefs.json。"""
    with _STORAGE_LOCK:
        path = _prefs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        current = load_launcher_prefs()
        merged = {**current, **prefs, "extension_id": EXTENSION_ID}
        atomic_write_json(path, merged, mode=0o600)
        _consent_cache["mtime"] = -1.0
        return merged


def _get_cached_consent_state() -> tuple[str | None, set[str]]:
    path = _prefs_path()
    path_key = str(path)
    try:
        mtime = path.stat().st_mtime if path.is_file() else 0.0
    except OSError:
        mtime = 0.0
    if _consent_cache["path"] == path_key and _consent_cache["mtime"] == mtime:
        return _consent_cache["consent"], set(_consent_cache["declined_instances"])
    prefs = load_launcher_prefs()
    consent = str(prefs.get("consent") or "").strip().lower() or None
    declined = {
        str(x).strip()
        for x in (prefs.get("declined_instances") or [])
        if str(x).strip()
    }
    _consent_cache["path"] = path_key
    _consent_cache["mtime"] = mtime
    _consent_cache["consent"] = consent
    _consent_cache["declined_instances"] = declined
    return consent, set(declined)


def _maybe_auto_activate_consent(
    *,
    instance_id: str | None = None,
    version: str | None = None,
    explicit_action: bool = False,
) -> None:
    """当用户未选择或曾选择手动模式，但后来主动安装/接入了浏览器扩展时，自动启用扩展同步模式。"""
    clean_iid = str(instance_id or "").strip()
    if not version and (not clean_iid or clean_iid == "default"):
        return
    consent, declined_instances = _get_cached_consent_state()
    if consent == "accepted":
        return
    # 若已开启「纯 VPS 无人值守直连续期（allow_direct_rotate）」，严禁扩展上线自动翻回扩展模式，防止双端抢轮换风控登出
    try:
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_cookie_keepalive,
        )

        if bool(get_configured_cookie_keepalive().get("allow_direct_rotate", False)):
            return
    except Exception:
        pass
    if (
        consent == "declined"
        and not explicit_action
        and clean_iid
        and clean_iid in declined_instances
    ):
        # 如果用户刚刚在控制台手动点过「切换为手动导入模式」，对当时已经在线的旧实例不立刻翻回；
        # 一旦有新装扩展接入（新 instance_id）或在扩展弹窗主动触发同步/导入，即刻自动激活扩展模式。
        return
    with contextlib.suppress(Exception):
        save_launcher_prefs({"consent": "accepted", "declined_instances": []})
        logger.info(
            "检测到浏览器扩展主动接入（instance=%s, version=%s），已自动启用扩展同步模式",
            clean_iid or "default",
            version or "unknown",
        )


def set_extension_consent(consent: str) -> dict[str, Any]:
    """在控制台手动切换「扩展同步模式 (accepted)」与「手动导入模式 (declined)」。"""
    norm = str(consent or "").strip().lower()
    if norm not in ("accepted", "declined"):
        raise ValueError("consent 仅支持 accepted 或 declined")
    if norm == "declined":
        online_ids = [
            str(item.get("instance_id") or "").strip()
            for item in get_connected_instances()
            if str(item.get("instance_id") or "").strip()
        ]
        save_launcher_prefs({"consent": "declined", "declined_instances": online_ids})
        logger.info(
            "已切换为手动导入模式（declined，记录当前 %d 个在线实例不自动翻回）",
            len(online_ids),
        )
    else:
        save_launcher_prefs({"consent": "accepted", "declined_instances": []})
        logger.info("已手动开启扩展同步模式（accepted）")
    return get_status()


def _load_instance_records() -> dict[str, dict[str, Any]]:
    with _STORAGE_LOCK:
        path = _instances_path()
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def _save_instance_records(records: dict[str, dict[str, Any]]) -> None:
    with _STORAGE_LOCK:
        path = _instances_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, records, mode=0o600)


def _record_instance_binding(
    *,
    instance_id: str | None,
    browser_hint: str | None,
    browser_label: str | None,
    cookie_ids: set[str],
    account_ids: list[str],
    anchor: str,
) -> None:
    iid = (instance_id or "default").strip() or "default"
    with _STORAGE_LOCK:
        records = _load_instance_records()
        cur = dict(records.get(iid) or {})
        prev_cids = set(cur.get("cookie_ids") or [])
        prev_aids = set(cur.get("account_ids") or [])
        prev_anchors = set(cur.get("anchors") or [])
        if cookie_ids:
            prev_cids.update(c for c in cookie_ids if c)
        if account_ids:
            prev_aids.update(a for a in account_ids if a)
        if anchor:
            prev_anchors.add(anchor)
        cur.update(
            {
                "instance_id": iid,
                "browser_hint": browser_hint or cur.get("browser_hint") or "edge",
                "browser_label": browser_label or cur.get("browser_label") or "浏览器",
                "cookie_ids": sorted(prev_cids),
                "account_ids": sorted(prev_aids),
                "anchors": sorted(prev_anchors),
                "last_sync_at": time.time(),
            }
        )
        records[iid] = cur
        # 新版独立浏览器实例上线后，从历史遗留的 "default" 占位记录中清理已归属的账号与凭据组
        if iid != "default" and isinstance(records.get("default"), dict):
            legacy = records["default"]
            rem_cids = [
                c for c in (legacy.get("cookie_ids") or []) if c not in prev_cids
            ]
            rem_aids = [
                a for a in (legacy.get("account_ids") or []) if a not in prev_aids
            ]
            rem_ancs = [
                x for x in (legacy.get("anchors") or []) if x not in prev_anchors
            ]
            if rem_cids or rem_aids:
                legacy["cookie_ids"] = rem_cids
                legacy["account_ids"] = rem_aids
                legacy["anchors"] = rem_ancs
            else:
                records.pop("default", None)
        with contextlib.suppress(Exception):
            _save_instance_records(records)


def _prune_instances_if_needed(*, exclude_iid: str | None = None) -> None:
    """淘汰超时离线实例并在超容量时驱逐最久未见的实例，防止 _instances 无界增长。"""
    now = time.time()
    stale_keys = [
        k
        for k, v in _instances.items()
        if k != exclude_iid
        and isinstance(v.get("last_seen_at"), (int, float))
        and (now - float(v["last_seen_at"])) > _INSTANCE_OFFLINE_TTL_SECONDS
    ]
    for k in stale_keys:
        _instances.pop(k, None)

    while len(_instances) >= _MAX_INSTANCES:
        evict_key = min(
            (k for k in _instances if k != exclude_iid),
            key=lambda k: float(_instances[k].get("last_seen_at") or 0.0),
            default=None,
        )
        if evict_key is None:
            break
        _instances.pop(evict_key, None)


def _ensure_instance(
    instance_id: str | None = None,
    *,
    version: str | None = None,
    browser_hint: str | None = None,
    browser_label: str | None = None,
    is_local: bool | None = None,
) -> dict[str, Any]:
    iid = (instance_id or "default").strip() or "default"
    inst = _instances.get(iid)
    if inst is None:
        _prune_instances_if_needed(exclude_iid=iid)
        inst = {
            "instance_id": iid,
            "last_seen_at": None,
            "extension_version": None,
            "browser_hint": None,
            "browser_label": None,
            "is_local": False,
            "pending_command": None,
            "pending_commands": deque(maxlen=32),
            "pending_reload": None,
            "config_updated": False,
            "wait_event": asyncio.Event(),
        }
        _instances[iid] = inst
    inst["last_seen_at"] = time.time()
    if version:
        inst["extension_version"] = version
    if browser_hint:
        inst["browser_hint"] = browser_hint
    if browser_label:
        inst["browser_label"] = browser_label
    if is_local is not None:
        inst["is_local"] = bool(is_local)
    return inst


def mark_extension_seen(
    *,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
    is_local: bool | None = None,
    explicit_action: bool = False,
) -> None:
    _state["last_seen_at"] = time.time()
    if version:
        _state["extension_version"] = version
    if browser_hint:
        _state["browser_hint"] = browser_hint
    _ensure_instance(
        instance_id,
        version=version,
        browser_hint=browser_hint,
        browser_label=browser_label,
        is_local=is_local,
    )
    _maybe_auto_activate_consent(
        instance_id=instance_id,
        version=version,
        explicit_action=explicit_action,
    )


def notify_config_changed() -> None:
    """通知所有在线扩展实例立即按新推送间隔重建定时器。"""
    for inst in _instances.values():
        inst["config_updated"] = True
        ev = inst.get("wait_event")
        if isinstance(ev, asyncio.Event):
            ev.set()


def mark_pending_post_update_reload() -> dict[str, Any]:
    """在线更新包含扩展变更时落盘标记，重启后旧版扩展首次连接时自动触发一次热重载。"""
    bundled = get_bundled_extension_versions()
    now = time.time()
    payload = {
        "created_at": now,
        "expires_at": now + 1800.0,
        "versions": bundled,
        "reloaded": [],
    }
    with _STORAGE_LOCK:
        _auto_reload_dispatched.clear()
        path = _pending_reload_path()
        with contextlib.suppress(Exception):
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(path, payload, mode=0o600)
    return payload


def _maybe_pop_post_update_reload(inst: dict[str, Any]) -> dict[str, Any] | None:
    """检查更新后自动刷新标记：对每个 (instance_id, target_version) 最多下发一次，严防死循环。"""
    with _STORAGE_LOCK:
        path = _pending_reload_path()
        if not path.is_file():
            return None
        consent, _ = _get_cached_consent_state()
        if consent != "accepted":
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        now = time.time()
        expires_at = float(data.get("expires_at") or 0.0)
        if now > expires_at:
            with contextlib.suppress(OSError):
                path.unlink()
            return None

        raw_versions = data.get("versions")
        versions: dict[str, Any] = (
            raw_versions if isinstance(raw_versions, dict) else {}
        )
        hint = str(inst.get("browser_hint") or "").strip().lower()
        expected_ver = str(
            (versions.get("firefox") if hint == "firefox" else versions.get("chromium"))
            or ""
        ).strip()
        installed_ver = str(inst.get("extension_version") or "").strip()
        iid = str(inst.get("instance_id") or "default").strip() or "default"
        if not expected_ver or not installed_ver or installed_ver == expected_ver:
            return None

        pair = (iid, expected_ver)
        token = f"{iid}:{expected_ver}"
        reloaded_list = [str(x) for x in (data.get("reloaded") or []) if x]
        if pair in _auto_reload_dispatched or token in reloaded_list:
            return None

        if len(_auto_reload_dispatched) >= _MAX_AUTO_RELOAD_TRACKED:
            _auto_reload_dispatched.clear()
        _auto_reload_dispatched.add(pair)
        reloaded_list.append(token)
        data["reloaded"] = reloaded_list[-64:]
        with contextlib.suppress(Exception):
            atomic_write_json(path, data, mode=0o600)

    logger.info(
        "检测到更新后旧版扩展接入（%s / %s: v%s -> v%s），已自动下发一次热重载指令",
        inst.get("browser_label") or hint or "browser",
        iid,
        installed_ver,
        expected_ver,
    )
    return {
        "refresh_requested": False,
        "config_updated": False,
        "reload_extension": True,
        "target_version": expected_ver,
        "force": False,
        "reason": "post_update_auto_reload",
    }


def request_extension_reload(
    *,
    instance_id: str | None = None,
    only_mismatched: bool = True,
) -> dict[str, Any]:
    """向在线的（默认仅版本不一致的）浏览器扩展下发一键热重载指令。"""
    now = time.time()
    bundled = get_bundled_extension_versions()
    targets: list[dict[str, Any]] = []
    legacy_targets: list[dict[str, Any]] = []
    for iid, inst in _instances.items():
        ts = inst.get("last_seen_at")
        if not (isinstance(ts, (int, float)) and (now - float(ts)) <= 90.0):
            continue
        if instance_id and iid != instance_id:
            continue
        hint = str(inst.get("browser_hint") or "").strip().lower()
        expected_ver = bundled["firefox"] if hint == "firefox" else bundled["chromium"]
        installed_ver = str(inst.get("extension_version") or "").strip() or None
        if only_mismatched and expected_ver and installed_ver == expected_ver:
            continue
        supports_auto = _version_supports_auto_reload(installed_ver)
        ff_mode: str | None = None
        ff_profile: str | None = None
        if hint == "firefox":
            ff_mode, ff_profile = _detect_firefox_install_mode(iid)
        can_restart = (not supports_auto) and (
            hint in ("edge", "chrome", "chromium")
            or (hint == "firefox" and ff_mode == "permanent")
        )
        item_info = {
            "instance_id": iid,
            "browser_hint": hint or "chrome",
            "browser_label": inst.get("browser_label") or hint or "浏览器",
            "installed_version": installed_ver,
            "expected_version": expected_ver,
            "supports_auto_reload": supports_auto,
            "can_restart_browser": can_restart,
            "firefox_install_mode": ff_mode,
            "profile_dir": ff_profile,
        }
        if supports_auto:
            inst["pending_reload"] = {
                "reload_extension": True,
                "target_version": expected_ver,
                "force": True,
                "reason": "manual_reload",
                "expires_at": now + 30.0,
            }
            ev = inst.get("wait_event")
            if isinstance(ev, asyncio.Event):
                ev.set()
            targets.append(item_info)
        else:
            legacy_targets.append(item_info)
    logger.info(
        "扩展一键热重载分发完成: 支持热重载=%d, 旧版(<=2.3.4)=%d",
        len(targets),
        len(legacy_targets),
    )
    if targets and not legacy_targets:
        msg = f"已向 {len(targets)} 个浏览器扩展发送自动重载指令，请等待 2~3 秒"
    elif targets and legacy_targets:
        msg = f"已向 {len(targets)} 个新版扩展发送热重载指令；另有 {len(legacy_targets)} 个旧版扩展（v2.3.4 及以下）需安全重启浏览器或手动点一次重新加载"
    elif legacy_targets:
        msg = f"检测到 {len(legacy_targets)} 个旧版扩展（v2.3.4 及以下），请点击「安全重启浏览器升级（保留标签页）」或在扩展管理页手动点一次「重新加载」升级到最新版"
    else:
        msg = "当前没有需要重载的在线扩展实例"
    return {
        "ok": True,
        "dispatched_count": len(targets),
        "legacy_count": len(legacy_targets),
        "targets": targets,
        "legacy_targets": legacy_targets,
        "message": msg,
    }


def _find_firefox_permanent_install_targets(
    profile_dir: str | None = None,
) -> list[tuple[str, Path, Path, str]]:
    """查找本机 Firefox 配置文件中永久安装的本扩展位置（.xpi 或解压目录）。"""
    safe_prof = None
    if profile_dir:
        try:
            safe_prof = _validate_safe_profile_dir(profile_dir)
        except ValueError:
            safe_prof = None
    targets: list[tuple[str, Path, Path, str]] = []
    for prof_name, prof_path in _iter_firefox_profiles():
        if safe_prof and prof_name != safe_prof and prof_path.name != safe_prof:
            continue
        xpi_path = prof_path / "extensions" / f"{FIREFOX_EXTENSION_ID}.xpi"
        dir_path = prof_path / "extensions" / FIREFOX_EXTENSION_ID
        if xpi_path.is_file():
            targets.append((prof_name, prof_path, xpi_path, "xpi"))
        elif dir_path.is_dir():
            targets.append((prof_name, prof_path, dir_path, "dir"))
    return targets


def _detect_firefox_install_mode(
    instance_id: str | None = None,
) -> tuple[str, str | None]:
    """区分 Firefox 扩展是永久安装（permanent）还是标准版临时载入（temporary）。"""
    targets = _find_firefox_permanent_install_targets()
    if not targets:
        return "temporary", None
    iid = str(instance_id or "").strip()
    if iid and iid != "default":
        for prof_name, prof_path, _, _ in targets:
            if iid in _read_firefox_profile_instance_ids(prof_path):
                return "permanent", prof_name
    return "permanent", targets[0][0]


def _sync_firefox_permanent_extension_files(
    targets: list[tuple[str, Path, Path, str]],
) -> int:
    """将随包最新 extension-firefox XPI / 源码原子同步到 Firefox 永久安装目录。"""
    import zipfile

    root = _resolve_project_root()
    src_dir = root / "extension-firefox"
    src_xpi = src_dir / "aistudio-pg-cookie-sync.xpi"
    updated = 0
    for _, _, dst_path, kind in targets:
        if kind == "xpi":
            if not src_xpi.is_file():
                raise FileNotFoundError(f"缺少随包 Firefox XPI：{src_xpi}")
            # 先验证源 XPI 完整可读，再原子替换，避免写入残缺包
            with zipfile.ZipFile(src_xpi, "r") as zf:
                zf.read("manifest.json")
            tmp_path = dst_path.with_name(
                f".{dst_path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
            )
            try:
                shutil.copy2(src_xpi, tmp_path)
                tmp_path.replace(dst_path)
            except Exception:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
                raise
            updated += 1
        elif kind == "dir":
            if not (src_dir / "manifest.json").is_file():
                raise FileNotFoundError(f"缺少随包 Firefox 扩展源码：{src_dir}")
            for rel in (
                "manifest.json",
                "background.js",
                "popup.html",
                "popup.js",
                "icons/icon16.png",
                "icons/icon48.png",
                "icons/icon128.png",
            ):
                s = src_dir / rel
                if s.is_file():
                    d = dst_path / rel
                    d.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(s, d)
            stale_bridge = dst_path / "content_bridge.js"
            if stale_bridge.is_file():
                with contextlib.suppress(OSError):
                    stale_bridge.unlink()
            updated += 1
    return updated


def open_firefox_debug_page(profile_dir: str | None = None) -> dict[str, Any]:
    """在本机 Firefox 中打开 about:debugging#/runtime/this-firefox 方便标准版火狐用户点「重新载入」。"""
    try:
        safe_profile = _validate_safe_profile_dir(profile_dir)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    exe, family = find_real_browser_executable("firefox", strict=True)
    if not exe or family != "firefox":
        return {
            "ok": False,
            "error": "未在本机找到 Mozilla Firefox 可执行文件，请手动打开 about:debugging#/runtime/this-firefox",
        }
    debug_url = "about:debugging#/runtime/this-firefox"
    args = [exe]
    if safe_profile:
        args.extend(["-P", safe_profile])
    args.extend(["-new-tab", debug_url])
    try:
        subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        return {"ok": False, "error": f"打开 Firefox 调试页失败：{exc}"}
    manifest_path = str(
        (_resolve_project_root() / "extension-firefox" / "manifest.json").resolve()
    )
    return {
        "ok": True,
        "browser_exe": exe,
        "url": debug_url,
        "manifest_path": manifest_path,
        "message": "已在 Firefox 打开扩展调试页，请点击「AI Studio PG · Cookie 同步」旁的「重新载入」完成升级",
    }


def restart_browser_for_legacy_extension(
    *,
    browser_hint: str,
    profile_dir: str | None = None,
) -> dict[str, Any]:
    """为 v2.3.4 及以下旧版 Chrome / Edge / Firefox（永久安装版）执行温和重启以加载最新扩展。

    安全设计：
    1. 绝不使用强制强杀（避免丢标签页与损坏配置文件），仅发温和关闭信号（CloseMainWindow / SIGTERM / AppleScript quit）；
    2. Chrome / Edge 重启时附带 --restore-last-session 自动恢复上次全部标签页；
    3. Firefox 永久安装版在浏览器干净退出后自动将随包最新 XPI 原子覆盖到 Profile extensions 目录再重开；
       标准版 Firefox 临时载入的扩展重启后会卸载，故明确提示改用调试页一键重载。
    """
    hint = str(browser_hint or "").strip().lower()
    if hint not in ("edge", "chrome", "chromium", "firefox"):
        return {"ok": False, "error": f"暂不支持自动重启浏览器类型：{hint or '未知'}"}

    try:
        safe_profile = _validate_safe_profile_dir(profile_dir)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    ff_targets: list[tuple[str, Path, Path, str]] = []
    if hint == "firefox":
        ff_targets = _find_firefox_permanent_install_targets(safe_profile)
        if not ff_targets:
            return {
                "ok": False,
                "firefox_temporary": True,
                "error": (
                    "检测到当前 Firefox 为标准版「临时载入」模式，重启浏览器会卸载临时扩展。"
                    "请点击「打开火狐调试页」，在 about:debugging#/runtime/this-firefox 点一次「重新载入」升级，"
                    "之后即可支持免重启一键热重载。"
                ),
            }

    exe_pref = (
        "firefox" if hint == "firefox" else ("edge" if hint == "edge" else "chrome")
    )
    exe, family = find_real_browser_executable(exe_pref, strict=True)
    if not exe or family != exe_pref:
        return {"ok": False, "error": f"未在本机找到 {hint} 浏览器可执行文件"}

    proc_name = (
        "firefox"
        if family == "firefox"
        else ("msedge" if family == "edge" else "chrome")
    )
    exited_cleanly = False

    try:
        if sys.platform == "win32":
            # 温和关闭所有主窗口，绝不强杀（确保 Session Restore 保存全部已打开标签页）
            ps_script = (
                f"$procs = Get-Process -Name '{proc_name}' -ErrorAction SilentlyContinue; "
                "if (-not $procs) { exit 0 }; "
                "$procs | ForEach-Object { if ($_.MainWindowHandle -ne 0) { [void]$_.CloseMainWindow() } }; "
                "for ($i = 0; $i -lt 30; $i++) { "
                f"  if (-not (Get-Process -Name '{proc_name}' -ErrorAction SilentlyContinue)) {{ exit 0 }}; "
                "  Start-Sleep -Milliseconds 200 "
                "}; "
                "exit 2"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=12,
            )
            exited_cleanly = res.returncode == 0
        elif sys.platform == "darwin":
            if hint == "firefox":
                mac_apps = ["Firefox", "Firefox Developer Edition", "Firefox Nightly"]
                for app_name in mac_apps:
                    subprocess.run(
                        ["osascript", "-e", f'tell application "{app_name}" to quit'],
                        capture_output=True,
                        timeout=6,
                    )
                for _ in range(25):
                    chk = subprocess.run(
                        ["pgrep", "-x", "firefox"], capture_output=True
                    )
                    if chk.returncode != 0:
                        exited_cleanly = True
                        break
                    time.sleep(0.2)
            else:
                app_name = "Microsoft Edge" if hint == "edge" else "Google Chrome"
                subprocess.run(
                    ["osascript", "-e", f'tell application "{app_name}" to quit'],
                    capture_output=True,
                    timeout=8,
                )
                for _ in range(25):
                    chk = subprocess.run(["pgrep", "-x", app_name], capture_output=True)
                    if chk.returncode != 0:
                        exited_cleanly = True
                        break
                    time.sleep(0.2)
        else:
            linux_bin = Path(exe).name
            subprocess.run(
                ["pkill", "-TERM", "-x", linux_bin], capture_output=True, timeout=5
            )
            for _ in range(25):
                chk = subprocess.run(["pgrep", "-x", linux_bin], capture_output=True)
                if chk.returncode != 0:
                    exited_cleanly = True
                    break
                time.sleep(0.2)
    except Exception as exc:
        return {"ok": False, "error": f"温和关闭浏览器时出错：{exc}"}

    if not exited_cleanly:
        return {
            "ok": False,
            "still_running": True,
            "error": (
                "浏览器未在 6 秒内完全退出（可能有未保存表单弹窗或开启了后台驻留模式）。"
                "已放弃强杀以保护您的标签页，请手动关闭重开浏览器，或在扩展页点一次「重新加载」。"
            ),
        }

    # Firefox 永久安装版：浏览器干净退出释放文件锁后，先原子覆盖更新 Profile 内的 .xpi / 扩展目录
    updated_ff_count = 0
    if hint == "firefox" and ff_targets:
        try:
            updated_ff_count = _sync_firefox_permanent_extension_files(ff_targets)
        except Exception as exc:
            return {
                "ok": False,
                "error": f"Firefox 已关闭，但更新本地 XPI 扩展包失败：{exc}",
            }

    # 重新拉起浏览器并恢复上次全部标签页，此时浏览器会从磁盘全新加载最新扩展
    if family == "firefox":
        launch_args = [exe]
        if safe_profile:
            launch_args.extend(["-P", safe_profile])
    else:
        launch_args = [exe, "--restore-last-session"]
        if safe_profile:
            launch_args.append(f"--profile-directory={safe_profile}")
    try:
        subprocess.Popen(
            launch_args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        return {"ok": False, "error": f"浏览器已关闭，但重新拉起失败：{exc}"}

    logger.info(
        "已为旧版扩展执行浏览器温和重启升级: browser=%s, profile=%s, ff_xpi_updated=%d",
        hint,
        safe_profile or "default",
        updated_ff_count,
    )
    if hint == "firefox":
        browser_cn = "Mozilla Firefox"
        msg = f"已更新 Firefox 本地 XPI 扩展包（{updated_ff_count} 处）并安全重启 Mozilla Firefox，等待扩展回连..."
    else:
        browser_cn = "Microsoft Edge" if hint == "edge" else "Google Chrome"
        msg = f"已安全重启 {browser_cn}（已恢复上次标签页），等待扩展回连..."
    return {
        "ok": True,
        "browser_hint": hint,
        "profile_dir": safe_profile,
        "ff_xpi_updated": updated_ff_count,
        "message": msg,
    }


def is_connected(*, max_age_seconds: float = 90.0) -> bool:
    now = time.time()
    for inst in _instances.values():
        ts = inst.get("last_seen_at")
        if isinstance(ts, (int, float)) and (now - float(ts)) <= max_age_seconds:
            return True
    last_seen = _state.get("last_seen_at")
    if isinstance(last_seen, (int, float)):
        return (now - float(last_seen)) <= max_age_seconds
    return False


def get_connected_instances(*, max_age_seconds: float = 90.0) -> list[dict[str, Any]]:
    now = time.time()
    rows: list[dict[str, Any]] = []
    for iid, inst in _instances.items():
        ts = inst.get("last_seen_at")
        if isinstance(ts, (int, float)) and (now - float(ts)) <= max_age_seconds:
            rows.append(
                {
                    "instance_id": iid,
                    "browser_hint": inst.get("browser_hint"),
                    "browser_label": inst.get("browser_label"),
                    "extension_version": inst.get("extension_version"),
                    "last_seen_age_seconds": round(now - float(ts), 1),
                }
            )
    return rows


_BUNDLED_EXT_VER_CACHE: dict[str, tuple[float, str | None]] = {}


def _resolve_project_root() -> Path:
    candidates = [
        Path(__file__).resolve().parents[4],
        Path.cwd(),
    ]
    for root in candidates:
        if (root / "extension" / "manifest.json").is_file() or (
            root / "extension-firefox" / "manifest.json"
        ).is_file():
            return root
    return candidates[0]


def _read_manifest_version(manifest_path: Path) -> str | None:
    key = str(manifest_path)
    try:
        mtime = manifest_path.stat().st_mtime
    except OSError:
        _BUNDLED_EXT_VER_CACHE.pop(key, None)
        return None
    cached = _BUNDLED_EXT_VER_CACHE.get(key)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    ver: str | None = None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            raw = str(data.get("version") or "").strip()
            if raw:
                ver = raw
    except Exception:
        ver = None
    _BUNDLED_EXT_VER_CACHE[key] = (mtime, ver)
    return ver


def get_bundled_extension_versions() -> dict[str, str | None]:
    """读取当前程序随包 extension / extension-firefox 的 manifest 版本号。"""
    root = _resolve_project_root()
    chromium_ver = _read_manifest_version(root / "extension" / "manifest.json")
    firefox_ver = _read_manifest_version(root / "extension-firefox" / "manifest.json")
    return {
        "chromium": chromium_ver,
        "firefox": firefox_ver or chromium_ver,
    }


def _extensions_manage_url(browser_hint: str | None) -> str:
    hint = (browser_hint or "").strip().lower()
    if hint == "firefox":
        return "about:debugging#/runtime/this-firefox"
    if hint == "edge":
        return "edge://extensions"
    return "chrome://extensions"


def _parse_ext_version_tuple(ver: str | None) -> tuple[int, ...]:
    raw = str(ver or "").strip().lstrip("vV")
    if not raw:
        return ()
    parts: list[int] = []
    for seg in raw.split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def _version_supports_auto_reload(ver: str | None) -> bool:
    """v2.3.5 及以上内置 reload_extension 监听，支持免重启一键热重载；v2.3.4 及以下为旧版内核。"""
    parsed = _parse_ext_version_tuple(ver)
    if not parsed:
        return False
    padded = parsed + (0,) * max(0, 3 - len(parsed))
    return padded[:3] >= (2, 3, 5)


def get_account_extension_bindings(
    accounts: list[Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """查询每个账号是否绑定了本机浏览器扩展（区分扩展同步账号 vs 外部手动导入账号）。"""
    records = _load_instance_records()
    profiles = discover_extension_profiles()
    iid_to_label: dict[str, str] = {}
    for prof in profiles:
        disp = str(prof.get("display_name") or prof.get("browser_name") or "").strip()
        for pid in prof.get("instance_ids") or []:
            if pid and disp:
                iid_to_label[str(pid)] = disp

    account_map: dict[str, dict[str, Any]] = {}
    cookie_map: dict[str, dict[str, Any]] = {}
    # 优先匹配独立 instance_id，再兜底 legacy "default"
    for iid, rec in sorted(records.items(), key=lambda kv: kv[0] == "default"):
        if not isinstance(rec, dict):
            continue
        label = iid_to_label.get(iid) or str(
            rec.get("browser_label") or rec.get("browser_hint") or "浏览器扩展"
        )
        info = {
            "extension_bound": True,
            "bound_browser_label": label,
            "bound_instance_id": iid,
        }
        for aid in rec.get("account_ids") or []:
            if aid:
                account_map.setdefault(str(aid), info)
        for cid in rec.get("cookie_ids") or []:
            if cid:
                cookie_map.setdefault(str(cid), info)

    result: dict[str, dict[str, Any]] = {}
    for acc in accounts or []:
        aid = str(getattr(acc, "id", "") or "")
        if not aid:
            continue
        cid = str(getattr(acc, "cookie_id", "") or "")
        matched = account_map.get(aid) or (cookie_map.get(cid) if cid else None)
        if matched:
            result[aid] = dict(matched)
        else:
            result[aid] = {
                "extension_bound": False,
                "bound_browser_label": None,
                "bound_instance_id": None,
            }
    return result


def get_status() -> dict[str, Any]:
    prefs = load_launcher_prefs()
    consent = str(prefs.get("consent") or "").strip().lower() or None
    extension_enabled_by_consent = consent == "accepted"
    last_seen = _state.get("last_seen_at")
    connected_list = get_connected_instances()
    bundled = get_bundled_extension_versions()
    connected_flag = is_connected()

    mismatched_instances: list[dict[str, Any]] = []
    enriched_connected: list[dict[str, Any]] = []
    for item in connected_list:
        hint = str(item.get("browser_hint") or "").strip().lower()
        expected_ver = bundled["firefox"] if hint == "firefox" else bundled["chromium"]
        installed_ver = str(item.get("extension_version") or "").strip() or None
        is_mismatch = bool(
            extension_enabled_by_consent
            and expected_ver
            and installed_ver != expected_ver
        )
        enriched = {
            **item,
            "expected_version": expected_ver,
            "version_mismatch": is_mismatch,
        }
        enriched_connected.append(enriched)
        if is_mismatch:
            supports_auto = _version_supports_auto_reload(installed_ver)
            ff_mode: str | None = None
            ff_profile: str | None = None
            if hint == "firefox":
                ff_mode, ff_profile = _detect_firefox_install_mode(
                    item.get("instance_id")
                )
            can_restart = (not supports_auto) and (
                hint in ("edge", "chrome", "chromium")
                or (hint == "firefox" and ff_mode == "permanent")
            )
            mismatched_instances.append(
                {
                    "instance_id": item.get("instance_id") or "default",
                    "browser_hint": hint or "chrome",
                    "browser_label": item.get("browser_label")
                    or ("Mozilla Firefox" if hint == "firefox" else "浏览器"),
                    "installed_version": installed_ver,
                    "expected_version": expected_ver,
                    "extensions_page_url": _extensions_manage_url(hint),
                    "extension_dir": "extension-firefox"
                    if hint == "firefox"
                    else "extension",
                    "supports_auto_reload": supports_auto,
                    "can_restart_browser": can_restart,
                    "firefox_install_mode": ff_mode,
                    "profile_dir": ff_profile,
                }
            )

    if extension_enabled_by_consent and not enriched_connected and connected_flag:
        hint = str(_state.get("browser_hint") or "").strip().lower()
        expected_ver = bundled["firefox"] if hint == "firefox" else bundled["chromium"]
        installed_ver = str(_state.get("extension_version") or "").strip() or None
        if expected_ver and installed_ver != expected_ver:
            supports_auto = _version_supports_auto_reload(installed_ver)
            ff_mode = None
            ff_profile = None
            if hint == "firefox":
                ff_mode, ff_profile = _detect_firefox_install_mode("default")
            can_restart = (not supports_auto) and (
                hint in ("edge", "chrome", "chromium")
                or (hint == "firefox" and ff_mode == "permanent")
            )
            mismatched_instances.append(
                {
                    "instance_id": "default",
                    "browser_hint": hint or "chrome",
                    "browser_label": "Mozilla Firefox"
                    if hint == "firefox"
                    else "浏览器",
                    "installed_version": installed_ver,
                    "expected_version": expected_ver,
                    "extensions_page_url": _extensions_manage_url(hint),
                    "extension_dir": "extension-firefox"
                    if hint == "firefox"
                    else "extension",
                    "supports_auto_reload": supports_auto,
                    "can_restart_browser": can_restart,
                    "firefox_install_mode": ff_mode,
                    "profile_dir": ff_profile,
                }
            )

    return {
        "connected": connected_flag,
        "connected_count": len(enriched_connected),
        "connected_instances": enriched_connected,
        "last_seen_at": last_seen,
        "last_seen_age_seconds": (
            round(time.time() - float(last_seen), 1)
            if isinstance(last_seen, (int, float))
            else None
        ),
        "extension_id": EXTENSION_ID,
        "firefox_extension_id": FIREFOX_EXTENSION_ID,
        "extension_version": _state.get("extension_version"),
        "bundled_extension_version": bundled["chromium"],
        "bundled_firefox_extension_version": bundled["firefox"],
        "version_mismatch": bool(mismatched_instances),
        "mismatched_instances": mismatched_instances,
        "server_boot_id": _SERVER_BOOT_ID,
        "browser_hint": _state.get("browser_hint"),
        "last_sync_at": _state.get("last_sync_at"),
        "last_sync_result": _state.get("last_sync_result"),
        "consent": prefs.get("consent"),
        "preferred_browser": prefs.get("browser"),
        "pg_url": PG_URL,
    }


async def wait_for_command(
    *,
    timeout: float = 25.0,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
    is_local: bool = False,
) -> dict[str, Any]:
    """扩展后台长轮询接口：按 instance_id 分发密码同步/热重载/刷新/配置更新指令。"""
    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
        is_local=is_local,
    )
    inst = _ensure_instance(
        instance_id,
        version=version,
        browser_hint=browser_hint,
        browser_label=browser_label,
        is_local=is_local,
    )

    def _pop_payload() -> dict[str, Any] | None:
        now_ts = time.time()
        # 最高优先级 1：用户在弹窗主动点击「一键自动刷新扩展」下发的热重载指令
        reload_cmd = inst.get("pending_reload")
        if isinstance(reload_cmd, dict):
            inst["pending_reload"] = None
            exp = float(reload_cmd.get("expires_at") or 0.0)
            if exp <= 0.0 or now_ts <= exp:
                return {
                    "refresh_requested": False,
                    "config_updated": False,
                    "reload_extension": True,
                    "target_version": reload_cmd.get("target_version"),
                    "force": bool(reload_cmd.get("force", True)),
                    "reason": str(reload_cmd.get("reason") or "manual_reload"),
                }

        # 优先级 3：主程序在线更新完成后，旧版扩展首次连回时自动触发一次热重载
        auto_reload = _maybe_pop_post_update_reload(inst)
        if auto_reload is not None:
            return auto_reload

        cfg_flag = bool(inst.get("config_updated"))
        queue = inst.get("pending_commands")
        pending: dict[str, Any] | None = None
        if isinstance(queue, deque) and queue:
            while queue:
                cand = queue.popleft()
                if not isinstance(cand, dict):
                    continue
                exp = cand.get("expires_at")
                if isinstance(exp, (int, float)) and now_ts > float(exp):
                    continue
                rid = cand.get("request_id")
                if cand.get("_tracked_future") and (
                    not isinstance(rid, str) or rid not in _pending_futures
                ):
                    # 发起方已超时或取消，跳过作废指令，避免浏览器重连后白开标签页
                    continue
                pending = {k: v for k, v in cand.items() if not k.startswith("_")}
                break
            inst["pending_command"] = queue[0] if queue else None
        elif isinstance(inst.get("pending_command"), dict):
            cand = inst["pending_command"]
            inst["pending_command"] = None
            exp = cand.get("expires_at")
            rid = cand.get("request_id")
            if not (isinstance(exp, (int, float)) and now_ts > float(exp)) and not (
                cand.get("_tracked_future")
                and (not isinstance(rid, str) or rid not in _pending_futures)
            ):
                pending = {k: v for k, v in cand.items() if not k.startswith("_")}
        if isinstance(pending, dict):
            inst["config_updated"] = False
            return {"refresh_requested": True, "config_updated": cfg_flag, **pending}
        if cfg_flag:
            inst["config_updated"] = False
            return {"refresh_requested": False, "config_updated": True}
        return None

    immediate = _pop_payload()
    if immediate is not None:
        return immediate

    ev: asyncio.Event = inst["wait_event"]
    ev.clear()
    clamped = max(1.0, min(55.0, float(timeout)))
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(ev.wait(), timeout=clamped)

    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
        is_local=is_local,
    )
    woken = _pop_payload()
    if woken is not None:
        return woken
    return {"refresh_requested": False, "config_updated": False}


def _resolve_pending(request_id: str | None, result: dict[str, Any]) -> None:
    # 严格按 request_id 精确配对，绝不允许乙浏览器的同步结果误判为甲号的刷新成功。
    if request_id and request_id in _pending_futures:
        fut = _pending_futures.pop(request_id, None)
        if fut is not None and not fut.done():
            fut.set_result(result)


def report_from_extension(
    *,
    request_id: str | None = None,
    ok: bool = False,
    logged_in: bool = False,
    message: str | None = None,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
) -> dict[str, Any]:
    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
    )
    payload = {
        "ok": ok,
        "via": "extension",
        "needs_login": not logged_in,
        "logged_in": logged_in,
        "error": message
        or ("当前浏览器未登录 Google AI Studio" if not logged_in else None),
        "updated_count": 0,
    }
    _state["last_sync_at"] = time.time()
    _state["last_sync_result"] = payload
    _resolve_pending(request_id, payload)
    return payload


async def sync_pool_cookies_only(
    cookies_payload: object,
    *,
    runtime_state: RuntimeState,
    reason: str = "extension",
    request_id: str | None = None,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
    emails_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    """将浏览器扩展推来的 Cookie 仅用于更新账号池中已有的账号（绝不自动新建账号）。"""
    from aistudio_api.application import cookie_keepalive
    from aistudio_api.infrastructure.account.cookie_parser import (
        check_login_cookies,
        compute_session_anchor,
        load_cookies_from_auth_file,
        parse_cookie_string,
        probe_account_emails_map,
    )

    reason_lower_pre = (reason or "").strip().lower()
    is_explicit_popup_sync = reason_lower_pre in {
        "popup-manual",
        "popup-refresh",
        "popup-import-all",
        "import_all",
        "console_import_all",
        "settings-updated",
        "password-synced",
        "manual",
    }
    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
        explicit_action=is_explicit_popup_sync,
    )
    service = runtime_state.account_service
    if service is None:
        return {"ok": False, "error": "账号服务未初始化", "updated_count": 0}

    storage_state = parse_cookie_string(cookies_payload)
    cookie_list = storage_state.get("cookies")
    if not isinstance(cookie_list, list) or not cookie_list:
        res = {
            "ok": False,
            "logged_in": False,
            "needs_login": True,
            "update_only": True,
            "updated_count": 0,
            "error": "未解析到有效 Google PG Cookie",
        }
        _resolve_pending(request_id, res)
        return res

    cookie_dict = {
        str(item.get("name") or ""): str(item.get("value") or "")
        for item in cookie_list
        if isinstance(item, dict) and item.get("name") and item.get("value")
    }
    check = check_login_cookies(cookie_dict)
    if not check.get("ok"):
        raw_missing = check.get("missing")
        missing_names = (
            [str(x) for x in raw_missing] if isinstance(raw_missing, list) else []
        )
        res = {
            "ok": False,
            "logged_in": False,
            "needs_login": True,
            "update_only": True,
            "updated_count": 0,
            "error": "缺少核心登录 Cookie: " + "、".join(missing_names),
        }
        _resolve_pending(request_id, res)
        return res

    existing_accounts = service.list_accounts()
    if not existing_accounts:
        res = {
            "ok": True,
            "logged_in": True,
            "needs_login": False,
            "update_only": True,
            "updated_count": 0,
            "changed_count": 0,
            "matched_accounts": [],
            "skipped_unmatched": True,
            "message": "号池当前为空，扩展同步遵循「只更新号池已有账号」，未自动建号",
        }
        _state["last_sync_at"] = time.time()
        _state["last_sync_result"] = res
        _resolve_pending(request_id, res)
        return res

    anchor = compute_session_anchor(cookie_dict)
    matched_accounts = []
    if anchor:
        for acc in existing_accounts:
            apath = service.get_account_auth_path(acc.id)
            if (
                apath is not None
                and compute_session_anchor(load_cookies_from_auth_file(apath)) == anchor
            ):
                matched_accounts.append(acc)

    # 严格触发隔离：所有被动/自动同步（cookie-changed / pg-tab-loaded / alarm / startup / keepalive 等）
    # 严禁由后端 Python httpx 主动探测 Google（防止跨 TLS/UA 探测触发风控登出），
    # 仅使用浏览器扩展本地读取并随包上报的 emails_map 核对邮箱。
    reason_lower = (reason or "").strip().lower()
    is_passive_reason = reason_lower in {
        "cookie-changed",
        "pg-tab-loaded",
        "alarm",
        "browser-startup",
        "installed",
        "startup",
        "silent_keepalive",
        "batch_keepalive",
        "batch_startup",
        "powershell_startup",
        "gateway-command",
        "extension",
    } or reason_lower.startswith(("keepalive", "batch_keepalive"))

    def _normalize_emails_map(raw_map: object) -> dict[str, str]:
        out: dict[str, str] = {}
        conflicts: set[str] = set()
        if isinstance(raw_map, dict):
            for u_idx, em in raw_map.items():
                if not isinstance(em, str):
                    continue
                clean_em = em.strip().lower()
                clean_u = str(u_idx).strip()
                if not (clean_em and "@" in clean_em and clean_u.isdigit()):
                    continue
                if clean_em in out and out[clean_em] != clean_u:
                    conflicts.add(clean_em)
                    continue
                out[clean_em] = clean_u
        for bad_em in conflicts:
            logger.warning(
                "检测到邮箱映射中同一邮箱对应多个槽位，已忽略冲突项防误覆盖: email=%s",
                bad_em,
            )
            out.pop(bad_em, None)
        return out

    def _plan_conflict_free_slot_updates(
        candidates: list[Any],
        email_map: dict[str, str],
        *,
        existing_group_accounts: list[Any] | None = None,
    ) -> dict[str, str]:
        """计算同会话内无冲突的 auth_user 修正计划，严禁将两个账号同时写为 u/0。"""
        if not candidates or not email_map:
            return {}
        scope_map: dict[str, Any] = {acc.id: acc for acc in candidates}
        for acc in existing_group_accounts or []:
            scope_map.setdefault(acc.id, acc)
        final_slots: dict[str, str] = {}
        desired: dict[str, str] = {}
        for aid, acc in scope_map.items():
            acc_email = (acc.email or "").strip().lower()
            cur_u = str(acc.auth_user or "0").strip() or "0"
            if aid in {c.id for c in candidates} and acc_email in email_map:
                new_u = email_map[acc_email]
                desired[aid] = new_u
                final_slots[aid] = new_u
            else:
                final_slots[aid] = cur_u
        slot_owners: dict[str, list[str]] = {}
        for aid, slot in final_slots.items():
            slot_owners.setdefault(slot, []).append(aid)
        updates: dict[str, str] = {}
        for aid, new_u in desired.items():
            owners = slot_owners.get(new_u, [])
            if len(owners) > 1:
                logger.warning(
                    "跳过存在冲突的 auth_user 写入（避免多账号挤占同一槽位 u/%s）: account_ids=%s",
                    new_u,
                    ",".join(owners),
                )
                continue
            updates[aid] = new_u
        return updates

    email_to_auth_user = _normalize_emails_map(emails_map)
    matched_via_email = False

    # 若会话锚点已命中多个账号，但同组内存在重复 auth_user（例如均被误写成 u/0）：
    # 手动同步（非被动）且浏览器未随包上报 emails_map 时，主动探测一次邮箱映射以自动修复槽位。
    if (
        matched_accounts
        and not email_to_auth_user
        and not is_passive_reason
        and len({str(a.auth_user or "0").strip() or "0" for a in matched_accounts})
        < len(matched_accounts)
    ):
        try:
            probed_map = await probe_account_emails_map(cookie_dict, auth_user="0")
        except Exception:
            probed_map = {}
        email_to_auth_user = _normalize_emails_map(probed_map)

    # 第二优先级：当浏览器 SAPISID/SID 登录锚点发生变化时（可能是重新登录同一账号，也可能是换登了别的 Google 账号），
    # 必须先核对邮箱确认是同一个号再更新，绝不能盲按 bound_aids 覆盖原号 Cookie 导致串号！
    clean_iid = str(instance_id or "").strip()
    anchor_mismatch_skipped = False
    if not matched_accounts and clean_iid and clean_iid != "default":
        records = _load_instance_records()
        rec = records.get(clean_iid)
        if isinstance(rec, dict):
            bound_aids = {str(x) for x in (rec.get("account_ids") or []) if x}
            bound_cids = {str(x) for x in (rec.get("cookie_ids") or []) if x}
            bound_candidates = [
                acc
                for acc in existing_accounts
                if acc.id in bound_aids
                or (acc.cookie_id and acc.cookie_id in bound_cids)
            ]
            if bound_candidates:
                if not email_to_auth_user and not is_passive_reason:
                    try:
                        probed_map = await probe_account_emails_map(
                            cookie_dict, auth_user="0"
                        )
                    except Exception:
                        probed_map = {}
                    email_to_auth_user = _normalize_emails_map(probed_map)
                if email_to_auth_user:
                    for acc in bound_candidates:
                        acc_email = (acc.email or "").strip().lower()
                        if acc_email and acc_email in email_to_auth_user:
                            matched_accounts.append(acc)
                    if matched_accounts:
                        matched_via_email = True
                if not matched_accounts:
                    anchor_mismatch_skipped = True
                    logger.warning(
                        "扩展实例 %s 的会话锚点已变更，且无法通过邮箱核对确认属于原绑定账号（%s），已跳过覆盖原有 Cookie",
                        clean_iid,
                        "被动同步未提供浏览器邮箱且禁止后端探测"
                        if is_passive_reason and not email_to_auth_user
                        else "疑似切换了其他 Google 账号",
                    )

    # 第三优先级：手动同步（非被动）或扩展已上报邮箱时，按全池邮箱匹配已登录账号
    if (
        not matched_accounts
        and any(acc.email for acc in existing_accounts)
        and (email_to_auth_user or not is_passive_reason)
    ):
        if not email_to_auth_user and not is_passive_reason:
            try:
                probed_map = await probe_account_emails_map(cookie_dict, auth_user="0")
            except Exception:
                probed_map = {}
            email_to_auth_user = _normalize_emails_map(probed_map)
        if email_to_auth_user:
            for acc in existing_accounts:
                acc_email = (acc.email or "").strip().lower()
                if acc_email and acc_email in email_to_auth_user:
                    matched_accounts.append(acc)
            if matched_accounts:
                matched_via_email = True

    if not matched_accounts:
        # 区分「已拿到邮箱且确实不在号池」与「本次未拿到邮箱无法确认身份（如网络慢/被动同步未探活）」：
        # 后者返回 identity_unverified=True，扩展绝不缓存 skippedUnmatchedAnchor，避免重登后永久停止自动同步。
        identity_unverified = not bool(email_to_auth_user)
        skip_msg = (
            "检测到浏览器登录会话已更换但本次未能读取到邮箱，已暂跳过同步（稍后自动重试，也可点「立即同步」）"
            if (anchor_mismatch_skipped and identity_unverified)
            else (
                "检测到浏览器登录会话已更换且邮箱核对未匹配原绑定账号，已跳过同步以防覆盖原号 Cookie（如确实换号请手动重新导入）"
                if anchor_mismatch_skipped
                else (
                    "本次同步未能确认浏览器账号邮箱，已暂跳过（稍后自动重试）"
                    if identity_unverified
                    else "该浏览器登录账号不在号池中，未自动新增（点「一键导入所有 Cookie」可加入）"
                )
            )
        )
        res = {
            "ok": True,
            "logged_in": True,
            "needs_login": False,
            "update_only": True,
            "updated_count": 0,
            "changed_count": 0,
            "matched_accounts": [],
            "skipped_unmatched": True,
            "identity_unverified": identity_unverified,
            "anchor_mismatch": anchor_mismatch_skipped,
            "message": skip_msg,
        }
        _state["last_sync_at"] = time.time()
        _state["last_sync_result"] = res
        _resolve_pending(request_id, res)
        return res

    now_ts = time.time()
    all_synced_ids: list[str] = []
    changed_ids: list[str] = []
    seen_targets: set[str] = set()
    matched_cookie_ids: set[str] = set()

    # 若会话锚点已变更并通过邮箱匹配到部分或全部重登账号：
    # 必须将其拆入全新 cookie_id 凭据组、更新各自的 auth_user，并关闭兄弟扩散，
    # 绝不能把未重新登录的旧兄弟账号 Cookie 覆盖成当前会话！
    new_session_cid: str | None = (
        f"cookie_{secrets.token_hex(4)}" if matched_via_email else None
    )
    if new_session_cid:
        matched_cookie_ids.add(new_session_cid)

    update_identity = getattr(service, "update_account_identity", None)
    if matched_via_email:
        planned_slots = _plan_conflict_free_slot_updates(
            matched_accounts, email_to_auth_user
        )
    else:
        matched_cids = {acc.cookie_id for acc in matched_accounts if acc.cookie_id}
        group_siblings = [
            acc
            for acc in existing_accounts
            if acc.cookie_id and acc.cookie_id in matched_cids
        ]
        planned_slots = _plan_conflict_free_slot_updates(
            matched_accounts,
            email_to_auth_user,
            existing_group_accounts=group_siblings,
        )

    # 先统一应用所有无冲突的 auth_user 槽位修复，防止下面 sibling Cookie 扩散把兄弟账号提前加入 seen_targets 而漏修槽位！
    if not matched_via_email and callable(update_identity):
        for acc in matched_accounts:
            new_u_idx = planned_slots.get(acc.id)
            cur_u_idx = str(acc.auth_user or "0").strip() or "0"
            if new_u_idx is not None and new_u_idx != cur_u_idx:
                update_identity(acc.id, auth_user=new_u_idx)
                logger.info(
                    "扩展同步已按邮箱映射自动修正账号槽位: account=%s, u/%s -> u/%s",
                    acc.id,
                    cur_u_idx,
                    new_u_idx,
                )

    for acc in matched_accounts:
        if acc.id in seen_targets:
            continue
        if matched_via_email:
            new_u_idx = planned_slots.get(acc.id)
            if callable(update_identity):
                update_identity(
                    acc.id,
                    auth_user=new_u_idx if new_u_idx is not None else acc.auth_user,
                    cookie_id=new_session_cid,
                )
            changed = service.update_account_cookies(
                account_id=acc.id,
                new_cookies=cookie_dict,
                rotated_at=now_ts,
                sync_siblings=False,
            )
            changed_ids.extend(changed)
            seen_targets.add(acc.id)
            all_synced_ids.append(acc.id)
        else:
            if acc.cookie_id:
                matched_cookie_ids.add(acc.cookie_id)
            changed = service.update_account_cookies(
                account_id=acc.id,
                new_cookies=cookie_dict,
                rotated_at=now_ts,
            )
            changed_ids.extend(changed)
            seen_targets.add(acc.id)
            all_synced_ids.append(acc.id)
            for cid in changed:
                seen_targets.add(cid)
                if cid not in all_synced_ids:
                    all_synced_ids.append(cid)

    client = runtime_state.client
    if (
        client is not None
        and client.session is not None
        and client.session.active_context is not None
    ):
        active_file = str(client.session.active_context.auth_file or "").strip()
        if active_file:
            active_resolved = Path(active_file).resolve()
            for aid in all_synced_ids:
                auth_path = service.get_account_auth_path(aid)
                if (
                    auth_path is not None
                    and Path(auth_path).resolve() == active_resolved
                ):
                    await client.session.transition_to_account(
                        str(auth_path), force_refresh=True
                    )
                    break

    # 同步 Cookie 仅解除「登录态失效」隔离，严格保留当日 429 额度冷却与滴流态，防止已耗尽额度的账号被重复撞 429
    if runtime_state.rotator is not None:
        for aid in all_synced_ids:
            st = runtime_state.rotator.get_account_stats(aid)
            if st is not None and st.session_expired:
                runtime_state.rotator.clear_cooldown(aid, preserve_drip=True)

    for aid in all_synced_ids:
        cookie_keepalive.record_account(
            aid,
            ok=True,
            changed=aid in changed_ids,
            status=200,
            note=f"扩展同步 ({browser_label or browser_hint or 'browser'} · {reason})",
        )

    _record_instance_binding(
        instance_id=instance_id,
        browser_hint=browser_hint,
        browser_label=browser_label,
        cookie_ids=matched_cookie_ids,
        account_ids=all_synced_ids,
        anchor=anchor,
    )

    matched_rows = [
        {"id": acc.id, "name": acc.name, "email": acc.email}
        for acc in existing_accounts
        if acc.id in set(all_synced_ids)
    ]
    res = {
        "ok": True,
        "via": "extension",
        "logged_in": True,
        "needs_login": False,
        "update_only": True,
        "updated_count": len(all_synced_ids),
        "changed": len(changed_ids),
        "changed_count": len(changed_ids),
        "matched_accounts": matched_rows,
        "skipped_unmatched": False,
        "message": f"已通过 {browser_label or browser_hint or '浏览器'} 扩展同步更新 {len(all_synced_ids)} 个号池账号",
    }
    _state["last_sync_at"] = now_ts
    _state["last_sync_result"] = res
    if changed_ids or reason not in ("alarm", "cookie-changed", "pg-tab-loaded"):
        logger.info(
            "浏览器扩展同步完成(%s / %s): 匹配号池=%d, 实际变更=%d",
            browser_label or browser_hint or "browser",
            reason,
            len(all_synced_ids),
            len(changed_ids),
        )
    _resolve_pending(request_id, res)
    return res


async def import_all_from_extension(
    stores_payload: object,
    *,
    runtime_state: RuntimeState,
    name_prefix: str = "Google Account",
    group: str = "default",
    reason: str = "import_all",
    request_id: str | None = None,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
    emails_map: dict[str, str] | None = None,
    emails_map_store_index: int | None = None,
) -> dict[str, Any]:
    """一键导入当前真实浏览器中全部已登录的 Google PG Cookie（支持 u/0..u/N 多登自动识别）。"""
    import secrets

    from aistudio_api.application import cookie_keepalive
    from aistudio_api.infrastructure.account.cookie_parser import (
        check_login_cookies,
        compute_session_anchor,
        load_cookies_from_auth_file,
        parse_cookie_string,
        probe_google_accounts_infinite,
    )

    reason_lower_pre = (reason or "").strip().lower()
    is_explicit_popup_sync = reason_lower_pre in {
        "popup-manual",
        "popup-refresh",
        "popup-import-all",
        "import_all",
        "console_import_all",
        "settings-updated",
        "password-synced",
        "manual",
    }
    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
        explicit_action=is_explicit_popup_sync,
    )
    service = runtime_state.account_service
    if service is None:
        return {
            "ok": False,
            "error": "账号服务未初始化",
            "imported_count": 0,
            "updated_count": 0,
        }

    raw_stores: list[object]
    if (
        isinstance(stores_payload, list)
        and stores_payload
        and isinstance(stores_payload[0], list)
    ):
        raw_stores = list(stores_payload)
    else:
        raw_stores = [stores_payload]

    prefix = (name_prefix or "Google Account").strip() or "Google Account"
    target_group = (group or "default").strip() or "default"
    had_active = service.get_active_account() is not None

    imported_rows: list[dict[str, object]] = []
    updated_ids: set[str] = set()
    imported_ids: set[str] = set()
    seen_anchors: set[str] = set()
    used_cookie_ids: set[str] = set()
    probe_warnings: list[str] = []
    probe_errors: list[str] = []
    last_anchor: str = ""

    from aistudio_api.config import settings

    proxy_url = redact_proxy_url(settings.proxy_url)
    proxy_label = proxy_url or "直连/TUN"

    for store_idx, block in enumerate(raw_stores, start=1):
        storage_state = parse_cookie_string(block)
        cookie_list = storage_state.get("cookies")
        if not isinstance(cookie_list, list) or not cookie_list:
            continue
        cookie_dict = {
            str(item.get("name") or ""): str(item.get("value") or "")
            for item in cookie_list
            if isinstance(item, dict) and item.get("name") and item.get("value")
        }
        if not check_login_cookies(cookie_dict).get("ok"):
            continue
        anchor = compute_session_anchor(cookie_dict)
        if anchor and anchor in seen_anchors:
            continue
        if anchor:
            seen_anchors.add(anchor)
            last_anchor = anchor

        probe_error: str | None = None
        target_fb_idx = (
            emails_map_store_index
            if emails_map_store_index is not None
            else 0
        )
        store_fallback_map = (
            emails_map
            if isinstance(emails_map, dict) and (store_idx - 1) == target_fb_idx
            else None
        )
        try:
            probed = await probe_google_accounts_infinite(
                cookie_dict,
                max_fails_in_a_row=3,
                fallback_emails_map=store_fallback_map,
            )
        except Exception as exc:
            probed = []
            probe_error = f"{type(exc).__name__}: {exc}"
            probe_errors.append(probe_error)
            logger.warning(
                "扩展一键导入账号探活失败（proxy=%s，store=%d）：%s",
                proxy_label,
                store_idx,
                probe_error,
            )
        if not probed:
            if probe_error:
                warning = f"账号探活失败，当前代理：{proxy_label}。请检查代理设置后重试"
            else:
                warning = f"未探活到已登录子账号，当前代理：{proxy_label}。请检查 Cookie 或代理设置"
            if warning not in probe_warnings:
                probe_warnings.append(warning)
            logger.warning(
                "扩展一键导入未取得有效探活结果，继续降级保存（proxy=%s，store=%d）",
                proxy_label,
                store_idx,
            )

        existing_accounts = service.list_accounts()
        anchor_map: dict[str, list[Any]] = {}
        email_map: dict[tuple[str, str], Any] = {}
        email_only_map: dict[str, Any] = {}
        for acc in existing_accounts:
            apath = service.get_account_auth_path(acc.id)
            if apath is not None:
                acc_anchor = compute_session_anchor(load_cookies_from_auth_file(apath))
                if acc_anchor:
                    anchor_map.setdefault(acc_anchor, []).append(acc)
            if acc.email:
                norm_em = acc.email.strip().lower()
                email_map[(norm_em, str(acc.auth_user or "0"))] = acc
                email_only_map.setdefault(norm_em, acc)

        # 若该会话锚点已属于某个已有凭据组则复用，否则新建独立 cookie_id（避免与未登录旧兄弟串组）
        existing_cid = None
        if anchor and anchor in anchor_map:
            existing_cid = next(
                (a.cookie_id for a in anchor_map[anchor] if a.cookie_id), None
            )
        cid = existing_cid or f"cookie_{secrets.token_hex(4)}"
        used_cookie_ids.add(cid)

        if probed:
            seen_matched_ids: set[str] = set()
            for item in probed:
                u_idx = str(item.get("auth_user") or "0")
                email = str(item.get("email") or "").strip().lower() or None
                tier = str(item.get("tier") or "Free")

                matched = None
                if email and (email, u_idx) in email_map:
                    cand = email_map[(email, u_idx)]
                    if cand.id not in seen_matched_ids:
                        matched = cand
                if matched is None and email and email in email_only_map:
                    cand = email_only_map[email]
                    if cand.id not in seen_matched_ids:
                        matched = cand
                if matched is None and anchor and anchor in anchor_map:
                    matched = next(
                        (
                            a
                            for a in anchor_map[anchor]
                            if a.id not in seen_matched_ids
                            and str(a.auth_user or "0") == u_idx
                        ),
                        None,
                    )
                if matched is not None:
                    seen_matched_ids.add(matched.id)

                if matched is not None:
                    # 统一归入当前会话 cid 并同步最新 auth_user，且关闭兄弟扩散以防覆盖未重登的旧同组账号
                    update_identity = getattr(service, "update_account_identity", None)
                    if callable(update_identity):
                        update_identity(
                            matched.id,
                            auth_user=u_idx,
                            cookie_id=cid,
                        )
                    service.update_account_cookies(
                        account_id=matched.id,
                        new_cookies=cookie_dict,
                        rotated_at=time.time(),
                        sync_siblings=False,
                    )
                    if email and not matched.email:
                        service.update_account_email(matched.id, email)
                    if (
                        tier
                        and (not matched.tier or matched.tier == "Free")
                        and tier != "Free"
                    ):
                        service.update_account_tier(matched.id, tier)
                    if runtime_state.rotator is not None:
                        st = runtime_state.rotator.get_account_stats(matched.id)
                        if st is not None and st.session_expired:
                            runtime_state.rotator.clear_cooldown(
                                matched.id, preserve_drip=True
                            )
                    cookie_keepalive.record_account(
                        matched.id,
                        ok=True,
                        changed=True,
                        status=200,
                        note="一键导入同步",
                    )
                    updated_ids.add(matched.id)
                    imported_rows.append(
                        {
                            "id": matched.id,
                            "name": matched.name,
                            "email": matched.email,
                            "verdict": "updated",
                        }
                    )
                else:
                    acc_name = f"{prefix} (u/{u_idx})" if len(probed) > 1 else prefix
                    meta = service.save_account_from_cookies(
                        name=acc_name,
                        email=email,
                        storage_state=storage_state,
                        auth_user=u_idx,
                        cookie_id=cid,
                        tier=tier,
                        group=target_group,
                    )
                    if runtime_state.rotator is not None:
                        runtime_state.rotator.add_account(meta.id)
                        runtime_state.rotator.clear_cooldown(
                            meta.id, preserve_drip=True
                        )
                    cookie_keepalive.record_account(
                        meta.id, ok=True, changed=True, status=200, note="一键导入新增"
                    )
                    imported_ids.add(meta.id)
                    imported_rows.append(
                        {
                            "id": meta.id,
                            "name": meta.name,
                            "email": meta.email,
                            "verdict": "imported",
                        }
                    )
        else:
            if anchor and anchor in anchor_map:
                target_acc = anchor_map[anchor][0]
                if target_acc.cookie_id:
                    used_cookie_ids.add(target_acc.cookie_id)
                synced = service.update_account_cookies(
                    account_id=target_acc.id,
                    new_cookies=cookie_dict,
                    rotated_at=time.time(),
                )
                for aid in {target_acc.id, *synced}:
                    updated_ids.add(aid)
                    if runtime_state.rotator is not None:
                        st = runtime_state.rotator.get_account_stats(aid)
                        if st is not None and st.session_expired:
                            runtime_state.rotator.clear_cooldown(
                                aid, preserve_drip=True
                            )
                    cookie_keepalive.record_account(
                        aid, ok=True, changed=True, status=200, note="一键导入同步"
                    )
                imported_rows.append(
                    {
                        "id": target_acc.id,
                        "name": target_acc.name,
                        "email": target_acc.email,
                        "verdict": "updated",
                    }
                )
            else:
                meta = service.save_account_from_cookies(
                    name=f"{prefix} #{store_idx}",
                    email=None,
                    storage_state=storage_state,
                    auth_user="0",
                    cookie_id=cid,
                    tier="Free",
                    group=target_group,
                )
                if runtime_state.rotator is not None:
                    runtime_state.rotator.add_account(meta.id)
                    runtime_state.rotator.clear_cooldown(meta.id, preserve_drip=True)
                imported_ids.add(meta.id)
                imported_rows.append(
                    {
                        "id": meta.id,
                        "name": meta.name,
                        "email": None,
                        "verdict": "imported",
                    }
                )

    client = runtime_state.client
    if (
        imported_rows
        and not had_active
        and client is not None
        and client.session is not None
    ):
        from aistudio_api.application.account_orchestrator import (
            activate_account_locked,
        )

        with contextlib.suppress(Exception):
            await activate_account_locked(
                str(imported_rows[0]["id"]),
                account_svc=service,
                session=client.session,
                require_enabled=True,
            )

    if not imported_rows:
        res = {
            "ok": False,
            "logged_in": False,
            "needs_login": True,
            "imported_count": 0,
            "updated_count": 0,
            "accounts": [],
            "error": "浏览器当前没有可用的 Google PG 登录 Cookie，请先在浏览器中登录 aistudio.google.com",
        }
        _resolve_pending(request_id, res)
        return res

    _record_instance_binding(
        instance_id=instance_id,
        browser_hint=browser_hint,
        browser_label=browser_label,
        cookie_ids=used_cookie_ids,
        account_ids=list(imported_ids | updated_ids),
        anchor=last_anchor,
    )

    base_message = (
        f"{browser_label or browser_hint or '浏览器'} 一键导入完成："
        f"新增 {len(imported_ids)} 个账号，更新 {len(updated_ids)} 个已有账号"
    )
    if probe_warnings:
        extra = (
            f"（另有 {len(probe_warnings) - 1} 条同类警告）"
            if len(probe_warnings) > 1
            else ""
        )
        message = f"{base_message}；注意：{probe_warnings[0]}{extra}"
    else:
        message = base_message
    res = {
        "ok": True,
        "via": "extension",
        "logged_in": True,
        "imported_count": len(imported_ids),
        "updated_count": len(updated_ids),
        "total_count": len(imported_ids) + len(updated_ids),
        "accounts": imported_rows,
        "message": message,
        "probe_failed": bool(probe_errors),
        "probe_errors": probe_errors,
        "proxy_url": proxy_url,
        "warnings": probe_warnings,
    }
    _state["last_sync_at"] = time.time()
    _state["last_sync_result"] = res
    logger.info(
        "扩展一键导入全部 Cookie 完成(%s / %s): 新增=%d, 更新=%d, 探活警告=%d",
        browser_label or browser_hint or "browser",
        reason,
        len(imported_ids),
        len(updated_ids),
        len(probe_warnings),
    )
    _resolve_pending(request_id, res)
    return res


async def request_refresh(
    *,
    account_id: str | None = None,
    instance_id: str | None = None,
    force_tab: bool = False,
    strict_account_binding: bool = False,
    mode: str = "update_only",
    name_prefix: str = "Google Account",
    group: str = "default",
    reason: str = "manual",
    timeout: float = 20.0,
) -> dict[str, Any]:
    """向已连接的浏览器扩展下发刷新或一键导入指令（支持多浏览器并发收集）。"""
    prefs = load_launcher_prefs()
    if prefs.get("consent") == "declined" and not is_connected():
        return {
            "ok": False,
            "via": "manual_only",
            "needs_login": False,
            "error": "当前处于手动导入模式（未安装浏览器扩展），请打开 Google PG 后用 Cookie-Editor 导出并导入",
        }
    active_instances = [
        inst
        for inst in _instances.values()
        if isinstance(inst.get("last_seen_at"), (int, float))
        and (time.time() - float(inst["last_seen_at"])) <= 90.0
    ]
    if not active_instances:
        return {
            "ok": False,
            "via": "extension_offline",
            "needs_login": False,
            "error": "未检测到已连接的浏览器扩展，请确认已在 Chrome / Edge / Firefox 中打开浏览器并启用「AI Studio PG · Cookie 同步」扩展",
        }

    # 若指定了 instance_id，精准定向到对应浏览器；否则若指定了 account_id，匹配其所属 instance_id；否则广播全部在线实例
    # 当开启 strict_account_binding（或对指定账号执行 force_tab=True 刷新标签页）时，
    # 严禁回退广播给其他无关浏览器/配置文件，避免在未登录该账号的浏览器里误刷或触发重新登录。
    enforce_owner_only = bool(strict_account_binding or (force_tab and account_id))
    target_instances = active_instances
    if instance_id:
        subset = [i for i in active_instances if i["instance_id"] == instance_id]
        if not subset:
            return {
                "ok": False,
                "via": "extension_offline",
                "needs_login": False,
                "error": "指定浏览器配置文件当前未连接扩展，请先打开该浏览器或刷新扩展后重试",
            }
        target_instances = subset
    elif account_id:
        from aistudio_api.api.state import runtime_state
        from aistudio_api.infrastructure.account.cookie_parser import (
            compute_session_anchor,
            load_cookies_from_auth_file,
        )

        records = _load_instance_records()
        acc_cookie_id: str | None = None
        acc_anchor: str = ""
        if runtime_state.account_service is not None:
            acc_meta = runtime_state.account_service.get_account(account_id)
            if acc_meta is not None and acc_meta.cookie_id:
                acc_cookie_id = str(acc_meta.cookie_id)
            get_apath = getattr(
                runtime_state.account_service, "get_account_auth_path", None
            )
            if callable(get_apath):
                apath = get_apath(account_id)
                if isinstance(apath, (str, Path)):
                    acc_anchor = compute_session_anchor(
                        load_cookies_from_auth_file(apath)
                    )
        matched_iids = {
            iid
            for iid, rec in records.items()
            if (account_id in (rec.get("account_ids") or []))
            or (
                acc_cookie_id is not None
                and acc_cookie_id in (rec.get("cookie_ids") or [])
            )
            or (
                acc_anchor
                and (
                    acc_anchor in (rec.get("anchors") or [])
                    or (
                        isinstance(rec.get("anchor"), str)
                        and rec.get("anchor") == acc_anchor
                    )
                )
            )
        }
        subset = (
            [i for i in active_instances if i["instance_id"] in matched_iids]
            if matched_iids
            else []
        )
        if subset:
            target_instances = subset
        elif enforce_owner_only:
            return {
                "ok": False,
                "via": "owner_browser_offline"
                if matched_iids
                else "external_manual_account",
                "needs_login": False,
                "error": (
                    "该账号所属的浏览器当前未运行或未连接扩展，已跳过后台刷新（绝不会在其他浏览器中操作）"
                    if matched_iids
                    else "该账号为外部手动导入的 Cookie，未绑定本机浏览器扩展，无法使用扩展保活/刷新（可正常调用，过期后请手动重新导入）"
                ),
            }

    loop = asyncio.get_running_loop()
    futs: list[asyncio.Future[dict[str, Any]]] = []
    fut_rids: list[str] = []
    for inst in target_instances:
        rid = f"ext_{uuid.uuid4().hex[:10]}"
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        _pending_futures[rid] = fut
        futs.append(fut)
        fut_rids.append(rid)
        now_cmd = time.time()
        cmd = {
            "request_id": rid,
            "account_id": account_id,
            "force_tab": force_tab,
            "mode": mode,
            "name_prefix": name_prefix,
            "group": group,
            "reason": reason,
            "created_at": now_cmd,
            "expires_at": now_cmd + max(1.0, float(timeout)),
            "_tracked_future": True,
        }
        queue = inst.get("pending_commands")
        if not isinstance(queue, deque):
            queue = deque(maxlen=32)
            inst["pending_commands"] = queue
        queue.append(cmd)
        inst["pending_command"] = queue[0]
        ev = inst.get("wait_event")
        if isinstance(ev, asyncio.Event):
            ev.set()

    done, pending = await asyncio.wait(futs, timeout=timeout)
    timed_out_count = len(pending)
    for fut in pending:
        if not fut.done():
            fut.cancel()
    timed_out_rids: set[str] = set()
    for rid, fut in zip(fut_rids, futs, strict=False):
        if fut in pending:
            _pending_futures.pop(rid, None)
            timed_out_rids.add(rid)
    if timed_out_rids:
        for inst in target_instances:
            queue = inst.get("pending_commands")
            if isinstance(queue, deque) and queue:
                filtered = deque(
                    (
                        item
                        for item in queue
                        if not (
                            isinstance(item, dict)
                            and item.get("request_id") in timed_out_rids
                        )
                    ),
                    maxlen=queue.maxlen or 32,
                )
                inst["pending_commands"] = filtered
                inst["pending_command"] = filtered[0] if filtered else None

    results: list[object] = []
    for fut in done:
        with contextlib.suppress(BaseException):
            results.append(fut.result())

    if not results and timed_out_count > 0:
        return {
            "ok": False,
            "via": "extension_timeout",
            "needs_login": False,
            "error": "等待浏览器扩展回传 Cookie 超时（请确认 Chrome / Edge / Firefox 正在运行且扩展已开启）",
        }

    valid_results = [r for r in results if isinstance(r, dict)]
    ok_results = [r for r in valid_results if r.get("ok")]
    if not ok_results:
        first_err = valid_results[0] if valid_results else {}
        return {
            "ok": False,
            "via": "extension",
            "needs_login": any(bool(r.get("needs_login")) for r in valid_results),
            "error": first_err.get("error") or "浏览器扩展未返回有效凭据",
        }

    if mode == "import_all":
        total_imp = sum(int(r.get("imported_count") or 0) for r in ok_results)
        total_upd = sum(int(r.get("updated_count") or 0) for r in ok_results)
        all_rows = []
        warnings: list[str] = []
        probe_errors: list[str] = []
        probe_failed = False
        proxy_url: str | None = None
        for r in ok_results:
            all_rows.extend(r.get("accounts") or [])
            probe_failed = probe_failed or bool(r.get("probe_failed"))
            if isinstance(r.get("proxy_url"), str):
                proxy_url = r["proxy_url"]
            for error in r.get("probe_errors") or []:
                if isinstance(error, str) and error not in probe_errors:
                    probe_errors.append(error)
            for warning in r.get("warnings") or []:
                if isinstance(warning, str) and warning not in warnings:
                    warnings.append(warning)
        base_message = (
            f"已完成 {len(ok_results)} 个浏览器的全量导入："
            f"新增 {total_imp} 个，更新 {total_upd} 个"
        )
        if warnings:
            extra = (
                f"（另有 {len(warnings) - 1} 条同类警告）" if len(warnings) > 1 else ""
            )
            message = f"{base_message}；注意：{warnings[0]}{extra}"
        else:
            message = base_message
        return {
            "ok": True,
            "via": "extension",
            "imported_count": total_imp,
            "updated_count": total_upd,
            "accounts": all_rows,
            "message": message,
            "probe_failed": probe_failed,
            "probe_errors": probe_errors,
            "proxy_url": proxy_url,
            "warnings": warnings,
        }

    total_upd = sum(int(r.get("updated_count") or 0) for r in ok_results)
    total_chg = sum(
        int(r.get("changed_count") or r.get("changed") or 0) for r in ok_results
    )
    matched_all = []
    for r in ok_results:
        matched_all.extend(r.get("matched_accounts") or [])
    return {
        "ok": True,
        "via": "extension",
        "updated_count": total_upd,
        "changed": total_chg,
        "changed_count": total_chg,
        "matched_accounts": matched_all,
        "message": f"已通过 {len(ok_results)} 个浏览器同步更新 {total_upd} 个号池账号",
    }


def _browser_roots() -> list[tuple[str, str, Path]]:
    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        return [
            ("edge", "Microsoft Edge", local / "Microsoft" / "Edge" / "User Data"),
            ("chrome", "Google Chrome", local / "Google" / "Chrome" / "User Data"),
        ]
    if sys.platform == "darwin":
        app_support = Path.home() / "Library" / "Application Support"
        return [
            ("edge", "Microsoft Edge", app_support / "Microsoft Edge"),
            ("chrome", "Google Chrome", app_support / "Google" / "Chrome"),
            ("chrome", "Chromium", app_support / "Chromium"),
        ]
    cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return [
        ("edge", "Microsoft Edge", cfg / "microsoft-edge"),
        ("chrome", "Google Chrome", cfg / "google-chrome"),
        ("chrome", "Chromium", cfg / "chromium"),
    ]


def _firefox_app_root() -> Path:
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "")
        return Path(appdata) / "Mozilla" / "Firefox" if appdata else Path()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Firefox"
    for cand in (
        Path.home() / ".mozilla" / "firefox",
        Path.home() / "snap" / "firefox" / "common" / ".mozilla" / "firefox",
        Path.home() / ".var" / "app" / "org.mozilla.firefox" / ".mozilla" / "firefox",
    ):
        if cand.is_dir():
            return cand
    return Path.home() / ".mozilla" / "firefox"


def _firefox_app_roots() -> list[Path]:
    primary = _firefox_app_root()
    candidates: list[Path] = []
    if str(primary):
        candidates.append(primary)
    if sys.platform not in ("win32", "darwin"):
        for cand in (
            Path.home() / ".mozilla" / "firefox",
            Path.home() / "snap" / "firefox" / "common" / ".mozilla" / "firefox",
            Path.home()
            / ".var"
            / "app"
            / "org.mozilla.firefox"
            / ".mozilla"
            / "firefox",
        ):
            if cand not in candidates:
                candidates.append(cand)
    return [p for p in candidates if str(p) and p.is_dir()]


def _iter_firefox_profiles() -> list[tuple[str, Path]]:
    """解析 Firefox profiles.ini，返回 (profile_name, profile_dir_path) 列表。"""
    results: list[tuple[str, Path]] = []
    seen_paths: set[str] = set()
    for ff_root in _firefox_app_roots():
        ini_path = ff_root / "profiles.ini"
        if ini_path.is_file():
            parser = configparser.RawConfigParser()
            with contextlib.suppress(Exception):
                parser.read(ini_path, encoding="utf-8")
                for section in parser.sections():
                    if not section.lower().startswith("profile"):
                        continue
                    raw_path = (parser.get(section, "Path", fallback="") or "").strip()
                    if not raw_path:
                        continue
                    is_rel = (
                        parser.get(section, "IsRelative", fallback="1") or "1"
                    ).strip()
                    prof_path = (
                        (ff_root / raw_path) if is_rel == "1" else Path(raw_path)
                    )
                    if not prof_path.is_dir():
                        continue
                    prof_name = (
                        parser.get(section, "Name", fallback=prof_path.name)
                        or prof_path.name
                    ).strip()
                    key = str(prof_path.resolve()).lower()
                    if key not in seen_paths:
                        seen_paths.add(key)
                        results.append((prof_name, prof_path))
        profiles_dir = ff_root / "Profiles"
        if profiles_dir.is_dir():
            for entry in sorted(profiles_dir.iterdir()):
                if not entry.is_dir():
                    continue
                key = str(entry.resolve()).lower()
                if key not in seen_paths:
                    seen_paths.add(key)
                    results.append((entry.name, entry))
    return results


def _read_firefox_profile_instance_ids(profile_path: Path) -> list[str]:
    """从 Firefox 配置文件扩展存储中提取该配置用过的 instance_id。"""
    found: list[str] = []
    seen: set[str] = set()
    candidates: list[Path] = []
    legacy_dir = profile_path / "browser-extension-data" / FIREFOX_EXTENSION_ID
    if legacy_dir.is_dir():
        candidates.extend(p for p in legacy_dir.rglob("*") if p.is_file())
    # 读取 prefs.js 中 extensions.webextensions.uuids 找到本扩展对应的 moz-extension UUID
    ext_uuid: str | None = None
    prefs_js = profile_path / "prefs.js"
    if prefs_js.is_file():
        with contextlib.suppress(Exception):
            text = prefs_js.read_text(encoding="utf-8", errors="ignore")
            m = re.search(
                r'extensions\.webextensions\.uuids"[^"]*"([^"]+)"',
                text,
            )
            if m:
                unescaped = m.group(1).replace(r"\"", '"').replace(r"\\", "\\")
                uuid_map = json.loads(unescaped)
                if isinstance(uuid_map, dict) and FIREFOX_EXTENSION_ID in uuid_map:
                    ext_uuid = str(uuid_map[FIREFOX_EXTENSION_ID]).strip()
    if ext_uuid:
        storage_dir = (
            profile_path / "storage" / "default" / f"moz-extension+++{ext_uuid}"
        )
        if storage_dir.is_dir():
            candidates.extend(
                p
                for p in storage_dir.rglob("*")
                if p.is_file()
                and p.suffix.lower()
                in (".sqlite", ".sqlite-wal", ".json", ".js", ".ldb", ".log")
            )
    for fp in candidates:
        try:
            raw = fp.read_bytes().decode("utf-8", errors="ignore")
        except Exception:
            continue
        for match in _INSTANCE_ID_RE.findall(raw):
            if match not in seen:
                seen.add(match)
                found.append(match)
    return found


def _normalize_browser_family(name: str | None) -> str:
    raw = str(name or "").strip().lower()
    if raw in ("firefox", "mozilla", "gecko"):
        return "firefox"
    if raw in ("edge", "msedge"):
        return "edge"
    if raw in ("chrome", "chromium"):
        return "chrome"
    return raw


def find_real_browser_executable(
    preferred: str | None = None,
    *,
    strict: bool = True,
) -> tuple[str | None, str | None]:
    """查找本机真实 Chrome / Edge / Firefox 可执行路径及浏览器家族（严格模式禁止跨家族降级）。"""
    prefs = load_launcher_prefs()
    explicit_choice = _normalize_browser_family(preferred)
    pref_choice = _normalize_browser_family(str(prefs.get("browser") or ""))

    if sys.platform == "win32":
        edge_candidates: list[Path | str] = [
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
            / "Microsoft"
            / "Edge"
            / "Application"
            / "msedge.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "Microsoft"
            / "Edge"
            / "Application"
            / "msedge.exe",
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "Microsoft"
            / "Edge"
            / "Application"
            / "msedge.exe",
        ]
        chrome_candidates: list[Path | str] = [
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "Google"
            / "Chrome"
            / "Application"
            / "chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
            / "Google"
            / "Chrome"
            / "Application"
            / "chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "Google"
            / "Chrome"
            / "Application"
            / "chrome.exe",
        ]
        firefox_candidates: list[Path | str] = [
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "Mozilla Firefox"
            / "firefox.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
            / "Mozilla Firefox"
            / "firefox.exe",
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "Mozilla Firefox"
            / "firefox.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "Firefox Developer Edition"
            / "firefox.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "Firefox Nightly"
            / "firefox.exe",
        ]
    elif sys.platform == "darwin":
        edge_candidates = [
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            Path.home()
            / "Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
        chrome_candidates = [
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
        ]
        firefox_candidates = [
            Path("/Applications/Firefox.app/Contents/MacOS/firefox"),
            Path.home() / "Applications/Firefox.app/Contents/MacOS/firefox",
            Path("/Applications/Firefox Developer Edition.app/Contents/MacOS/firefox"),
            Path("/Applications/Firefox Nightly.app/Contents/MacOS/firefox"),
        ]
    else:
        edge_candidates = [
            p
            for name in (
                "microsoft-edge",
                "microsoft-edge-stable",
                "microsoft-edge-beta",
            )
            if (p := shutil.which(name))
        ]
        chrome_candidates = [
            p
            for name in (
                "google-chrome",
                "google-chrome-stable",
                "chromium",
                "chromium-browser",
            )
            if (p := shutil.which(name))
        ]
        firefox_candidates = [
            p
            for name in ("firefox", "firefox-esr", "firefox-developer-edition")
            if (p := shutil.which(name))
        ]

    family_map: dict[str, Sequence[Path | str]] = {
        "edge": edge_candidates,
        "chrome": chrome_candidates,
        "firefox": firefox_candidates,
    }
    default_order = ("edge", "chrome", "firefox")

    choice = explicit_choice or pref_choice
    ordered_families: list[str]
    if choice:
        if choice not in family_map:
            if strict:
                return None, None
            ordered_families = list(default_order)
        elif strict:
            ordered_families = [choice]
        else:
            ordered_families = [choice, *[f for f in default_order if f != choice]]
    else:
        ordered_families = list(default_order)

    for family in ordered_families:
        for cand in family_map[family]:
            cand_path = Path(cand)
            if str(cand_path) and cand_path.is_file():
                return str(cand_path), family

    # 回退检查用户自定义的浏览器安装目录（如 /opt/aistudio-browser 或 ~/aistudio-browser）
    if sys.platform.startswith("linux"):
        custom_dirs: list[str] = []
        saved_dir = str(prefs.get("browser_install_dir") or "").strip()
        if saved_dir:
            custom_dirs.append(saved_dir)
        if "/opt/aistudio-browser" not in custom_dirs:
            custom_dirs.append("/opt/aistudio-browser")
        rels_by_family: dict[str, tuple[str, ...]] = {
            "firefox": ("firefox/firefox", "firefox"),
            "chrome": (
                "chrome/opt/google/chrome/google-chrome",
                "chrome/google-chrome",
                "chrome/chrome",
                "chrome-linux64/chrome",
                "google-chrome",
                "chrome",
            ),
            "edge": ("edge/microsoft-edge", "microsoft-edge"),
        }
        for family in ordered_families:
            for base in custom_dirs:
                for rel in rels_by_family.get(family, ()):
                    cand_path = Path(base) / rel
                    if cand_path.is_file() and os.access(cand_path, os.X_OK):
                        return str(cand_path), family
    return None, None


_INSTANCE_ID_RE = re.compile(r"br_[0-9a-f]{8,24}")


def _read_profile_instance_ids(profile_dir: Path) -> list[str]:
    """从浏览器配置文件的 Local Extension Settings 中读取该配置实际使用过的 instance_id。"""
    ext_storage_dir = profile_dir / "Local Extension Settings" / EXTENSION_ID
    if not ext_storage_dir.is_dir():
        return []
    found: list[str] = []
    seen: set[str] = set()
    try:
        files = sorted(
            ext_storage_dir.iterdir(),
            key=lambda p: p.stat().st_mtime if p.is_file() else 0.0,
        )
    except Exception:
        return []
    for fp in files:
        if not fp.is_file():
            continue
        if fp.suffix.lower() not in (".log", ".ldb"):
            continue
        try:
            raw = fp.read_bytes().decode("utf-8", errors="ignore")
        except Exception:
            continue
        for match in _INSTANCE_ID_RE.findall(raw):
            if match not in seen:
                seen.add(match)
                found.append(match)
    return found


def discover_extension_profiles() -> list[dict[str, Any]]:
    """扫描本机 Edge / Chrome / Firefox 所有配置文件，识别已安装本扩展的浏览器配置文件。"""
    prefs = load_launcher_prefs()
    disabled = {str(x) for x in (prefs.get("disabled_profiles") or []) if x}
    raw_aliases = prefs.get("profile_aliases")
    aliases: dict[str, Any] = raw_aliases if isinstance(raw_aliases, dict) else {}

    found: list[dict[str, Any]] = []
    for b_type, b_name, root in _browser_roots():
        if not root.is_dir():
            continue
        info_cache: dict[str, Any] = {}
        ls = root / "Local State"
        if ls.is_file():
            with contextlib.suppress(Exception):
                info_cache = (
                    json.loads(ls.read_text(encoding="utf-8"))
                    .get("profile", {})
                    .get("info_cache", {})
                )
        for entry in sorted(root.iterdir()):
            if not entry.is_dir():
                continue
            if entry.name != "Default" and not entry.name.startswith("Profile "):
                continue
            has_ext = False
            ext_enabled = False
            for fname in ("Secure Preferences", "Preferences"):
                fp = entry / fname
                if not fp.is_file():
                    continue
                try:
                    pdata = json.loads(fp.read_text(encoding="utf-8"))
                    ext_cfg = (pdata.get("extensions") or {}).get("settings") or {}
                    if EXTENSION_ID in ext_cfg:
                        has_ext = True
                        cfg_entry = ext_cfg[EXTENSION_ID]
                        if isinstance(cfg_entry, dict):
                            state_val = cfg_entry.get("state")
                            dis_reasons = cfg_entry.get("disable_reasons")
                            ext_enabled = (
                                state_val is None or state_val == 1
                            ) and not dis_reasons
                        break
                except Exception:
                    continue
            # 仅以浏览器扩展注册表或实际安装目录为准；
            # Local Extension Settings/<ID> 是卸载后浏览器不会立即清理的历史存储残留，绝不能据此误判为已安装。
            ext_install_dir = entry / "Extensions" / EXTENSION_ID
            if not has_ext and ext_install_dir.is_dir():
                with contextlib.suppress(OSError):
                    if any(ext_install_dir.iterdir()):
                        has_ext = True
                        ext_enabled = True

            if not has_ext:
                continue

            profile_key = f"{b_type}:{entry.name}"
            meta = (
                info_cache.get(entry.name, {}) if isinstance(info_cache, dict) else {}
            )
            prof_name = str(meta.get("name") or entry.name)
            short_browser = "Edge" if b_type == "edge" else "Chrome"
            default_display = f"{short_browser} · {prof_name}"
            display_name = str(aliases.get(profile_key) or default_display)

            found.append(
                {
                    "profile_key": profile_key,
                    "browser": b_type,
                    "browser_name": b_name,
                    "profile_dir": entry.name,
                    "profile_name": prof_name,
                    "display_name": display_name,
                    "gaia_email": str(meta.get("user_name") or ""),
                    "extension_installed": True,
                    "extension_enabled": ext_enabled,
                    "auto_launch": profile_key not in disabled,
                    "instance_ids": _read_profile_instance_ids(entry),
                }
            )

    # 扫描 Mozilla Firefox 配置文件（extensions.json 或 extensions/*.xpi）
    for prof_name, prof_path in _iter_firefox_profiles():
        has_ext = False
        ext_enabled = False
        ext_json = prof_path / "extensions.json"
        if ext_json.is_file():
            with contextlib.suppress(Exception):
                edata = json.loads(ext_json.read_text(encoding="utf-8"))
                addons = edata.get("addons") if isinstance(edata, dict) else None
                if isinstance(addons, list):
                    for addon in addons:
                        if (
                            isinstance(addon, dict)
                            and addon.get("id") == FIREFOX_EXTENSION_ID
                        ):
                            has_ext = True
                            ext_enabled = bool(
                                addon.get("active", True)
                                and not addon.get("userDisabled", False)
                                and not addon.get("appDisabled", False)
                                and not addon.get("softDisabled", False)
                            )
                            break
        # 仅以 extensions.json 或真实存在的扩展包 (.xpi / extensions/<id>) 为准；
        # browser-extension-data/<id> 为卸载后残留的历史存储目录，绝不能据此误判为已安装。
        if not has_ext and (
            (prof_path / "extensions" / f"{FIREFOX_EXTENSION_ID}.xpi").is_file()
            or (prof_path / "extensions" / FIREFOX_EXTENSION_ID).is_dir()
        ):
            has_ext = True
            ext_enabled = True

        if not has_ext:
            continue

        profile_key = f"firefox:{prof_name}"
        default_display = f"Firefox · {prof_name}"
        display_name = str(aliases.get(profile_key) or default_display)
        found.append(
            {
                "profile_key": profile_key,
                "browser": "firefox",
                "browser_name": "Mozilla Firefox",
                "profile_dir": prof_name,
                "profile_name": prof_name,
                "display_name": display_name,
                "gaia_email": "",
                "extension_installed": True,
                "extension_enabled": ext_enabled,
                "auto_launch": profile_key not in disabled,
                "instance_ids": _read_firefox_profile_instance_ids(prof_path),
            }
        )
    return found


def get_browsers_overview(runtime_state: RuntimeState | None = None) -> dict[str, Any]:
    """汇总本机已装扩展的浏览器配置、在线实例以及每个浏览器名下的号池账号。"""
    profiles = discover_extension_profiles()
    iid_to_profile: dict[str, dict[str, Any]] = {}
    for prof in profiles:
        for pid in prof.get("instance_ids") or []:
            iid_to_profile[str(pid)] = prof

    records = _load_instance_records()
    connected_map = {c["instance_id"]: c for c in get_connected_instances()}

    service = runtime_state.account_service if runtime_state else None
    all_accounts = service.list_accounts() if service is not None else []
    acc_by_id = {a.id: a for a in all_accounts}

    cookie_id_to_browser: dict[str, str] = {}
    instances_view: list[dict[str, Any]] = []

    # 先处理真实独立 instance_id，最后才处理历史 legacy "default"，防止旧标签覆盖真实配置名
    ordered_records = sorted(records.items(), key=lambda kv: kv[0] == "default")
    for iid, rec in ordered_records:
        mapped_prof = iid_to_profile.get(iid)
        label = (
            str(mapped_prof["display_name"])
            if mapped_prof is not None
            else str(rec.get("browser_label") or rec.get("browser_hint") or "浏览器")
        )
        cids = [str(c) for c in (rec.get("cookie_ids") or []) if c]
        aids = [str(a) for a in (rec.get("account_ids") or []) if a]
        matched_accounts = []
        for acc in all_accounts:
            if acc.id in aids or (acc.cookie_id and acc.cookie_id in cids):
                matched_accounts.append(
                    {
                        "id": acc.id,
                        "name": acc.name,
                        "email": acc.email,
                        "auth_user": acc.auth_user,
                        "tier": acc.tier,
                        "enabled": acc.enabled,
                        "cookie_id": acc.cookie_id,
                    }
                )
                if acc.cookie_id:
                    cookie_id_to_browser.setdefault(acc.cookie_id, label)
        for cid in cids:
            cookie_id_to_browser.setdefault(cid, label)

        live = connected_map.get(iid)
        instances_view.append(
            {
                "instance_id": iid,
                "browser_hint": rec.get("browser_hint")
                or (mapped_prof or {}).get("browser")
                or "edge",
                "browser_label": label,
                "connected": live is not None,
                "extension_version": (live or {}).get("extension_version"),
                "last_sync_at": rec.get("last_sync_at"),
                "cookie_ids": cids,
                "accounts": matched_accounts,
            }
        )

    # 补充刚连上但尚未推送过账号的新在线实例
    for iid, live in connected_map.items():
        if any(x["instance_id"] == iid for x in instances_view):
            continue
        mapped_prof = iid_to_profile.get(iid)
        label = (
            str(mapped_prof["display_name"])
            if mapped_prof is not None
            else str(live.get("browser_label") or "浏览器")
        )
        instances_view.append(
            {
                "instance_id": iid,
                "browser_hint": live.get("browser_hint")
                or (mapped_prof or {}).get("browser")
                or "edge",
                "browser_label": label,
                "connected": True,
                "extension_version": live.get("extension_version"),
                "last_sync_at": None,
                "cookie_ids": [],
                "accounts": [],
            }
        )

    # 给发现的本机配置文件精确关联对应的扩展实例与账号数
    for prof in profiles:
        b_type = prof["browser"]
        prof_iids = set(prof.get("instance_ids") or [])
        matching_insts = [
            inst for inst in instances_view if inst["instance_id"] in prof_iids
        ]
        if not matching_insts:
            matching_insts = [
                inst
                for inst in instances_view
                if inst["browser_hint"] == b_type
                and (
                    inst["browser_label"] == prof["display_name"]
                    or prof["profile_dir"] in str(inst["browser_label"])
                    or (
                        not prof_iids
                        and len([p for p in profiles if p["browser"] == b_type]) == 1
                    )
                )
            ]
        prof_accounts = []
        seen_aid: set[str] = set()
        for inst in matching_insts:
            for acc in inst["accounts"]:
                if acc["id"] not in seen_aid and acc["id"] in acc_by_id:
                    seen_aid.add(acc["id"])
                    prof_accounts.append(acc)
        prof["connected"] = any(inst["connected"] for inst in matching_insts)
        prof["instance_id"] = (
            next(
                (inst["instance_id"] for inst in matching_insts if inst["connected"]),
                None,
            )
            or (matching_insts[0]["instance_id"] if matching_insts else None)
            or (prof["instance_ids"][-1] if prof.get("instance_ids") else None)
        )
        prof["accounts"] = prof_accounts
        prof["account_count"] = len(prof_accounts)

    return {
        "profiles": profiles,
        "instances": instances_view,
        "cookie_id_to_browser": cookie_id_to_browser,
        "connected_count": len(connected_map),
    }


def build_account_pg_url(
    auth_user: str | None, *, page: str = "prompts/new_chat"
) -> str:
    """构造固定到指定登录索引的 AI Studio 页面 URL（例如 u/2）。"""
    u_index = str(auth_user or "0").strip() or "0"
    return f"https://aistudio.google.com/u/{u_index}/{page.lstrip('/')}"


def find_account_browser_profile(
    account_id: str,
    runtime_state: RuntimeState | None = None,
) -> dict[str, Any] | None:
    """找出号池账号或其 Cookie 组所属的真实浏览器配置文件。"""
    overview = get_browsers_overview(runtime_state)
    profiles = [
        prof for prof in (overview.get("profiles") or []) if isinstance(prof, dict)
    ]
    if not profiles:
        return None

    cookie_id: str | None = None
    service = runtime_state.account_service if runtime_state else None
    if service is not None:
        account = service.get_account(account_id)
        if account is not None:
            cookie_id = str(getattr(account, "cookie_id", "") or "") or None

    matched_iids: set[str] = set()
    for iid, rec in _load_instance_records().items():
        account_ids = {str(x) for x in (rec.get("account_ids") or []) if x}
        cookie_ids = {str(x) for x in (rec.get("cookie_ids") or []) if x}
        if account_id in account_ids or (cookie_id and cookie_id in cookie_ids):
            matched_iids.add(str(iid))

    candidates: list[tuple[int, int, dict[str, Any]]] = []
    for prof in profiles:
        profile_iids = {str(x) for x in (prof.get("instance_ids") or []) if x}
        if prof.get("instance_id"):
            profile_iids.add(str(prof["instance_id"]))
        exact_instance = bool(profile_iids & matched_iids)
        has_account = any(
            str(acc.get("id")) == str(account_id)
            for acc in (prof.get("accounts") or [])
            if isinstance(acc, dict)
        )
        if not exact_instance and not has_account:
            continue
        candidates.append(
            (
                0 if exact_instance else 1,
                0 if prof.get("connected") else 1,
                prof,
            )
        )
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2]


def open_account_in_bound_browser(
    *,
    account_id: str,
    auth_user: str | None,
    runtime_state: RuntimeState | None = None,
    page: str = "prompts/new_chat",
) -> dict[str, Any]:
    """在账号所属浏览器配置中打开该账号自己的 u/索引页面。"""
    profile = find_account_browser_profile(account_id, runtime_state)
    if profile is None:
        return {
            "ok": False,
            "account_id": account_id,
            "auth_user": str(auth_user or "0"),
            "error": (
                "未找到该账号绑定的浏览器配置，请先在 Cookies 页确认该账号所属浏览器"
                "已安装同步扩展并完成一次同步"
            ),
        }

    url = build_account_pg_url(auth_user, page=page)
    opened = open_pg_in_real_browser(
        url,
        preferred_browser=str(profile.get("browser") or "") or None,
        profile_dir=str(profile.get("profile_dir") or "") or None,
    )
    return {
        **opened,
        "ok": bool(opened.get("ok")),
        "account_id": account_id,
        "auth_user": str(auth_user or "0"),
        "profile_key": profile.get("profile_key"),
        "browser_label": profile.get("display_name"),
        "profile_dir": profile.get("profile_dir"),
        "url": url,
    }


def update_browser_profile_setting(
    profile_key: str,
    *,
    auto_launch: bool | None = None,
    display_name: str | None = None,
) -> dict[str, Any]:
    """在 Web 前台开启/关闭某个已装扩展浏览器的自动启动，或修改其别名。"""
    prefs = load_launcher_prefs()
    disabled = {str(x) for x in (prefs.get("disabled_profiles") or []) if x}
    aliases = dict(prefs.get("profile_aliases") or {})

    if auto_launch is True:
        disabled.discard(profile_key)
    elif auto_launch is False:
        disabled.add(profile_key)

    if display_name is not None:
        clean = display_name.strip()
        if clean:
            aliases[profile_key] = clean
        else:
            aliases.pop(profile_key, None)

    saved = save_launcher_prefs(
        {
            "disabled_profiles": sorted(disabled),
            "profile_aliases": aliases,
        }
    )
    return {
        "ok": True,
        "profile_key": profile_key,
        "disabled_profiles": saved.get("disabled_profiles", []),
        "profile_aliases": saved.get("profile_aliases", {}),
    }


def _validate_safe_pg_url(url: str | None) -> str:
    """严格校验浏览器启动 URL，仅允许 https://aistudio.google.com/...，杜绝命令/参数注入与任意程序执行。"""
    from urllib.parse import urlparse

    candidate = str(url or PG_URL).strip()
    if not candidate:
        return PG_URL
    if any(ch in candidate for ch in ("\r", "\n", "\x00")) or candidate.startswith("-"):
        raise ValueError("非法的浏览器启动地址")
    parsed = urlparse(candidate)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in (
        "aistudio.google.com",
        "accounts.google.com",
    ):
        raise ValueError(
            "仅允许打开 Google AI Studio (https://aistudio.google.com/) 页面"
        )
    return candidate


def _validate_safe_profile_dir(profile_dir: str | None) -> str | None:
    if not profile_dir:
        return None
    cleaned = str(profile_dir).strip()
    if not cleaned:
        return None
    forbidden_tokens = (
        "\r",
        "\n",
        "\x00",
        "/",
        "\\",
        "..",
        ":",
        '"',
        "'",
        ";",
        "|",
        "&",
        "$",
        "`",
        "<",
        ">",
        "*",
        "?",
    )
    if (
        cleaned.startswith("-")
        or any(tok in cleaned for tok in forbidden_tokens)
        or len(cleaned) > 128
    ):
        raise ValueError("非法的浏览器配置目录名")
    return cleaned


def open_pg_in_real_browser(
    url: str = PG_URL,
    *,
    preferred_browser: str | None = None,
    profile_dir: str | None = None,
) -> dict[str, Any]:
    """在用户自己的真实 Chrome / Edge / Firefox（指定配置）中打开 Google PG 页面。"""
    try:
        safe_url = _validate_safe_pg_url(url)
        safe_profile = _validate_safe_profile_dir(profile_dir)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    require_strict = bool(preferred_browser or safe_profile)
    exe, actual_family = find_real_browser_executable(
        preferred_browser, strict=require_strict
    )
    try:
        if exe and actual_family:
            is_firefox = actual_family == "firefox"
            args = [exe]
            if safe_profile:
                if is_firefox:
                    args.extend(["-P", safe_profile])
                else:
                    args.append(f"--profile-directory={safe_profile}")
            if is_firefox:
                args.extend(["-new-tab", safe_url])
            else:
                args.extend(["--", safe_url])
            subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return {
                "ok": True,
                "browser_exe": exe,
                "browser_family": actual_family,
                "profile_dir": safe_profile,
                "url": safe_url,
            }
        if require_strict:
            return {
                "ok": False,
                "error": (
                    f"未找到指定浏览器（{preferred_browser or '未知浏览器'}）的可执行文件，"
                    "已取消打开，避免落到系统默认浏览器的错误账号"
                ),
                "profile_dir": safe_profile,
                "url": safe_url,
            }
        if hasattr(os, "startfile"):
            os.startfile(safe_url)  # type: ignore[attr-defined]
            return {"ok": True, "browser_exe": "system-default", "url": safe_url}
        if sys.platform == "darwin" and shutil.which("open"):
            subprocess.Popen(
                ["open", safe_url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return {"ok": True, "browser_exe": "open", "url": safe_url}
        if shutil.which("xdg-open"):
            subprocess.Popen(
                ["xdg-open", safe_url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return {"ok": True, "browser_exe": "xdg-open", "url": safe_url}
        return {
            "ok": False,
            "error": "当前系统未找到 Chrome / Edge / Firefox 可执行文件",
        }
    except Exception as exc:
        return {"ok": False, "error": f"打开真实浏览器失败: {exc}"}


def launch_enabled_extension_browsers(url: str = PG_URL) -> dict[str, Any]:
    """启动全部已安装扩展且未在 Web 前台禁用的浏览器配置文件并打开 PG。"""
    profiles = discover_extension_profiles()
    launched: list[dict[str, Any]] = []
    skipped: list[str] = []
    for prof in profiles:
        if not prof.get("auto_launch", True) or prof.get("extension_enabled") is False:
            skipped.append(str(prof["profile_key"]))
            continue
        res = open_pg_in_real_browser(
            url,
            preferred_browser=str(prof["browser"]),
            profile_dir=str(prof["profile_dir"]),
        )
        launched.append({"profile_key": prof["profile_key"], **res})
    return {
        "ok": True,
        "launched": launched,
        "skipped": skipped,
        "total_profiles": len(profiles),
    }


__all__ = [
    "EXTENSION_ID",
    "FIREFOX_EXTENSION_ID",
    "PG_URL",
    "build_account_pg_url",
    "discover_extension_profiles",
    "find_account_browser_profile",
    "find_real_browser_executable",
    "get_browsers_overview",
    "get_connected_instances",
    "get_status",
    "import_all_from_extension",
    "is_connected",
    "launch_enabled_extension_browsers",
    "load_launcher_prefs",
    "mark_extension_seen",
    "notify_config_changed",
    "open_account_in_bound_browser",
    "open_firefox_debug_page",
    "open_pg_in_real_browser",
    "report_from_extension",
    "request_refresh",
    "save_launcher_prefs",
    "sync_pool_cookies_only",
    "update_browser_profile_setting",
    "wait_for_command",
]
