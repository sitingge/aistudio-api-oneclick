"""磁盘占用统计与安全清理模块（跨 Windows / Linux / macOS / Termux / Docker）。

设计目标：
1. **严格白名单保护**：绝不触碰 ``data/accounts/``、``config.yaml``、``.env``、``stats.json``、
   ``rotator_state.json``、``admin_access.json``、``launcher_prefs.json``、``update_state.json``、
   正在使用的 ``waa-signer`` / ``waa-signer.exe`` 与活跃账号指纹；
2. **启动自动静默维护**：服务启动时自动清理 100% 无风险死文件（热更新残留 ``*.old*``、
   非 Windows 平台多余的 ``waa-signer.exe``、超期孤儿临时文件、过期 WAA 解释器缓存与超额转储文件）；
3. **可视化一键瘦身**：提供按分类的精确占用统计与受控清理接口，供 Web 后台「系统设置」与
   Windows / Linux 引导控制台调用，帮助历史占用偏高的老用户一键释放数百 MB 至数 GB 空间。
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("storage.cleanup")

_INTERPRETER_KEEP_NEWEST = 8
_STALE_TMP_AGE_SECONDS = 300.0  # 5 分钟内新建的 .tmp.* 视为正在原子写，绝不误删
_STALE_BROKEN_AGE_SECONDS = 7 * 86400.0  # 7 天以上的 .broken-* 损坏备份
_STALE_SYS_TMP_AGE_SECONDS = 3600.0  # 1 小时以上中断残留的 aistudio_* 临时目录
_STALE_WORKER_AGE_SECONDS = 30 * 86400.0  # 30 天未访问的旧账号 worker 目录
_LOG_TRIM_THRESHOLD_BYTES = 1 * 1024 * 1024  # 1 MiB 以上才在手动清日志时裁剪 JSONL
_LOG_TRIM_KEEP_LINES = 100
_DESKTOP_LOG_MAX_BYTES = 2 * 1024 * 1024  # 虚拟桌面日志超过 2 MiB 自动截断

# 虚拟桌面浏览器可安全清理的一次性缓存子目录（严禁包含 Cookies / Login Data / Extensions / Preferences）
_BROWSER_DISPOSABLE_CACHE_RELS: tuple[tuple[str, ...], ...] = (
    ("Default", "Cache"),
    ("Default", "Code Cache"),
    ("Default", "GPUCache"),
    ("Default", "DawnCache"),
    ("Default", "DawnGraphiteCache"),
    ("Default", "DawnWebGPUCache"),
    ("Default", "Service Worker", "CacheStorage"),
    ("Default", "Service Worker", "ScriptCache"),
    ("GrShaderCache",),
    ("ShaderCache",),
    ("GraphiteDawnCache",),
    ("BrowserMetrics",),
    ("Crashpad",),
    ("cache2",),
    ("startupCache",),
    ("jumpListIconsRecentClosed",),
)

_SYS_TEMP_PREFIXES: tuple[str, ...] = (
    "aistudio_update_",
    "aistudio_uv_",
    "aistudio_browser_",
)

CATEGORY_META: dict[str, dict[str, Any]] = {
    "stale_signer_backups": {
        "label": "旧版签名器残留（*.old / 异平台二进制）",
        "description": "在线更新或重编留下的 waa-signer *.old 备份文件（每个约 40–50 MB），以及 Linux/macOS 下无用的 Windows .exe。",
        "recommended": True,
        "startup_auto": True,
        "risk": "safe",
    },
    "waa_build_deps": {
        "label": "本地编译工具链与构建缓存（waa-signer/.deps）",
        "description": "本项目编译 waa-signer 时下载到隔离目录的 Go、Zig、SpiderMonkey 静态库及临时构建缓存（常见占 600 MB – 2 GB）。安装或需重编更新时自动下载，编完及服务启动后自动清除，绝不触碰用户自装系统环境。",
        "recommended": True,
        "startup_auto": True,
        "risk": "reinstallable",
    },
    "request_dumps": {
        "label": "请求报文转储文件（dumps/）",
        "description": "开启「报文持久化保存」调试后留下的 JSON 请求/响应报文快照。",
        "recommended": True,
        "startup_auto": False,
        "risk": "safe",
    },
    "orphan_temp_files": {
        "label": "中断残留临时文件与过期损坏备份",
        "description": "原子写入/更新中途中断遗留的 .tmp.* 文件、系统临时目录过期更新包，以及 7 天前的 .broken-* 备份。",
        "recommended": True,
        "startup_auto": True,
        "risk": "safe",
    },
    "stale_waa_cache": {
        "label": "过期 WAA 解释器缓存与僵尸指纹目录",
        "description": "保留最新 8 个 Google WAA 解释器缓存与活跃账号指纹，仅清理更早的旧版本脚本及 30 天未访问的废弃 worker 目录。",
        "recommended": True,
        "startup_auto": True,
        "risk": "safe",
    },
    "rotated_logs": {
        "label": "历史滚动日志与超长审计裁剪",
        "description": "清理 gateway.log.1~3 历史滚动文件；若 errors.jsonl / access_audit.jsonl 超过 1 MB，则保留最近 100 条（不删除当前日志与账号数据）。",
        "recommended": True,
        "startup_auto": False,
        "risk": "safe",
    },
    "python_pycache": {
        "label": "Python 字节码与测试缓存（__pycache__）",
        "description": "src/、scripts/、tests/ 下的 __pycache__ 以及 .pytest_cache / .ruff_cache / .mypy_cache，下次启动按需自动重建。",
        "recommended": True,
        "startup_auto": False,
        "risk": "safe",
    },
    "linux_desktop_cache": {
        "label": "Linux 虚拟桌面浏览器缓存与超大日志",
        "description": "清理虚拟桌面浏览器（Chrome/Chromium/Firefox）的网页缓存、着色器缓存与崩溃报告（绝不删除 Cookie、登录态和已加载扩展），并截断超过 2 MB 的桌面日志。",
        "recommended": True,
        "startup_auto": False,
        "risk": "safe",
    },
}

CATEGORY_ORDER: tuple[str, ...] = tuple(CATEGORY_META.keys())


def format_bytes(num_bytes: int | float) -> str:
    """将字节数格式化为人类易读的 B / KB / MB / GB 字符串。"""
    val = max(0.0, float(num_bytes or 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} TB"


def _resolve_roots(
    root: Path | None = None,
    data_dir: Path | None = None,
) -> tuple[Path, Path]:
    if root is not None and data_dir is not None:
        return root.resolve(), data_dir.resolve()
    try:
        from aistudio_api.config import _PROJECT_ROOT, resolve_data_dir

        resolved_root = (root if root is not None else _PROJECT_ROOT).resolve()
        resolved_data = (
            data_dir if data_dir is not None else resolve_data_dir()
        ).resolve()
        return resolved_root, resolved_data
    except Exception:
        fallback_root = Path(__file__).resolve().parents[4]
        resolved_root = (root if root is not None else fallback_root).resolve()
        if data_dir is not None:
            resolved_data = data_dir.resolve()
        else:
            env_data = (os.getenv("AISTUDIO_DATA_DIR") or "").strip()
            resolved_data = (
                Path(env_data).expanduser().resolve()
                if env_data
                else (resolved_root / "data").resolve()
            )
        return resolved_root, resolved_data


def _safe_dir_stats(path: Path) -> tuple[int, int]:
    """统计目录实际字节数与文件数（绝不跟随符号链接）。"""
    if not path.exists() or path.is_symlink():
        return 0, 0
    if path.is_file():
        try:
            return path.stat().st_size, 1
        except OSError:
            return 0, 0
    total_bytes = 0
    file_count = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            total_bytes += entry.stat(follow_symlinks=False).st_size
                            file_count += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total_bytes, file_count


def _force_chmod_writable(path: Path) -> None:
    """清除只读位（Windows Go module cache / Linux 0444 文件），确保可安全删除。"""
    with contextlib.suppress(OSError):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)


def _safe_rmtree(path: Path) -> tuple[int, int, str | None]:
    """安全递归删除目录（绝不跟随符号链接，自动处理 Go 只读缓存文件）。返回 (bytes_freed, files_deleted, err)。"""
    if not path.exists() or path.is_symlink():
        return 0, 0, None
    sz, cnt = _safe_dir_stats(path)

    def _on_error(func: Any, fpath: str, _exc_info: Any) -> None:
        with contextlib.suppress(OSError):
            _force_chmod_writable(Path(fpath))
            func(fpath)

    try:
        shutil.rmtree(path, onerror=_on_error)
        return sz, cnt, None
    except OSError as exc:
        # 兜底：先递归给所有子项加写权限再删一次
        with contextlib.suppress(OSError):
            for dp, dns, fns in os.walk(path, topdown=False, followlinks=False):
                dp_p = Path(dp)
                for fn in fns:
                    fp = dp_p / fn
                    if not fp.is_symlink():
                        _force_chmod_writable(fp)
                        with contextlib.suppress(OSError):
                            fp.unlink()
                for dn in dns:
                    sub = dp_p / dn
                    if not sub.is_symlink():
                        _force_chmod_writable(sub)
                        with contextlib.suppress(OSError):
                            sub.rmdir()
            _force_chmod_writable(path)
            path.rmdir()
        if not path.exists():
            return sz, cnt, None
        rem_sz, rem_cnt = _safe_dir_stats(path)
        return max(0, sz - rem_sz), max(0, cnt - rem_cnt), str(exc)


def _safe_unlink(path: Path) -> tuple[int, int, str | None]:
    """安全删除单个常规文件（拒绝符号链接）。"""
    if not path.exists() or path.is_symlink() or not path.is_file():
        return 0, 0, None
    try:
        sz = path.stat().st_size
    except OSError:
        sz = 0
    try:
        path.unlink()
        return sz, 1, None
    except PermissionError:
        with contextlib.suppress(OSError):
            _force_chmod_writable(path)
            path.unlink()
            return sz, 1, None
        return 0, 0, f"文件被占用: {path.name}"
    except OSError as exc:
        return 0, 0, f"{path.name}: {exc}"


_BUILD_LOCK_FILENAME = ".building.lock"
_BUILD_LOCK_STALE_SECONDS = 1800.0  # 30 分钟以上无法确认存活的锁视为崩溃残留
_OWNED_DEPS_MARKER = ".aistudio_owned_deps"
_KNOWN_DEPS_DIR_NAMES: frozenset[str] = frozenset(
    {"tools", "spidermonkey", "_build_cache", "cache", "zig"}
)
_KNOWN_DEPS_FILE_NAMES: frozenset[str] = frozenset(
    {_BUILD_LOCK_FILENAME, _OWNED_DEPS_MARKER, "_goproxy_probe.tmp"}
)
_KNOWN_DEPS_FILE_SUFFIXES: tuple[str, ...] = (".tar.gz", ".tar.xz", ".zip", ".tmp")


def _is_pid_alive(pid: int) -> bool:
    """跨平台检查指定 PID 进程是否仍在运行。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            process_query_limited_info = 0x1000
            still_active = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(process_query_limited_info, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == still_active
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_build_lock_active(deps_dir: Path, *, now: float | None = None) -> bool:
    """检查 waa-signer/.deps/.building.lock 是否对应一个仍在运行的编译进程。"""
    lock_file = deps_dir / _BUILD_LOCK_FILENAME
    if not lock_file.is_file() or lock_file.is_symlink():
        return False
    now_ts = time.time() if now is None else now
    pid: int | None = None
    lock_ts: float | None = None
    with contextlib.suppress(OSError):
        for raw in lock_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if line.startswith("pid="):
                with contextlib.suppress(ValueError):
                    pid = int(line.split("=", 1)[1].strip())
            elif line.startswith("ts="):
                with contextlib.suppress(ValueError):
                    lock_ts = float(line.split("=", 1)[1].strip())
            elif line.isdigit() and pid is None:
                pid = int(line)
        if lock_ts is None:
            lock_ts = lock_file.stat().st_mtime
    if pid is not None:
        return _is_pid_alive(pid)
    if lock_ts is not None and (now_ts - lock_ts) < _BUILD_LOCK_STALE_SECONDS:
        return True
    return False


def _has_ready_native_signer(root: Path) -> bool:
    """确认当前平台的 waa-signer 主二进制已经存在且完整（未编好前绝不自动删 .deps）。"""
    bin_dir = root / "waa-signer" / "bin"
    target = bin_dir / ("waa-signer.exe" if sys.platform == "win32" else "waa-signer")
    if not target.is_file() or target.is_symlink():
        return False
    try:
        if target.stat().st_size < 1024:
            return False
    except OSError:
        return False
    if sys.platform != "win32" and not os.access(target, os.X_OK):
        return False
    return True


def _can_auto_clean_build_deps(root: Path, *, now: float | None = None) -> tuple[bool, str]:
    """判断是否允许在服务启动后自动清理本项目自己的 waa-signer/.deps。"""
    if (os.getenv("AISTUDIO_KEEP_BUILD_DEPS") or "").strip() == "1":
        return False, "keep_env"
    deps_dir = root / "waa-signer" / ".deps"
    if not deps_dir.exists() or not deps_dir.is_dir() or deps_dir.is_symlink():
        return False, "missing"
    try:
        if not deps_dir.resolve().is_relative_to(root.resolve()):
            return False, "outside_root"
    except OSError:
        return False, "resolve_error"
    if not _has_ready_native_signer(root):
        return False, "signer_not_ready"
    if _is_build_lock_active(deps_dir, now=now):
        return False, "build_in_progress"
    return True, "ok"


def _collect_owned_build_deps_entries(
    deps_dir: Path,
) -> tuple[list[Path], list[Path], list[Path]]:
    """分类列出 waa-signer/.deps 内条目，返回 (可清理白名单项, 符号链接项, 未知用户项)。"""
    owned: list[Path] = []
    symlinks: list[Path] = []
    unknown: list[Path] = []
    if not deps_dir.exists() or deps_dir.is_symlink() or not deps_dir.is_dir():
        return owned, symlinks, unknown
    for entry in sorted(deps_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.is_symlink():
            symlinks.append(entry)
            continue
        name_low = entry.name.lower()
        is_known_dir = entry.is_dir() and name_low in _KNOWN_DEPS_DIR_NAMES
        is_known_file = entry.is_file() and (
            name_low in _KNOWN_DEPS_FILE_NAMES
            or name_low.endswith(_KNOWN_DEPS_FILE_SUFFIXES)
        )
        if is_known_dir or is_known_file:
            owned.append(entry)
        else:
            unknown.append(entry)
    return owned, symlinks, unknown


def _clean_owned_build_deps(
    root: Path, *, force_all: bool = False, now: float | None = None
) -> tuple[int, int, list[str]]:
    """安全清理本项目自己的 waa-signer/.deps（绝不跟随符号链接、绝不误删未知用户自放文件）。"""
    deps_dir = root / "waa-signer" / ".deps"
    if not deps_dir.exists() or deps_dir.is_symlink() or not deps_dir.is_dir():
        return 0, 0, []
    try:
        if not deps_dir.resolve().is_relative_to(root.resolve()):
            return 0, 0, ["waa-signer/.deps 指向项目外部路径，已拒绝清理"]
    except OSError as exc:
        return 0, 0, [f"waa-signer/.deps: {exc}"]

    if _is_build_lock_active(deps_dir, now=now):
        return 0, 0, ["检测到 waa-signer 正在编译中（.building.lock 活跃），已跳过清理 .deps"]

    owned, symlinks, unknown = _collect_owned_build_deps_entries(deps_dir)
    freed = 0
    deleted = 0
    warnings: list[str] = []
    has_kept_entry = bool(symlinks) or (bool(unknown) and not force_all)

    for link in symlinks:
        warnings.append(f"跳过符号链接以保护外部环境: waa-signer/.deps/{link.name}")

    targets = list(owned) + (list(unknown) if force_all else [])
    for entry in targets:
        if entry.is_dir():
            sz, cnt, err = _safe_rmtree(entry)
            freed += sz
            deleted += cnt
            if err:
                warnings.append(f"waa-signer/.deps/{entry.name}: {err}")
        elif entry.is_file():
            sz, cnt, err = _safe_unlink(entry)
            freed += sz
            deleted += cnt
            if err:
                warnings.append(f"waa-signer/.deps/{entry.name}: {err}")

    if not has_kept_entry and not warnings:
        with contextlib.suppress(OSError):
            if not any(deps_dir.iterdir()):
                deps_dir.rmdir()
    return freed, deleted, warnings


def _is_protected_file(path: Path, root: Path, data_dir: Path) -> bool:
    """双重防线：确认路径绝不属于核心用户数据或正在使用的主二进制。"""
    try:
        resolved = path.resolve()
    except OSError:
        return True
    accounts_dir = (data_dir / "accounts").resolve()
    if resolved == accounts_dir or resolved.is_relative_to(accounts_dir):
        return True
    protected_exact = {
        (root / "config.yaml").resolve(),
        (root / ".env").resolve(),
        (data_dir / "config.yaml").resolve(),
        (data_dir / "stats.json").resolve(),
        (data_dir / "rotator_state.json").resolve(),
        (data_dir / "admin_access.json").resolve(),
        (data_dir / "launcher_prefs.json").resolve(),
        (data_dir / "update_state.json").resolve(),
        (data_dir / "initial_admin_password.txt").resolve(),
        (data_dir / "browser_env_cache.json").resolve(),
        (data_dir / "gateway.log").resolve(),
        (root / "waa-signer" / "bin" / "waa-signer").resolve(),
    }
    if sys.platform == "win32":
        protected_exact.add((root / "waa-signer" / "bin" / "waa-signer.exe").resolve())
    if resolved in protected_exact:
        return True
    if resolved.parent == root and resolved.name.lower().startswith(".env.") and resolved.name.lower() != ".env.example":
        return True
    return False


def _discover_linux_desktop_dirs(data_dir: Path) -> list[Path]:
    """定位 Linux 虚拟桌面目录（不扫描无关用户目录）。"""
    if not sys.platform.startswith("linux"):
        return []
    candidates: list[Path] = []
    prefs_file = data_dir / "launcher_prefs.json"
    if prefs_file.is_file():
        with contextlib.suppress(Exception):
            prefs = json.loads(prefs_file.read_text(encoding="utf-8"))
            saved_dir = str(prefs.get("browser_install_dir") or "").strip()
            if saved_dir:
                candidates.append(Path(saved_dir) / "desktop")
    candidates.append(Path.home() / "aistudio-linux-desktop")
    candidates.append(Path("/opt/aistudio-browser/desktop"))

    seen: set[str] = set()
    found: list[Path] = []
    for cand in candidates:
        if not cand.is_dir() or cand.is_symlink():
            continue
        if not ((cand / "profile").is_dir() or (cand / "start-desktop.sh").is_file()):
            continue
        key = str(cand.resolve())
        if key not in seen:
            seen.add(key)
            found.append(cand)
    return found


def _collect_stale_signer_backups(root: Path) -> list[Path]:
    targets: list[Path] = []
    bin_dir = root / "waa-signer" / "bin"
    if bin_dir.is_dir() and not bin_dir.is_symlink():
        native_unix = bin_dir / "waa-signer"
        has_native_unix = (
            sys.platform != "win32"
            and native_unix.is_file()
            and os.access(native_unix, os.X_OK)
        )
        for item in sorted(bin_dir.iterdir()):
            if item.is_symlink() or not item.is_file():
                continue
            name_low = item.name.lower()
            if (
                name_low.endswith(".old")
                or ".old." in name_low
                or name_low.endswith(".tmp")
            ):
                targets.append(item)
            elif has_native_unix and name_low in ("waa-signer.exe",):
                targets.append(item)
    root_old = root / ".waa-signer-running.old"
    if root_old.is_file() and not root_old.is_symlink():
        targets.append(root_old)
    return targets


def _collect_orphan_temp_files(
    data_dir: Path,
    *,
    now: float | None = None,
    include_system_tmp: bool = True,
) -> tuple[list[Path], list[Path]]:
    """返回 (可删文件列表, 可删临时目录列表)。"""
    now_ts = time.time() if now is None else now
    files: list[Path] = []
    dirs: list[Path] = []
    if data_dir.is_dir() and not data_dir.is_symlink():
        for item in data_dir.rglob("*"):
            if item.is_symlink() or not item.is_file():
                continue
            name = item.name
            try:
                mtime = item.stat().st_mtime
            except OSError:
                continue
            if (
                ".tmp." in name
                or (name.startswith(".") and name.endswith(".tmp"))
            ) and (now_ts - mtime) >= _STALE_TMP_AGE_SECONDS:
                files.append(item)
            elif ".broken-" in name and (now_ts - mtime) >= _STALE_BROKEN_AGE_SECONDS:
                files.append(item)
    if include_system_tmp:
        sys_tmp = Path(tempfile.gettempdir())
        if sys_tmp.is_dir():
            with contextlib.suppress(OSError):
                for entry in sys_tmp.iterdir():
                    if entry.is_symlink() or not entry.is_dir():
                        continue
                    if not entry.name.startswith(_SYS_TEMP_PREFIXES):
                        continue
                    try:
                        mtime = entry.stat().st_mtime
                    except OSError:
                        continue
                    if (now_ts - mtime) >= _STALE_SYS_TMP_AGE_SECONDS:
                        dirs.append(entry)
    return files, dirs


def _collect_stale_waa_cache(
    data_dir: Path, *, now: float | None = None
) -> tuple[list[Path], list[Path]]:
    """返回 (过期解释器 JS 文件列表, 30 天未访问的废弃 worker 目录列表)。"""
    now_ts = time.time() if now is None else now
    workers_dir = data_dir / "waa_workers"
    old_interps: list[Path] = []
    old_workers: list[Path] = []
    if not workers_dir.is_dir() or workers_dir.is_symlink():
        return old_interps, old_workers

    interp_dir = workers_dir / ".waa-interpreters"
    if interp_dir.is_dir() and not interp_dir.is_symlink():
        js_files: list[tuple[float, Path]] = []
        for item in interp_dir.iterdir():
            if item.is_symlink() or not item.is_file() or item.suffix.lower() != ".js":
                continue
            with contextlib.suppress(OSError):
                js_files.append((item.stat().st_mtime, item))
        js_files.sort(key=lambda pair: pair[0], reverse=True)
        for _mtime, path in js_files[_INTERPRETER_KEEP_NEWEST:]:
            old_interps.append(path)

    for entry in workers_dir.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            continue
        if not entry.name.startswith("acc_"):
            continue
        latest_mtime = 0.0
        with contextlib.suppress(OSError):
            latest_mtime = entry.stat().st_mtime
            for sub in entry.rglob("*"):
                if not sub.is_symlink():
                    latest_mtime = max(latest_mtime, sub.stat().st_mtime)
        if latest_mtime > 0 and (now_ts - latest_mtime) >= _STALE_WORKER_AGE_SECONDS:
            old_workers.append(entry)

    return old_interps, old_workers


def _collect_dump_files(root: Path, data_dir: Path) -> list[Path]:
    files: list[Path] = []
    seen: set[str] = set()
    for folder in (root / "dumps", data_dir / "dumps"):
        if not folder.is_dir() or folder.is_symlink():
            continue
        key = str(folder.resolve())
        if key in seen:
            continue
        seen.add(key)
        for item in sorted(folder.iterdir()):
            if item.is_symlink() or not item.is_file():
                continue
            if item.suffix.lower() == ".json":
                files.append(item)
    return files


def _collect_python_pycache(root: Path) -> list[Path]:
    dirs: list[Path] = []
    for top_cache in (".pytest_cache", ".ruff_cache", ".mypy_cache"):
        p = root / top_cache
        if p.is_dir() and not p.is_symlink():
            dirs.append(p)
    for managed in ("src", "scripts", "tests"):
        base = root / managed
        if not base.is_dir() or base.is_symlink():
            continue
        for dp, dns, _fns in os.walk(base, followlinks=False):
            kept: list[str] = []
            for d in dns:
                if d == "__pycache__":
                    sub = Path(dp) / d
                    if not sub.is_symlink():
                        dirs.append(sub)
                else:
                    kept.append(d)
            dns[:] = kept
    return dirs


def _collect_rotated_logs(data_dir: Path) -> tuple[list[Path], list[Path]]:
    """返回 (gateway.log.* 滚动归档文件列表, 超过裁剪阈值的 JSONL 文件列表)。"""
    rotated: list[Path] = []
    trimmable: list[Path] = []
    if not data_dir.is_dir() or data_dir.is_symlink():
        return rotated, trimmable
    for item in sorted(data_dir.iterdir()):
        if item.is_symlink() or not item.is_file():
            continue
        if item.name.startswith("gateway.log."):
            rotated.append(item)
    for name in ("errors.jsonl", "access_audit.jsonl"):
        p = data_dir / name
        if p.is_file() and not p.is_symlink():
            with contextlib.suppress(OSError):
                if p.stat().st_size > _LOG_TRIM_THRESHOLD_BYTES:
                    trimmable.append(p)
    return rotated, trimmable


def _collect_linux_desktop_caches(data_dir: Path) -> tuple[list[Path], list[Path]]:
    """返回 (可删浏览器缓存目录列表, 超过 2 MB 的虚拟桌面日志列表)。"""
    cache_dirs: list[Path] = []
    large_logs: list[Path] = []
    for desk in _discover_linux_desktop_dirs(data_dir):
        profile = desk / "profile"
        if profile.is_dir() and not profile.is_symlink():
            for rel_parts in _BROWSER_DISPOSABLE_CACHE_RELS:
                cand = profile.joinpath(*rel_parts)
                if cand.is_dir() and not cand.is_symlink():
                    cache_dirs.append(cand)
        logs_dir = desk / "logs"
        if logs_dir.is_dir() and not logs_dir.is_symlink():
            for lf in logs_dir.iterdir():
                if lf.is_symlink() or not lf.is_file() or lf.suffix.lower() != ".log":
                    continue
                with contextlib.suppress(OSError):
                    if lf.stat().st_size > _DESKTOP_LOG_MAX_BYTES:
                        large_logs.append(lf)
    return cache_dirs, large_logs


def _trim_jsonl_file(path: Path, keep_lines: int = _LOG_TRIM_KEEP_LINES) -> tuple[int, str | None]:
    """保留 JSONL 最后 N 行并原子回写（自动协同对应模块锁防并发竞争），返回释放字节数。"""
    from aistudio_api.infrastructure.utils.common import atomic_write_text

    mod_lock = None
    if path.name == "errors.jsonl":
        with contextlib.suppress(Exception):
            from aistudio_api.infrastructure.utils import error_log

            mod_lock = getattr(error_log, "_lock", None)
    elif path.name == "access_audit.jsonl":
        with contextlib.suppress(Exception):
            from aistudio_api.infrastructure.utils import access_audit

            mod_lock = getattr(access_audit, "_lock", None)

    ctx = mod_lock if mod_lock is not None else contextlib.nullcontext()
    try:
        with ctx:
            before = path.stat().st_size
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            keep = [ln for ln in lines[-keep_lines:] if ln.strip()]
            content = ("\n".join(keep) + "\n") if keep else ""
            atomic_write_text(path, content, mode=0o600)
            after = path.stat().st_size
            return max(0, before - after), None
    except OSError as exc:
        return 0, f"{path.name}: {exc}"


def _truncate_log_tail(path: Path, keep_bytes: int = 256 * 1024) -> tuple[int, str | None]:
    """将超大桌面日志文件截断保留尾部（避免直接删文件导致已打开句柄继续占空间）。"""
    try:
        before = path.stat().st_size
        if before <= keep_bytes:
            return 0, None
        with path.open("rb") as rf:
            rf.seek(max(0, before - keep_bytes))
            tail = rf.read()
        nl = tail.find(b"\n")
        if nl != -1 and nl + 1 < len(tail):
            tail = tail[nl + 1 :]
        with path.open("wb") as wf:
            wf.write(tail)
        after = path.stat().st_size
        return max(0, before - after), None
    except OSError as exc:
        return 0, f"{path.name}: {exc}"


def inspect_storage(
    root: Path | None = None,
    data_dir: Path | None = None,
    *,
    include_system_tmp: bool = True,
) -> dict[str, Any]:
    """统计当前项目各模块磁盘占用与可安全回收空间（只读，不修改任何文件）。"""
    proj_root, resolved_data = _resolve_roots(root, data_dir)

    # 1. 可清理分类统计
    categories: list[dict[str, Any]] = []
    reclaimable_total = 0

    def _add_cat(cat_id: str, total_bytes: int, item_count: int) -> None:
        nonlocal reclaimable_total
        meta = CATEGORY_META[cat_id]
        reclaimable_total += total_bytes
        categories.append(
            {
                "id": cat_id,
                "label": meta["label"],
                "description": meta["description"],
                "bytes": total_bytes,
                "size_text": format_bytes(total_bytes),
                "item_count": item_count,
                "recommended": bool(meta["recommended"]),
                "startup_auto": bool(meta["startup_auto"]),
                "risk": meta["risk"],
            }
        )

    # stale_signer_backups
    stale_bins = _collect_stale_signer_backups(proj_root)
    b_sz = sum(_safe_dir_stats(p)[0] for p in stale_bins)
    _add_cat("stale_signer_backups", b_sz, len(stale_bins))

    # waa_build_deps（仅统计属于本项目白名单的隔离构建工具链与缓存，跳过符号链接及未知用户自放文件）
    deps_dir = proj_root / "waa-signer" / ".deps"
    owned_deps, _dep_links, _dep_unknown = _collect_owned_build_deps_entries(deps_dir)
    d_sz = 0
    d_cnt = 0
    for entry in owned_deps:
        s, c = _safe_dir_stats(entry)
        d_sz += s
        d_cnt += c
    _add_cat("waa_build_deps", d_sz, d_cnt)

    # request_dumps
    dump_files = _collect_dump_files(proj_root, resolved_data)
    dump_sz = sum(_safe_dir_stats(p)[0] for p in dump_files)
    _add_cat("request_dumps", dump_sz, len(dump_files))

    # orphan_temp_files
    tmp_files, tmp_dirs = _collect_orphan_temp_files(
        resolved_data, include_system_tmp=include_system_tmp
    )
    t_sz = sum(_safe_dir_stats(p)[0] for p in tmp_files) + sum(
        _safe_dir_stats(p)[0] for p in tmp_dirs
    )
    _add_cat("orphan_temp_files", t_sz, len(tmp_files) + len(tmp_dirs))

    # stale_waa_cache
    old_interps, old_workers = _collect_stale_waa_cache(resolved_data)
    w_sz = sum(_safe_dir_stats(p)[0] for p in old_interps) + sum(
        _safe_dir_stats(p)[0] for p in old_workers
    )
    _add_cat("stale_waa_cache", w_sz, len(old_interps) + len(old_workers))

    # rotated_logs
    rot_logs, trim_logs = _collect_rotated_logs(resolved_data)
    l_sz = sum(_safe_dir_stats(p)[0] for p in rot_logs) + sum(
        max(0, _safe_dir_stats(p)[0] - 256 * 1024) for p in trim_logs
    )
    _add_cat("rotated_logs", l_sz, len(rot_logs) + len(trim_logs))

    # python_pycache
    py_caches = _collect_python_pycache(proj_root)
    pc_sz = 0
    pc_cnt = 0
    for p in py_caches:
        s, c = _safe_dir_stats(p)
        pc_sz += s
        pc_cnt += c
    _add_cat("python_pycache", pc_sz, pc_cnt)

    # linux_desktop_cache (仅在 Linux 且检测到虚拟桌面时展示，避免在 Windows 困惑)
    desk_caches, desk_logs = _collect_linux_desktop_caches(resolved_data)
    if sys.platform.startswith("linux") and (
        desk_caches or desk_logs or _discover_linux_desktop_dirs(resolved_data)
    ):
        dk_sz = sum(_safe_dir_stats(p)[0] for p in desk_caches) + sum(
            max(0, _safe_dir_stats(p)[0] - 256 * 1024) for p in desk_logs
        )
        dk_cnt = sum(_safe_dir_stats(p)[1] for p in desk_caches) + len(desk_logs)
        _add_cat("linux_desktop_cache", dk_sz, dk_cnt)

    # 2. 只读结构拆分（让用户明白为什么项目本身占 ~80–100 MB）
    signer_bin_sz = 0
    for bname in ("waa-signer", "waa-signer.exe"):
        bp = proj_root / "waa-signer" / "bin" / bname
        if bp.is_file() and not bp.is_symlink():
            signer_bin_sz += _safe_dir_stats(bp)[0]
    venv_sz, _ = _safe_dir_stats(proj_root / ".venv")
    data_sz, _ = _safe_dir_stats(resolved_data)
    web_nm_sz, _ = _safe_dir_stats(proj_root / "web" / "node_modules")
    src_sz = (
        _safe_dir_stats(proj_root / "src")[0]
        + _safe_dir_stats(proj_root / "extension")[0]
        + _safe_dir_stats(proj_root / "extension-firefox")[0]
        + _safe_dir_stats(proj_root / "scripts")[0]
    )
    total_project_bytes, total_project_files = _safe_dir_stats(proj_root)
    if not resolved_data.is_relative_to(proj_root):
        total_project_bytes += data_sz

    breakdown = [
        {
            "id": "signer_binary",
            "label": "WAA 本地签名器（内置 SpiderMonkey 引擎）",
            "bytes": signer_bin_sz,
            "size_text": format_bytes(signer_bin_sz),
        },
        {
            "id": "python_venv",
            "label": "Python 独立运行环境（.venv）",
            "bytes": venv_sz,
            "size_text": format_bytes(venv_sz),
        },
        {
            "id": "runtime_data",
            "label": "账号凭据、统计与运行日志（data/）",
            "bytes": data_sz,
            "size_text": format_bytes(data_sz),
        },
        {
            "id": "source_and_assets",
            "label": "主程序源码、前端静态资源与浏览器扩展",
            "bytes": src_sz,
            "size_text": format_bytes(src_sz),
        },
    ]
    if web_nm_sz > 0:
        breakdown.append(
            {
                "id": "web_node_modules",
                "label": "前端源码开发依赖（web/node_modules，运行不需要）",
                "bytes": web_nm_sz,
                "size_text": format_bytes(web_nm_sz),
            }
        )

    # 磁盘所在分区剩余空间
    disk_free_bytes = 0
    disk_total_bytes = 0
    with contextlib.suppress(OSError):
        du = shutil.disk_usage(proj_root)
        disk_free_bytes = du.free
        disk_total_bytes = du.total

    return {
        "ok": True,
        "platform": sys.platform,
        "project_root": str(proj_root),
        "data_dir": str(resolved_data),
        "total_bytes": total_project_bytes,
        "total_size_text": format_bytes(total_project_bytes),
        "total_files": total_project_files,
        "reclaimable_bytes": reclaimable_total,
        "reclaimable_size_text": format_bytes(reclaimable_total),
        "disk_free_bytes": disk_free_bytes,
        "disk_free_text": format_bytes(disk_free_bytes),
        "disk_total_bytes": disk_total_bytes,
        "disk_total_text": format_bytes(disk_total_bytes),
        "categories": categories,
        "breakdown": breakdown,
        "checked_at": time.time(),
        "checked_at_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
    }


def cleanup_storage(
    categories: list[str] | None = None,
    *,
    root: Path | None = None,
    data_dir: Path | None = None,
    include_system_tmp: bool = True,
) -> dict[str, Any]:
    """按白名单分类执行安全清理，绝不触碰账号 Cookie、config.yaml、统计与运行中主程序。"""
    proj_root, resolved_data = _resolve_roots(root, data_dir)

    if categories is None:
        selected = [cid for cid in CATEGORY_ORDER if CATEGORY_META[cid]["recommended"]]
    else:
        invalid = [c for c in categories if c not in CATEGORY_META]
        if invalid:
            raise ValueError(f"包含不支持的清理分类: {', '.join(invalid)}")
        selected = list(dict.fromkeys(categories))

    freed_total = 0
    deleted_items = 0
    warnings: list[str] = []
    details: dict[str, dict[str, Any]] = {}

    for cid in selected:
        cat_freed = 0
        cat_deleted = 0

        if cid == "stale_signer_backups":
            for fp in _collect_stale_signer_backups(proj_root):
                if _is_protected_file(fp, proj_root, resolved_data):
                    continue
                sz, cnt, err = _safe_unlink(fp)
                cat_freed += sz
                cat_deleted += cnt
                if err:
                    warnings.append(err)

        elif cid == "waa_build_deps":
            sz, cnt, cat_warns = _clean_owned_build_deps(proj_root, force_all=False)
            cat_freed += sz
            cat_deleted += cnt
            warnings.extend(cat_warns)

        elif cid == "request_dumps":
            for fp in _collect_dump_files(proj_root, resolved_data):
                if _is_protected_file(fp, proj_root, resolved_data):
                    continue
                sz, cnt, err = _safe_unlink(fp)
                cat_freed += sz
                cat_deleted += cnt
                if err:
                    warnings.append(err)

        elif cid == "orphan_temp_files":
            t_files, t_dirs = _collect_orphan_temp_files(
                resolved_data, include_system_tmp=include_system_tmp
            )
            for fp in t_files:
                if _is_protected_file(fp, proj_root, resolved_data):
                    continue
                sz, cnt, err = _safe_unlink(fp)
                cat_freed += sz
                cat_deleted += cnt
                if err:
                    warnings.append(err)
            for dp in t_dirs:
                sz, cnt, err = _safe_rmtree(dp)
                cat_freed += sz
                cat_deleted += cnt
                if err:
                    warnings.append(f"{dp.name}: {err}")

        elif cid == "stale_waa_cache":
            old_interps, old_workers = _collect_stale_waa_cache(resolved_data)
            for fp in old_interps:
                if _is_protected_file(fp, proj_root, resolved_data):
                    continue
                sz, cnt, err = _safe_unlink(fp)
                cat_freed += sz
                cat_deleted += cnt
                if err:
                    warnings.append(err)
            for dp in old_workers:
                sz, cnt, err = _safe_rmtree(dp)
                cat_freed += sz
                cat_deleted += cnt
                if err:
                    warnings.append(f"{dp.name}: {err}")

        elif cid == "rotated_logs":
            rot_logs, trim_logs = _collect_rotated_logs(resolved_data)
            for fp in rot_logs:
                if _is_protected_file(fp, proj_root, resolved_data):
                    continue
                sz, cnt, err = _safe_unlink(fp)
                cat_freed += sz
                cat_deleted += cnt
                if err:
                    warnings.append(err)
            for jp in trim_logs:
                sz, err = _trim_jsonl_file(jp, keep_lines=_LOG_TRIM_KEEP_LINES)
                if sz > 0:
                    cat_freed += sz
                    cat_deleted += 1
                if err:
                    warnings.append(err)

        elif cid == "python_pycache":
            for dp in _collect_python_pycache(proj_root):
                sz, cnt, err = _safe_rmtree(dp)
                cat_freed += sz
                cat_deleted += cnt
                if err:
                    warnings.append(f"{dp.name}: {err}")

        elif cid == "linux_desktop_cache":
            desk_caches, desk_logs = _collect_linux_desktop_caches(resolved_data)
            for dp in desk_caches:
                sz, cnt, err = _safe_rmtree(dp)
                cat_freed += sz
                cat_deleted += cnt
                if err:
                    warnings.append(f"{dp.name}: {err}")
            for lf in desk_logs:
                sz, err = _truncate_log_tail(lf)
                if sz > 0:
                    cat_freed += sz
                    cat_deleted += 1
                if err:
                    warnings.append(err)

        freed_total += cat_freed
        deleted_items += cat_deleted
        details[cid] = {
            "freed_bytes": cat_freed,
            "freed_text": format_bytes(cat_freed),
            "deleted_items": cat_deleted,
        }

    snapshot = inspect_storage(
        proj_root, resolved_data, include_system_tmp=include_system_tmp
    )
    return {
        "ok": True,
        "categories": selected,
        "freed_bytes": freed_total,
        "freed_text": format_bytes(freed_total),
        "deleted_items": deleted_items,
        "details": details,
        "warnings": warnings,
        "storage": snapshot,
    }


def run_startup_storage_maintenance(
    root: Path | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """服务启动后静默安全清理（清理 *.old*、过期临时文件、旧解释器缓存，以及已编好签名器后的本项目 .deps）。"""
    proj_root, resolved_data = _resolve_roots(root, data_dir)
    auto_cats = [
        cid
        for cid in CATEGORY_ORDER
        if CATEGORY_META[cid]["startup_auto"] and cid != "waa_build_deps"
    ]
    can_clean_deps, _reason = _can_auto_clean_build_deps(proj_root)
    if can_clean_deps:
        auto_cats.append("waa_build_deps")
    res = cleanup_storage(auto_cats, root=proj_root, data_dir=resolved_data)
    # 若历史上开启过 dumps/ 导致文件数或体积超出上限，启动时也执行一次滚动裁剪
    with contextlib.suppress(Exception):
        from aistudio_api.infrastructure.utils.logger import prune_dump_dir

        prune_dump_dir()
    if res.get("freed_bytes", 0) > 0:
        logger.info(
            "启动存储自动维护完成: 已释放 %s (%d 项残留)",
            res["freed_text"],
            res["deleted_items"],
        )
    return res


def main(argv: list[str] | None = None) -> int:
    """命令行入口：供 Windows/Linux 引导控制台直接以 JSON 调用，避免管道传脚本受编码 BOM 干扰。"""
    import argparse

    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="aistudio-api storage inspect & cleanup")
    parser.add_argument("action", choices=("inspect", "cleanup"))
    parser.add_argument("--root", default="", help="Project root directory")
    parser.add_argument("--data-dir", default="", help="Data directory override")
    parser.add_argument(
        "--categories",
        default="",
        help="Comma-separated category IDs for cleanup (default: all recommended)",
    )
    args = parser.parse_args(argv)

    root_path = Path(args.root).resolve() if args.root else None
    data_path = Path(args.data_dir).resolve() if args.data_dir else None

    if args.action == "inspect":
        result = inspect_storage(root=root_path, data_dir=data_path)
    else:
        cats = [c.strip() for c in args.categories.split(",") if c.strip()] or None
        result = cleanup_storage(cats, root=root_path, data_dir=data_path)

    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


__all__ = [
    "CATEGORY_META",
    "CATEGORY_ORDER",
    "cleanup_storage",
    "format_bytes",
    "inspect_storage",
    "main",
    "run_startup_storage_maintenance",
]


if __name__ == "__main__":
    raise SystemExit(main())
