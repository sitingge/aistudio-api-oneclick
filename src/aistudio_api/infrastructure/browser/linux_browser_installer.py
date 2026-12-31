"""跨平台浏览器环境检测缓存（仅启动/更新/手动触发）与 Linux 自定义路径浏览器安装器。

设计原则：
1. 浏览器检测只在「服务启动」、「更新完成后」、「用户手动点击刷新」三个时机执行，
   结果缓存在 ``data/browser_env_cache.json``，绝不后台高频轮询；
2. 只有在用户明确触发安装时才执行下载/安装，并允许自定义安装路径（严格校验防越界）；
3. 支持所有常见 Linux 发行版（Debian/Ubuntu、RHEL/CentOS/Fedora、Arch、Alpine 等）及
   x86_64 / aarch64：优先使用原生非 snap 包管理器，无可用原生包或指定自定义用户目录时
   自动下载官方独立压缩包（Mozilla Firefox 官方 tarball / Google Chrome for Testing）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import platform
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from aistudio_api.infrastructure.utils.common import atomic_write_json
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("browser.installer")

DEFAULT_LINUX_INSTALL_DIR = "/opt/aistudio-browser"
_CACHE_FILENAME = "browser_env_cache.json"
_LOCK = threading.Lock()
_INSTALL_LOCK: asyncio.Lock | None = None
_INSTALL_LOCK_LOOP: asyncio.AbstractEventLoop | None = None
_MEM_CACHE: dict[str, Any] | None = None

_FORBIDDEN_DIRS: frozenset[str] = frozenset(
    {
        "/",
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/lib",
        "/lib32",
        "/lib64",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/sys",
        "/tmp",
        "/usr",
        "/usr/bin",
        "/usr/lib",
        "/usr/local",
        "/var",
        "/var/tmp",
    }
)
_SAFE_PATH_RE = re.compile(r"^/[A-Za-z0-9._/\- ]+$")


def _cache_path() -> Path:
    from aistudio_api.config import settings

    return Path(settings.data_dir) / _CACHE_FILENAME


def _get_install_lock() -> asyncio.Lock:
    global _INSTALL_LOCK, _INSTALL_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _INSTALL_LOCK is None or _INSTALL_LOCK_LOOP is not loop:
        _INSTALL_LOCK = asyncio.Lock()
        _INSTALL_LOCK_LOOP = loop
    return _INSTALL_LOCK


def _is_running_in_docker() -> bool:
    if Path("/.dockerenv").exists():
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="ignore")
        return any(k in cgroup for k in ("docker", "kubepods", "containerd", "podman"))
    except OSError:
        return False


def _is_wsl() -> bool:
    try:
        rel = platform.release().lower()
        if "microsoft" in rel or "wsl" in rel:
            return True
        proc_ver = Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
        return "microsoft" in proc_ver or "wsl" in proc_ver
    except OSError:
        return False


def _read_os_release() -> tuple[str, str]:
    path = Path("/etc/os-release")
    if not path.is_file():
        return ("unknown", platform.system())
    distro_id = "unknown"
    pretty = "Linux"
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line.startswith("ID="):
                distro_id = line.split("=", 1)[1].strip().strip('"').lower()
            elif line.startswith("PRETTY_NAME="):
                pretty = line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return distro_id, pretty


def _detect_pkg_manager() -> str | None:
    for mgr in ("apt-get", "dnf", "yum", "pacman", "zypper", "apk"):
        if shutil.which(mgr):
            return mgr
    return None


def _is_snap_stub(exe_path: str) -> bool:
    p = Path(exe_path)
    if not p.is_file():
        return False
    try:
        head = p.read_bytes()[:256].decode("utf-8", errors="ignore").lower()
        if head.startswith("#!") and "snap" in head:
            return True
    except OSError:
        return False
    return False


def _has_root_or_nopass_sudo() -> bool:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return True
    sudo_bin = shutil.which("sudo")
    if not sudo_bin:
        return False
    try:
        proc = subprocess.run(
            [sudo_bin, "-n", "true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _default_install_dir() -> str:
    if sys.platform.startswith("linux"):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            return DEFAULT_LINUX_INSTALL_DIR
        return str(Path.home() / "aistudio-browser")
    return DEFAULT_LINUX_INSTALL_DIR


def validate_browser_install_dir(raw_dir: str | None) -> str:
    """严格校验浏览器自定义安装目录（仅 Linux 绝对路径，防越界与注入）。"""
    clean = str(raw_dir or "").strip()
    if not clean:
        clean = _default_install_dir()
    if clean.startswith("~/"):
        clean = str(Path.home() / clean[2:])
    if not clean.startswith("/"):
        raise ValueError("安装路径必须是 Linux 绝对路径（以 / 开头，例如 /opt/aistudio-browser）")
    if ".." in clean.split("/"):
        raise ValueError("安装路径不允许包含 ..")
    if any(ch in clean for ch in ("\x00", "\n", "\r", "\t", ";", "&", "|", "`", "$", "'", '"')):
        raise ValueError("安装路径包含非法字符")
    if not _SAFE_PATH_RE.match(clean):
        raise ValueError("安装路径仅允许字母、数字、点、下划线、短横线、斜杠和空格")
    norm = posixpath.normpath(clean)
    if norm in _FORBIDDEN_DIRS:
        raise ValueError(f"出于安全考虑，不允许直接安装到系统关键目录: {norm}")
    if len(norm.split("/")) < 3:
        raise ValueError("安装路径层级过浅，请指定具体子目录（例如 /opt/aistudio-browser）")
    return norm


def _candidate_custom_exes(base_dir: str) -> list[tuple[str, str]]:
    """在自定义安装目录下寻找浏览器可执行文件。"""
    results: list[tuple[str, str]] = []
    if not base_dir:
        return results
    root = Path(base_dir)
    if not root.exists():
        return results
    rels = (
        ("firefox", "firefox/firefox"),
        ("firefox", "firefox"),
        ("chrome", "chrome/opt/google/chrome/google-chrome"),
        ("chrome", "chrome/google-chrome"),
        ("chrome", "chrome/chrome"),
        ("chrome", "chrome-linux64/chrome"),
        ("chrome", "google-chrome"),
        ("chrome", "chrome"),
        ("edge", "edge/microsoft-edge"),
        ("edge", "microsoft-edge"),
    )
    seen: set[str] = set()
    for fam, rel in rels:
        cand = root / rel
        if cand.is_file() and os.access(cand, os.X_OK):
            s = str(cand)
            if s not in seen and not _is_snap_stub(s):
                seen.add(s)
                results.append((fam, s))
    return results


def discover_installed_browsers(custom_install_dir: str | None = None) -> list[dict[str, str]]:
    """探测当前机器已安装的真实可用浏览器（自动排除 Ubuntu snap 空壳）。"""
    found: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(family: str, label: str, path: str, source: str) -> None:
        real = str(Path(path).resolve()) if Path(path).exists() else path
        if real in seen or _is_snap_stub(path):
            return
        seen.add(real)
        found.append({"family": family, "label": label, "path": path, "source": source})

    # 1) 自定义安装目录优先
    dirs_to_check: list[str] = []
    if custom_install_dir:
        dirs_to_check.append(custom_install_dir)
    try:
        from aistudio_api.infrastructure.browser import extension_bridge

        saved = str((extension_bridge.load_launcher_prefs() or {}).get("browser_install_dir") or "").strip()
        if saved and saved not in dirs_to_check:
            dirs_to_check.append(saved)
    except Exception:
        pass
    if sys.platform.startswith("linux") and DEFAULT_LINUX_INSTALL_DIR not in dirs_to_check:
        dirs_to_check.append(DEFAULT_LINUX_INSTALL_DIR)

    label_map = {
        "chrome": "Google Chrome / Chromium",
        "edge": "Microsoft Edge",
        "firefox": "Mozilla Firefox",
    }
    for d in dirs_to_check:
        for fam, exe in _candidate_custom_exes(d):
            _add(fam, label_map.get(fam, fam), exe, "custom_dir")

    # 2) 系统 PATH / 标准位置
    if sys.platform.startswith("linux"):
        linux_map = (
            ("edge", "Microsoft Edge", ("microsoft-edge", "microsoft-edge-stable", "microsoft-edge-beta")),
            ("chrome", "Google Chrome", ("google-chrome", "google-chrome-stable")),
            ("chrome", "Chromium", ("chromium", "chromium-browser")),
            ("firefox", "Mozilla Firefox", ("firefox-esr", "firefox", "firefox-developer-edition")),
        )
        for fam, label, names in linux_map:
            for name in names:
                p = shutil.which(name)
                if p and Path(p).is_file():
                    _add(fam, label, p, "system")
    else:
        try:
            from aistudio_api.infrastructure.browser import extension_bridge

            for fam in ("edge", "chrome", "firefox"):
                exe, resolved = extension_bridge.find_real_browser_executable(fam, strict=True)
                if exe and resolved:
                    _add(resolved, label_map.get(resolved, resolved), exe, "system")
        except Exception:
            pass

    return found


def _load_disk_cache() -> dict[str, Any] | None:
    path = _cache_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _current_boot_id() -> str:
    try:
        from aistudio_api.infrastructure.browser import extension_bridge

        return str(getattr(extension_bridge, "_SERVER_BOOT_ID", "") or "")
    except Exception:
        return ""


def detect_browser_env(
    *,
    trigger: str = "startup",
    force: bool = False,
) -> dict[str, Any]:
    """检测运行环境与已安装浏览器（严格按启动/更新/手动触发缓存，绝不轮询扫描）。"""
    global _MEM_CACHE
    boot_id = _current_boot_id()
    with _LOCK:
        cached = _MEM_CACHE or _load_disk_cache()
        if (
            not force
            and cached is not None
            and trigger != "manual"
            and trigger != "post-update"
            and (not boot_id or cached.get("server_boot_id") == boot_id)
        ):
            _MEM_CACHE = cached
            return dict(cached)

    is_linux = sys.platform.startswith("linux")
    arch = platform.machine().lower()
    distro_id, distro_pretty = _read_os_release() if is_linux else (sys.platform, platform.platform())
    pkg_mgr = _detect_pkg_manager() if is_linux else None
    in_docker = _is_running_in_docker() if is_linux else False
    is_wsl = _is_wsl() if is_linux else False

    saved_dir = ""
    try:
        from aistudio_api.infrastructure.browser import extension_bridge

        saved_dir = str((extension_bridge.load_launcher_prefs() or {}).get("browser_install_dir") or "").strip()
    except Exception:
        saved_dir = ""

    browsers = discover_installed_browsers(saved_dir or None)
    selected_exe = browsers[0]["path"] if browsers else None
    can_auto_install = bool(is_linux and not in_docker)
    default_dir = saved_dir or _default_install_dir()

    snapshot: dict[str, Any] = {
        "ok": True,
        "platform": sys.platform,
        "is_linux": is_linux,
        "arch": arch,
        "distro_id": distro_id,
        "distro_pretty": distro_pretty,
        "pkg_manager": pkg_mgr,
        "is_docker": in_docker,
        "is_wsl": is_wsl,
        "has_browser": bool(browsers),
        "browsers": browsers,
        "selected_exe": selected_exe,
        "default_install_dir": default_dir,
        "saved_install_dir": saved_dir or None,
        "can_auto_install": can_auto_install,
        "has_root_or_sudo": _has_root_or_nopass_sudo() if is_linux else False,
        "trigger": trigger,
        "checked_at": time.time(),
        "checked_at_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        "server_boot_id": boot_id,
    }
    with _LOCK:
        _MEM_CACHE = snapshot
        try:
            p = _cache_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(p, snapshot, mode=0o600)
        except Exception as exc:
            logger.debug("写入浏览器环境缓存失败: %s", exc)
    return dict(snapshot)


def _download_file(url: str, dest: Path, timeout: float = 300.0) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "aistudio-api-browser-installer/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out, length=1024 * 1024)


def _fetch_chrome_for_testing_url(arch: str) -> str:
    api_url = "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json"
    req = urllib.request.Request(api_url, headers={"User-Agent": "aistudio-api-browser-installer/1.0"})
    with urllib.request.urlopen(req, timeout=20.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    platform_key = "linux64" if arch in ("x86_64", "amd64") else ""
    if not platform_key:
        raise RuntimeError(f"Chrome for Testing 暂不提供 {arch} Linux 预编译包，请改选 Firefox")
    downloads = (((data.get("channels") or {}).get("Stable") or {}).get("downloads") or {}).get("chrome") or []
    for item in downloads:
        if item.get("platform") == platform_key and item.get("url"):
            return str(item["url"])
    raise RuntimeError("未找到可用的 Chrome for Testing Linux64 下载地址")


def _safe_extract_tar(archive: Path, target_dir: Path, strip_components: int = 1) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_target = target_dir.resolve()
    with tarfile.open(archive, "r:*") as tf:
        for member in tf.getmembers():
            parts = Path(member.name).parts
            if len(parts) <= strip_components:
                continue
            rel = Path(*parts[strip_components:])
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"压缩包包含非法路径: {member.name}")
            dest = (resolved_target / rel).resolve()
            if not str(dest).startswith(str(resolved_target) + os.sep) and dest != resolved_target:
                raise ValueError(f"压缩包路径越界: {member.name}")
            member.name = str(rel)
            tf.extract(member, path=resolved_target)


def _safe_extract_zip(archive: Path, target_dir: Path, strip_components: int = 1) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_target = target_dir.resolve()
    with zipfile.ZipFile(archive, "r") as zf:
        for info in zf.infolist():
            parts = Path(info.filename).parts
            if len(parts) <= strip_components:
                continue
            rel = Path(*parts[strip_components:])
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"ZIP 包含非法路径: {info.filename}")
            dest = (resolved_target / rel).resolve()
            if not str(dest).startswith(str(resolved_target) + os.sep) and dest != resolved_target:
                raise ValueError(f"ZIP 路径越界: {info.filename}")
            if info.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, dest.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            mode = (info.external_attr >> 16) & 0o777
            if mode:
                os.chmod(dest, mode)


def _install_browser_runtime_deps(family: str, can_sudo: bool, log_fn) -> None:
    """为独立版 Chrome / Firefox 安装最小系统共享库（兼容 Debian/Ubuntu、RHEL/Fedora、Arch、Alpine）。"""
    if not can_sudo:
        log_fn("未检测到 root 或免密 sudo，跳过自动安装系统共享库（如启动提示缺 libnspr4/libnss3 请手动安装）。")
        return
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    prefix = [] if is_root else ["sudo", "-n"]
    pkg_mgr = _detect_pkg_manager()
    if not pkg_mgr:
        return

    log_fn(f"正在通过 {pkg_mgr} 安装 {family} 运行时共享库...")
    try:
        if pkg_mgr == "apt-get":
            env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
            subprocess.run([*prefix, "apt-get", "update", "-qq"], env=env, timeout=120, check=False)
            # 优先使用轻量中文字体 fonts-wqy-zenhei（~17 MB），比 fonts-noto-cjk（~300 MB）节省约 280 MB 空间
            cjk_pkg = "fonts-noto-cjk"
            with contextlib.suppress(Exception):
                chk = subprocess.run(
                    ["apt-cache", "show", "fonts-wqy-zenhei"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
                if chk.returncode == 0:
                    cjk_pkg = "fonts-wqy-zenhei"
            if family == "firefox":
                pkgs_new = ["libgtk-3-0t64", "libdbus-glib-1-2", "libxt6t64", "libasound2t64", "libx11-xcb1", "libxcb-shm0", cjk_pkg]
                pkgs_old = ["libgtk-3-0", "libdbus-glib-1-2", "libxt6", "libasound2", "libx11-xcb1", "libxcb-shm0", cjk_pkg]
            else:
                pkgs_new = [
                    "libnspr4", "libnss3", "libgbm1", "libatk1.0-0t64", "libatk-bridge2.0-0t64",
                    "libcups2t64", "libdrm2", "libxkbcommon0", "libxcomposite1", "libxdamage1",
                    "libxfixes3", "libxrandr2", "libpango-1.0-0", "libcairo2", "libasound2t64",
                    "libatspi2.0-0t64", cjk_pkg,
                ]
                pkgs_old = [
                    "libnspr4", "libnss3", "libgbm1", "libatk1.0-0", "libatk-bridge2.0-0",
                    "libcups2", "libdrm2", "libxkbcommon0", "libxcomposite1", "libxdamage1",
                    "libxfixes3", "libxrandr2", "libpango-1.0-0", "libcairo2", "libasound2",
                    "libatspi2.0-0", cjk_pkg,
                ]
            r = subprocess.run(
                [*prefix, "apt-get", "install", "-y", "--no-install-recommends", *pkgs_new],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=240,
            )
            if r.returncode != 0:
                subprocess.run(
                    [*prefix, "apt-get", "install", "-y", "--no-install-recommends", *pkgs_old],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=240,
                    check=False,
                )
            # 安装完立即清理 apt 缓存与索引，避免 VPS 磁盘白占 150~300 MB
            subprocess.run([*prefix, "apt-get", "clean"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
            subprocess.run(
                [*prefix, "find", "/var/lib/apt/lists", "-mindepth", "1", "-delete"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        elif pkg_mgr in ("dnf", "yum"):
            pkgs = (
                ["gtk3", "dbus-glib", "libXt", "alsa-lib"]
                if family == "firefox"
                else ["nspr", "nss", "mesa-libgbm", "atk", "at-spi2-atk", "cups-libs", "libdrm", "libxkbcommon", "libXcomposite", "libXdamage", "libXfixes", "libXrandr", "pango", "cairo", "alsa-lib"]
            )
            subprocess.run([*prefix, pkg_mgr, "install", "-y", *pkgs], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=240, check=False)
        elif pkg_mgr == "pacman":
            pkgs = (
                ["gtk3", "dbus-glib", "libxt", "alsa-lib"]
                if family == "firefox"
                else ["nspr", "nss", "mesa", "atk", "at-spi2-core", "libcups", "libdrm", "libxkbcommon", "libxcomposite", "libxdamage", "libxfixes", "libxrandr", "pango", "cairo", "alsa-lib"]
            )
            subprocess.run([*prefix, "pacman", "-S", "--noconfirm", "--needed", *pkgs], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=240, check=False)
        elif pkg_mgr == "apk":
            pkgs = ["nss", "nspr", "gtk+3.0", "mesa-gbm", "alsa-lib", "dbus", "libxcomposite", "libxdamage", "libxrandr", "pango", "cairo"]
            subprocess.run([*prefix, "apk", "add", "--no-cache", *pkgs], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=240, check=False)
    except Exception as exc:
        log_fn(f"安装共享库时出现非致命提示: {exc}")


def _check_missing_shared_libs(exe_path: str) -> list[str]:
    ldd_bin = shutil.which("ldd")
    if not ldd_bin or not Path(exe_path).is_file():
        return []
    try:
        r = subprocess.run([ldd_bin, exe_path], capture_output=True, text=True, timeout=10)
        missing: list[str] = []
        for line in (r.stdout or "").splitlines():
            if "not found" in line:
                missing.append(line.strip())
        return missing
    except Exception:
        return []


def _build_manual_command(browser: str, install_dir: str) -> str:
    return f'bash scripts/setup-linux-browser.sh --browser {browser} --workdir "{install_dir}"'


def _install_linux_browser_sync(
    *,
    browser: str,
    install_dir: str,
    install_desktop: bool = False,
) -> dict[str, Any]:
    logs: list[str] = []

    def _log(msg: str) -> None:
        logs.append(msg)
        logger.info("[browser-install] %s", msg)

    norm_browser = str(browser or "chrome").strip().lower()
    if norm_browser not in ("chrome", "chromium", "firefox"):
        return {"ok": False, "error": "browser 仅支持 chrome / chromium / firefox", "logs": logs}

    if not sys.platform.startswith("linux"):
        return {
            "ok": False,
            "error": "当前不是 Linux 环境，浏览器安装功能仅针对 Linux / VPS 环境提供",
            "logs": logs,
        }

    try:
        target_root = validate_browser_install_dir(install_dir)
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "logs": logs}

    if _is_running_in_docker():
        cmd = _build_manual_command(norm_browser, target_root)
        return {
            "ok": False,
            "in_docker": True,
            "error": "当前运行在 Docker 容器内，建议在宿主机运行虚拟桌面浏览器脚本，或开启「纯 VPS 无人值守直连续期」。",
            "manual_command": cmd,
            "logs": logs,
        }

    arch = platform.machine().lower()
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    can_sudo = _has_root_or_nopass_sudo()
    root_path = Path(target_root)

    # 判断目标目录是否可直接写入（无需 sudo 也能装进用户目录！）
    parent_check = root_path
    while not parent_check.exists() and parent_check != parent_check.parent:
        parent_check = parent_check.parent
    writable_directly = os.access(parent_check, os.W_OK)

    if not writable_directly and not can_sudo:
        cmd = _build_manual_command(norm_browser, target_root)
        return {
            "ok": False,
            "error": f"当前用户对安装目录 {target_root} 没有写入权限，且无免密 sudo。请把安装位置改成可写目录（如 {Path.home() / 'aistudio-browser'}），或在终端手动运行下方命令：",
            "manual_command": cmd,
            "logs": logs,
        }

    root_path.mkdir(parents=True, exist_ok=True) if writable_directly else subprocess.run(
        ["sudo", "-n", "mkdir", "-p", target_root], check=True, timeout=15
    )
    if not writable_directly and can_sudo and not is_root:
        uid_gid = f"{os.getuid()}:{os.getgid()}"
        subprocess.run(["sudo", "-n", "chown", uid_gid, target_root], check=True, timeout=15)

    installed_exe: str | None = None
    final_family = "firefox" if norm_browser == "firefox" else "chrome"

    try:
        with tempfile.TemporaryDirectory(prefix="aistudio_browser_") as td:
            tmp = Path(td)
            if norm_browser == "firefox":
                ff_os = "linux64" if arch in ("x86_64", "amd64") else ("linux64-aarch64" if arch in ("aarch64", "arm64") else "")
                if not ff_os:
                    raise RuntimeError(f"暂不支持自动下载 {arch} 架构的 Firefox 独立版")
                url = f"https://download.mozilla.org/?product=firefox-latest-ssl&os={ff_os}&lang=en-US"
                tar_path = tmp / "firefox.tar"
                _log(f"正在下载 Mozilla 官方独立版 Firefox ({ff_os})...")
                _download_file(url, tar_path)
                ff_dir = root_path / "firefox"
                if ff_dir.exists():
                    shutil.rmtree(ff_dir)
                _log(f"正在解压到 {ff_dir} ...")
                _safe_extract_tar(tar_path, ff_dir, strip_components=1)
                cand = ff_dir / "firefox"
                if not cand.is_file():
                    raise RuntimeError("解压完成但未找到 firefox 可执行文件")
                os.chmod(cand, 0o755)
                installed_exe = str(cand)
                _log(f"Firefox 安装成功: {installed_exe}")
            else:
                # Chrome / Chromium：优先走官方独立版 Chrome for Testing（跨所有发行版、自定义目录零依赖冲突），
                # 无 x86_64 预编译包或失败时尝试 apt/dnf/pacman 等原生包（自动跳过 Ubuntu snap 空壳）
                if arch in ("x86_64", "amd64"):
                    _log("正在获取官方 Google Chrome 独立版下载地址...")
                    cft_url = _fetch_chrome_for_testing_url(arch)
                    zip_path = tmp / "chrome.zip"
                    _log("正在下载 Chrome 独立版（约 150~180 MB）...")
                    _download_file(cft_url, zip_path)
                    chrome_dir = root_path / "chrome"
                    if chrome_dir.exists():
                        shutil.rmtree(chrome_dir)
                    _log(f"正在解压到 {chrome_dir} ...")
                    _safe_extract_zip(zip_path, chrome_dir, strip_components=1)
                    cand = chrome_dir / "chrome"
                    if not cand.is_file():
                        raise RuntimeError("解压完成但未找到 chrome 可执行文件")
                    os.chmod(cand, 0o755)
                    installed_exe = str(cand)
                    _log(f"Chrome 独立版安装成功: {installed_exe}")
                else:
                    raise RuntimeError(
                        f"当前架构 {arch} 暂无通用预编译 Chrome 压缩包，请改选 Firefox（支持 aarch64 官方独立版）"
                    )

        # 确保独立版浏览器所需的最小系统共享库已就绪（否则裸机 VPS 会缺 libnspr4.so / libnss3.so）
        _install_browser_runtime_deps(final_family, can_sudo, _log)
        missing_libs = _check_missing_shared_libs(installed_exe)
        if missing_libs:
            _log(f"警告：仍检测到缺失共享库 ({len(missing_libs)} 项): {', '.join(missing_libs[:6])}")
        else:
            _log("共享库依赖校验通过。")

        # 若用户勾选同时安装轻量虚拟桌面（Xvfb + openbox + x11vnc + noVNC）
        if install_desktop:
            script_path = Path(__file__).resolve().parents[4] / "scripts" / "setup-linux-browser.sh"
            if script_path.is_file() and can_sudo:
                _log("正在配置 Xvfb + openbox + x11vnc + noVNC 虚拟桌面...")
                desk_dir = str(root_path / "desktop")
                proc = subprocess.run(
                    [
                        "bash",
                        str(script_path),
                        "--browser",
                        norm_browser,
                        "--browser-bin",
                        installed_exe,
                        "--workdir",
                        desk_dir,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                if proc.returncode == 0:
                    _log(f"虚拟桌面已就绪：bash {desk_dir}/start-desktop.sh")
                else:
                    _log(f"虚拟桌面配置未完成（浏览器本体已装好）：{(proc.stderr or proc.stdout)[-300:]}")
            else:
                _log("跳过自动安装虚拟桌面（需免密 sudo 或 root），浏览器本体已就绪。")

        # 保存自定义安装路径与默认浏览器偏好，并立即刷新一次缓存
        from aistudio_api.infrastructure.browser import extension_bridge

        extension_bridge.save_launcher_prefs(
            {
                "browser_install_dir": target_root,
                "browser": final_family,
                "consent": "accepted",
            }
        )
        env_snapshot = detect_browser_env(trigger="manual", force=True)
        return {
            "ok": True,
            "browser": norm_browser,
            "family": final_family,
            "install_dir": target_root,
            "installed_exe": installed_exe,
            "env": env_snapshot,
            "logs": logs,
        }
    except Exception as exc:
        _log(f"安装失败: {exc}")
        return {
            "ok": False,
            "error": str(exc),
            "install_dir": target_root,
            "manual_command": _build_manual_command(norm_browser, target_root),
            "logs": logs,
        }


async def install_linux_browser(
    *,
    browser: str = "chrome",
    install_dir: str | None = None,
    install_desktop: bool = False,
) -> dict[str, Any]:
    lock = _get_install_lock()
    if lock.locked():
        return {"ok": False, "error": "已有浏览器安装任务正在进行中，请稍候完成后再试"}
    target = install_dir or _default_install_dir()
    async with lock:
        return await asyncio.to_thread(
            _install_linux_browser_sync,
            browser=browser,
            install_dir=target,
            install_desktop=install_desktop,
        )


__all__ = [
    "DEFAULT_LINUX_INSTALL_DIR",
    "detect_browser_env",
    "discover_installed_browsers",
    "install_linux_browser",
    "validate_browser_install_dir",
]
