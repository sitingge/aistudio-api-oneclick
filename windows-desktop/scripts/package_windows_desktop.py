#!/usr/bin/env python3
"""Deterministic Windows Desktop dual-package bundler and pre-release auditor.

Builds two zero-clutter Windows x64 release archives directly at archive root
(no double-nested wrapper folder):

- ``AI-Studio-PG-Proxy-Windows-x64-Full.zip``: Complete offline instant-run
  edition bundling a 100% path-relocatable CPython 3.12 runtime under
  ``runtime/python/`` with all ``requirements.txt`` dependencies pre-installed.
- ``AI-Studio-PG-Proxy-Windows-x64-Lite.zip``: Lightweight edition with the
  exact same layout minus ``runtime/`` (auto-bootstraps ``.venv`` via
  ``scripts/setup-portable.ps1`` inside the native desktop GUI on first run).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sys
import time
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DESKTOP_EXE_NAME = "AI Studio PG 反代.exe"
DESKTOP_VERSION_LABEL = "Desktop v1.0.0"
GUIDE_TXT_NAME = "使用说明.txt"
FULL_ZIP_NAME = "AI-Studio-PG-Proxy-Windows-x64-Full.zip"
LITE_ZIP_NAME = "AI-Studio-PG-Proxy-Windows-x64-Lite.zip"
SHA256SUMS_NAME = "SHA256SUMS.txt"

MIN_DESKTOP_EXE_BYTES = 200 * 1024  # > 200 KB
MIN_WAA_SIGNER_EXE_BYTES = 5 * 1024 * 1024  # > 5 MB
MIN_PYTHON_EXE_BYTES = 10 * 1024  # > 10 KB

MAX_RELEASE_ZIP_BYTES = 150 * 1024 * 1024
MAX_RELEASE_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
MAX_RELEASE_ENTRY_COUNT = 10_000

DETERMINISTIC_ZIP_DT = (2026, 1, 1, 0, 0, 0)
UTF8_FILENAME_FLAG = 0x800

VERSION_LAUNCH_LINE = (
    "启动: 双击「AI Studio PG 反代.exe」（支持最小化至系统托盘与开机静默自启）"
)

ALLOWED_SCRIPTS: tuple[str, ...] = (
    "scripts/setup-portable.ps1",
    "scripts/pack_extensions.py",
)

ALLOWED_WINDOWS_DESKTOP_ENTRIES: frozenset[str] = frozenset(
    {
        "windows-desktop/desktop_main.py",
    }
)

OPTIONAL_ROOT_DOCS: tuple[str, ...] = (
    "LICENSE",
    "NOTICE",
)

OPTIONAL_SIGNER_METADATA: tuple[str, ...] = (
    "waa-signer/.signer_source_sha256",
    "waa-signer/deps.env",
)

# Exact top-level relative prefixes inside --portable-python safe to omit (GUI/test bloat)
PORTABLE_PYTHON_EXCLUDED_PREFIXES: tuple[str, ...] = (
    "lib/test/",
    "lib/tests/",
    "lib/idlelib/",
    "lib/tkinter/",
    "lib/turtledemo/",
    "tcl/",
)
PORTABLE_PYTHON_EXCLUDED_EXACT: frozenset[str] = frozenset(
    {
        "lib/test",
        "lib/tests",
        "lib/idlelib",
        "lib/tkinter",
        "lib/turtledemo",
        "lib/turtle.py",
        "tcl",
        "pyvenv.cfg",
    }
)

REQUIRED_STDLIB_MODULES: tuple[str, ...] = (
    "ctypes",
    "ssl",
    "sqlite3",
    "asyncio",
    "venv",
    "ensurepip",
)

REQUIRED_SITE_PACKAGES: tuple[tuple[str, ...], ...] = (
    ("pip",),
    ("fastapi",),
    ("httpx",),
    ("httpcore",),
    ("pydantic",),
    ("uvicorn",),
    ("yaml",),
    ("dotenv",),
    ("tzdata",),
    ("python_multipart", "multipart"),
)

FORBIDDEN_ARCHIVE_PREFIXES: tuple[str, ...] = (
    "data/",
    "dumps/",
    ".venv/",
    ".git/",
    ".github/",
    "tests/",
    "web/",
    "windows-desktop/ui/",
    "windows-desktop/bin/",
    "windows-desktop/obj/",
    "windows-desktop/scripts/",
    "windows-desktop/tests/",
    "windows-desktop/dist-static/",
)

FORBIDDEN_DESKTOP_UI_BLOAT_STRINGS: tuple[str, ...] = (
    "纯 VPS 无人值守直连续期",
    "后台登录与密钥管理黑白名单",
)

SECRET_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{25,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{25,}\b"),
)


@dataclass(frozen=True)
class StagedEntry:
    """Represents a single deterministic file entry destined for a ZIP archive."""

    arcname: str
    source_path: Path | None = None
    inline_bytes: bytes | None = None

    def read_bytes(self) -> bytes:
        if self.inline_bytes is not None:
            return self.inline_bytes
        if self.source_path is None:
            raise ValueError(
                f"StagedEntry {self.arcname!r} has neither source_path nor inline_bytes"
            )
        return self.source_path.read_bytes()


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with contextlib.suppress(Exception):
                stream.reconfigure(encoding="utf-8", errors="replace")


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _assert_pe_executable(path: Path, *, min_bytes: int, label: str) -> int:
    if not path.is_file():
        raise FileNotFoundError(f"Missing required {label}: {path}")
    size = path.stat().st_size
    if size <= min_bytes:
        raise ValueError(
            f"{label} is too small ({size} bytes <= {min_bytes} bytes): {path}"
        )
    with path.open("rb") as fh:
        magic = fh.read(2)
    if magic != b"MZ":
        raise ValueError(f"{label} does not have a valid Windows PE 'MZ' header: {path}")
    return size


def _assert_non_empty_file(path: Path, *, label: str) -> int:
    if not path.is_file():
        raise FileNotFoundError(f"Missing required {label}: {path}")
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f"Required {label} is empty (0 bytes): {path}")
    return size


def _verify_json_file(path: Path, *, label: str) -> None:
    _assert_non_empty_file(path, label=label)
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid JSON in {label} ({path}): {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {label} ({path})")


def _verify_xpi_bundle(path: Path) -> None:
    _assert_non_empty_file(path, label="Firefox XPI bundle")
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = set(zf.namelist())
            if "manifest.json" not in names or "background.js" not in names:
                raise ValueError(
                    f"Firefox XPI {path} is missing manifest.json or background.js"
                )
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Corrupt Firefox XPI archive ({path}): {exc}") from exc


def verify_desktop_static_dir(desktop_static: Path) -> None:
    """Validate built desktop frontend directory contains index.html and assets/*.js + *.css."""
    if not desktop_static.is_dir():
        raise FileNotFoundError(
            f"Desktop static directory does not exist: {desktop_static}"
        )

    _assert_non_empty_file(
        desktop_static / "index.html",
        label=f"--desktop-static index.html ({desktop_static / 'index.html'})",
    )

    assets_dir = desktop_static / "assets"
    if not assets_dir.is_dir():
        raise FileNotFoundError(
            f"Missing assets/ directory inside --desktop-static: {assets_dir}"
        )

    js_bundles = [
        p for p in assets_dir.rglob("*.js") if p.is_file() and p.stat().st_size > 0
    ]
    css_bundles = [
        p for p in assets_dir.rglob("*.css") if p.is_file() and p.stat().st_size > 0
    ]
    if not js_bundles:
        raise FileNotFoundError(
            f"No non-empty .js bundle files found under {assets_dir}"
        )
    if not css_bundles:
        raise FileNotFoundError(
            f"No non-empty .css bundle files found under {assets_dir}"
        )


def _audit_clean_config_yaml(raw_text: str, *, source_label: str) -> None:
    """Verify config.yaml contains empty api_keys and zero passwords or real tokens."""
    if not raw_text.strip():
        raise ValueError(f"{source_label} is empty")

    for pattern in SECRET_TOKEN_PATTERNS:
        match = pattern.search(raw_text)
        if match:
            raise ValueError(
                f"{source_label} contains a token matching {pattern.pattern!r}"
            )

    parsed_yaml: Any = None
    try:
        import yaml  # type: ignore[import-untyped]

        parsed_yaml = yaml.safe_load(raw_text)
    except ImportError:
        parsed_yaml = None

    if parsed_yaml is not None:
        if not isinstance(parsed_yaml, dict):
            raise ValueError(f"{source_label} did not parse to a YAML mapping")
        api_keys = parsed_yaml.get("api_keys")
        if api_keys not in ([], None):
            raise ValueError(
                f"{source_label} must ship with empty api_keys: [], found "
                f"{len(api_keys) if isinstance(api_keys, list) else type(api_keys).__name__}"
            )
        for forbidden_key in ("password", "web_password", "admin_password"):
            val = parsed_yaml.get(forbidden_key)
            if val not in (None, ""):
                raise ValueError(
                    f"{source_label} contains non-empty {forbidden_key!r}"
                )
        server_sec = parsed_yaml.get("server")
        if isinstance(server_sec, dict):
            for forbidden_key in ("password", "web_password", "admin_password"):
                if server_sec.get(forbidden_key) not in (None, ""):
                    raise ValueError(
                        f"{source_label} server.{forbidden_key} must be empty"
                    )
    else:
        if not re.search(r"(?m)^\s*api_keys\s*:\s*\[\s*\]\s*(?:#.*)?$", raw_text):
            raise ValueError(
                f"{source_label} must declare empty 'api_keys: []'"
            )
        if re.search(
            r"(?mi)^\s*(?:web_password|admin_password|password)\s*:\s*['\"]?[^'\"\s#\r\n]+",
            raw_text,
        ):
            raise ValueError(
                f"{source_label} appears to contain a configured password field"
            )


def _prepare_clean_config_bytes(repo_root: Path) -> bytes:
    """Return clean UTF-8 config.yaml bytes (preferring authoritative defaults/config.yaml)."""
    default_template = repo_root / "defaults" / "config.yaml"
    root_config = repo_root / "config.yaml"

    if default_template.is_file():
        raw = default_template.read_text(encoding="utf-8")
        _audit_clean_config_yaml(raw, source_label="defaults/config.yaml")
    elif root_config.is_file():
        raw = root_config.read_text(encoding="utf-8")
        _audit_clean_config_yaml(raw, source_label="config.yaml")
    else:
        raise FileNotFoundError(
            f"Neither defaults/config.yaml nor config.yaml exists under {repo_root}"
        )

    normalized = raw.replace("\r\n", "\n").rstrip("\n") + "\n"
    return normalized.encode("utf-8")


def _prepare_desktop_version_bytes(repo_root: Path | None = None) -> bytes:
    """Generate clean independent VERSION.txt for Windows Pure Local Edition."""
    del repo_root
    lines = [
        "AI Studio PG 反代 · 纯本地端",
        f"版本: {DESKTOP_VERSION_LABEL}",
        "定位: Windows 纯本地运行桌面应用（支持本机 127.0.0.1 与同局域网设备调用）",
        VERSION_LAUNCH_LINE,
    ]
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def build_desktop_quickstart_guide() -> bytes:
    """Generate concise, user-friendly UTF-8 使用说明.txt for Windows Pure Local Edition."""
    lines = [
        "================================================================",
        f" AI Studio PG 反代 · 纯本地端 ({DESKTOP_VERSION_LABEL}) 使用说明",
        "================================================================",
        "",
        "【1. 一键启动（纯本地运行 · 零命令行黑框）】",
        "  · 解压压缩包到任意文件夹（支持含中文或空格的路径），直接双击根目录下的",
        "    「AI Studio PG 反代.exe」即可打开原生桌面窗口（自动记忆窗口尺寸与位置）。",
        "  · 全程由原生桌面窗口在本地托管反代网关与签名进程，无需打开任何命令行黑框。",
        "",
        "【2. 系统托盘常驻与右键快捷设置】",
        "  · 点击窗口右上角关闭按钮（×）默认最小化至屏幕右下角系统托盘安静运行，",
        "    后台 API 接口与 Cookie 保活不会中断。",
        "  · 右键点击右下角系统托盘图标，可快捷执行：",
        "      - 打开控制台（也可直接双击托盘图标恢复主窗口）",
        "      - 开机自动启动（开启 / 关闭，开机后静默驻留托盘并自动运行）",
        "      - 关闭窗口时（切换点击右上角 × 是「最小化到托盘」还是「直接退出程序」）",
        "      - 创建桌面快捷方式",
        "      - 退出程序（安全停止后台网关与签名器进程）",
        "",
        "【3. 完整即用包（Full）与轻量包（Lite）区别】",
        "  · 完整版（Full）：已内置独立便携 Python 3.12 环境（runtime\\python\\）及全部",
        "    运行依赖，无需系统安装 Python，断网/离线环境解压双击即可秒开运行。",
        "  · 轻量版（Lite）：包体小巧，首次双击「AI Studio PG 反代.exe」时会在窗口内",
        "    自动初始化本地 .venv 运行环境并安装依赖，完成后自动进入主界面。",
        "",
        "【4. 本机与局域网接入及客户端免密直连】",
        "  · 本机 + 局域网默认同时开启：本机客户端（127.0.0.1:8080）与同 Wi-Fi 下的手机、",
        "    平板、另一台电脑均默认可直接调用 API 接口，可在「系统配置 → 本机与局域网接入」",
        "    一键复制地址或修改端口（管理控制台严格锁定仅限本机 127.0.0.1 免密访问）。",
        "  · 客户端鉴权开关：默认开启免密直连（客户端 API Key 留空或填任意字符如 123",
        "    即可连接），也可在「客户端 API 调用密码」一键开启单把固定调用密码。",
        "  · 默认接口地址：",
        "      - OpenAI 兼容接口：http://127.0.0.1:8080/v1",
        "      - Gemini 原生接口：http://127.0.0.1:8080",
        "  · 首次使用只需两步：",
        "      ① 在「Cookie 同步与续期」点击安装 Chrome/Edge 或 Firefox 扩展并一键导入账号；",
        "      ② 将上方接口地址填入客户端（如 Cherry Studio / NextChat / SillyTavern /",
        "         Roo Code / Cline 等，API Key 留空或填 123）即可直接开始对话。",
        "",
        "【5. 纯本地数据安全与磁盘一键瘦身】",
        "  · 所有数据 100% 仅保存在本机：账号凭据位于 data\\accounts\\，主配置位于 config.yaml。",
        "  · 内置「磁盘存储占用与一键安全瘦身」面板，可随时一键清理历史日志、请求转储与",
        "    临时缓存，绝不触碰 data\\accounts\\ 账号凭据与 config.yaml。",
        "================================================================",
        "",
    ]
    return "\r\n".join(lines).encode("utf-8")


def _is_dotenv_secret_filename(filename: str) -> bool:
    low = filename.lower()
    return low == ".env" or low.startswith(".env.")


def _is_forbidden_common_file(rel_posix: str) -> bool:
    """Return True if a relative path is cache, script, debug, C#, or platform clutter."""
    parts = rel_posix.split("/")
    lower_parts = [p.lower() for p in parts]
    basename = lower_parts[-1]

    if "__pycache__" in lower_parts or ".git" in lower_parts:
        return True
    if basename in (
        ".ds_store",
        "thumbs.db",
        "desktop.ini",
        "pyvenv.cfg",
        ".dockerignore",
    ):
        return True
    if _is_dotenv_secret_filename(basename):
        return True
    if basename.startswith(("dockerfile", "docker-compose")):
        return True
    if basename.endswith(
        (".pyc", ".pyo", ".pdb", ".ilk", ".exp", ".bat", ".sh", ".cs", ".csproj")
    ):
        return True
    return False


def _should_skip_portable_python_rel(rel_posix: str) -> bool:
    low = rel_posix.lower()
    if low in PORTABLE_PYTHON_EXCLUDED_EXACT:
        return True
    if low.startswith(PORTABLE_PYTHON_EXCLUDED_PREFIXES):
        return True
    return _is_forbidden_common_file(rel_posix)


def verify_portable_python_tree(portable_python: Path) -> None:
    """Verify --portable-python is a complete, 100% path-relocatable CPython 3.12 tree."""
    if not portable_python.is_dir():
        raise FileNotFoundError(
            f"Portable Python directory does not exist: {portable_python}"
        )

    py_exe = portable_python / "python.exe"
    _assert_pe_executable(
        py_exe, min_bytes=MIN_PYTHON_EXE_BYTES, label="portable python.exe"
    )

    stray_pyvenv = list(portable_python.rglob("pyvenv.cfg"))
    if stray_pyvenv:
        joined = ", ".join(str(p) for p in stray_pyvenv)
        raise ValueError(
            f"Portable Python MUST NOT contain pyvenv.cfg (breaks path relocatability): {joined}"
        )

    lib_dir = portable_python / "Lib"
    if not lib_dir.is_dir():
        raise FileNotFoundError(f"Missing Lib/ directory inside {portable_python}")

    for mod_name in REQUIRED_STDLIB_MODULES:
        mod_dir = lib_dir / mod_name
        mod_py = lib_dir / f"{mod_name}.py"
        if not mod_dir.is_dir() and not mod_py.is_file():
            raise FileNotFoundError(
                f"Portable Python is missing required stdlib module {mod_name!r} under {lib_dir}"
            )

    site_packages = lib_dir / "site-packages"
    if not site_packages.is_dir():
        raise FileNotFoundError(
            f"Missing Lib/site-packages inside portable Python: {site_packages}"
        )

    for alternatives in REQUIRED_SITE_PACKAGES:
        found = False
        for candidate in alternatives:
            if (site_packages / candidate).is_dir() or (
                site_packages / f"{candidate}.py"
            ).is_file():
                found = True
                break
        if not found:
            raise FileNotFoundError(
                f"Portable Python Lib/site-packages is missing required dependency "
                f"{'/'.join(alternatives)!r} under {site_packages}"
            )


def verify_inputs(
    *,
    repo_root: Path,
    exe_path: Path,
    portable_python: Path,
    desktop_static: Path,
) -> None:
    """Validate all mandatory inputs before staging any archive."""
    _assert_pe_executable(
        exe_path,
        min_bytes=MIN_DESKTOP_EXE_BYTES,
        label=f"--exe ({DESKTOP_EXE_NAME})",
    )
    _assert_pe_executable(
        repo_root / "waa-signer" / "bin" / "waa-signer.exe",
        min_bytes=MIN_WAA_SIGNER_EXE_BYTES,
        label="waa-signer/bin/waa-signer.exe",
    )
    verify_desktop_static_dir(desktop_static)
    _assert_non_empty_file(
        repo_root / "windows-desktop" / "desktop_main.py",
        label="windows-desktop/desktop_main.py",
    )
    _verify_json_file(
        repo_root / "extension" / "manifest.json",
        label="extension/manifest.json",
    )
    _verify_json_file(
        repo_root / "extension-firefox" / "manifest.json",
        label="extension-firefox/manifest.json",
    )
    _verify_xpi_bundle(
        repo_root / "extension-firefox" / "aistudio-pg-cookie-sync.xpi"
    )

    for req_rel in ("main.py", "requirements.txt", *ALLOWED_SCRIPTS):
        _assert_non_empty_file(repo_root / req_rel, label=req_rel)

    verify_portable_python_tree(portable_python)


def _collect_clean_tree(
    src_dir: Path,
    arc_prefix: str,
    entries: dict[str, StagedEntry],
    *,
    exclude_rel_prefixes: tuple[str, ...] = (),
) -> None:
    if not src_dir.is_dir():
        raise FileNotFoundError(f"Expected source directory does not exist: {src_dir}")

    normalized_excludes = tuple(
        p.strip("/").lower() for p in exclude_rel_prefixes if p.strip("/")
    )

    for item in sorted(
        src_dir.rglob("*"), key=lambda p: p.relative_to(src_dir).as_posix()
    ):
        if item.is_symlink() or not item.is_file():
            continue
        rel_posix = item.relative_to(src_dir).as_posix()
        low_rel = rel_posix.lower()
        if normalized_excludes and any(
            low_rel == prefix or low_rel.startswith(f"{prefix}/")
            for prefix in normalized_excludes
        ):
            continue
        arcname = f"{arc_prefix.rstrip('/')}/{rel_posix}"
        if _is_forbidden_common_file(arcname):
            continue
        entries[arcname] = StagedEntry(arcname=arcname, source_path=item)


def collect_base_entries(
    *,
    repo_root: Path,
    exe_path: Path,
    desktop_static: Path,
) -> dict[str, StagedEntry]:
    """Collect deterministic archive-root entries shared by both Lite and Full ZIPs."""
    entries: dict[str, StagedEntry] = {}

    # 1. Root files + isolated desktop runtime entrypoint
    entries[DESKTOP_EXE_NAME] = StagedEntry(
        arcname=DESKTOP_EXE_NAME,
        source_path=exe_path,
    )
    entries["main.py"] = StagedEntry(
        arcname="main.py",
        source_path=repo_root / "main.py",
    )
    entries["windows-desktop/desktop_main.py"] = StagedEntry(
        arcname="windows-desktop/desktop_main.py",
        source_path=repo_root / "windows-desktop" / "desktop_main.py",
    )
    entries["config.yaml"] = StagedEntry(
        arcname="config.yaml",
        inline_bytes=_prepare_clean_config_bytes(repo_root),
    )
    entries["requirements.txt"] = StagedEntry(
        arcname="requirements.txt",
        source_path=repo_root / "requirements.txt",
    )
    entries["VERSION.txt"] = StagedEntry(
        arcname="VERSION.txt",
        inline_bytes=_prepare_desktop_version_bytes(repo_root),
    )
    entries[GUIDE_TXT_NAME] = StagedEntry(
        arcname=GUIDE_TXT_NAME,
        inline_bytes=build_desktop_quickstart_guide(),
    )

    for doc_name in OPTIONAL_ROOT_DOCS:
        doc_path = repo_root / doc_name
        if doc_path.is_file():
            entries[doc_name] = StagedEntry(arcname=doc_name, source_path=doc_path)

    # 2. Subdirectories: src/aistudio_api (skipping upstream static/**) + desktop_static -> src/aistudio_api/static
    _collect_clean_tree(
        repo_root / "src" / "aistudio_api",
        "src/aistudio_api",
        entries,
        exclude_rel_prefixes=("static",),
    )
    _collect_clean_tree(
        desktop_static,
        "src/aistudio_api/static",
        entries,
    )

    defaults_dir = repo_root / "defaults"
    if defaults_dir.is_dir():
        _collect_clean_tree(defaults_dir, "defaults", entries)
        if "defaults/config.yaml" in entries:
            _audit_clean_config_yaml(
                entries["defaults/config.yaml"].read_bytes().decode("utf-8"),
                source_label="staged defaults/config.yaml",
            )

    signer_exe_rel = "waa-signer/bin/waa-signer.exe"
    entries[signer_exe_rel] = StagedEntry(
        arcname=signer_exe_rel,
        source_path=repo_root / "waa-signer" / "bin" / "waa-signer.exe",
    )
    for meta_rel in OPTIONAL_SIGNER_METADATA:
        meta_path = repo_root / meta_rel
        if meta_path.is_file():
            entries[meta_rel] = StagedEntry(arcname=meta_rel, source_path=meta_path)

    _collect_clean_tree(repo_root / "extension", "extension", entries)
    _collect_clean_tree(repo_root / "extension-firefox", "extension-firefox", entries)

    for script_rel in ALLOWED_SCRIPTS:
        entries[script_rel] = StagedEntry(
            arcname=script_rel,
            source_path=repo_root / script_rel,
        )

    return entries


def collect_portable_python_entries(portable_python: Path) -> dict[str, StagedEntry]:
    """Collect relocatable runtime/python/** entries from --portable-python."""
    runtime_entries: dict[str, StagedEntry] = {}
    for item in sorted(
        portable_python.rglob("*"),
        key=lambda p: p.relative_to(portable_python).as_posix(),
    ):
        if item.is_symlink() or not item.is_file():
            continue
        rel_posix = item.relative_to(portable_python).as_posix()
        if _should_skip_portable_python_rel(rel_posix):
            continue
        arcname = f"runtime/python/{rel_posix}"
        runtime_entries[arcname] = StagedEntry(arcname=arcname, source_path=item)

    if "runtime/python/python.exe" not in runtime_entries:
        raise RuntimeError(
            "Failed to stage runtime/python/python.exe from --portable-python"
        )
    return runtime_entries


def _resolve_zip_date_time() -> tuple[int, int, int, int, int, int]:
    raw_epoch = (os.getenv("SOURCE_DATE_EPOCH") or "").strip()
    if raw_epoch:
        with contextlib.suppress(ValueError, OSError):
            epoch = max(315532800, int(raw_epoch))  # >= 1980-01-01 for ZIP DOS epoch
            dt = datetime.fromtimestamp(epoch, tz=UTC)
            return (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
    return DETERMINISTIC_ZIP_DT


def write_deterministic_zip(
    zip_path: Path,
    entries: dict[str, StagedEntry],
) -> dict[str, int]:
    """Write entries into zip_path in deterministic sorted order with atomic replace."""
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = zip_path.with_name(f".{zip_path.name}.{os.getpid()}.tmp")
    zip_dt = _resolve_zip_date_time()
    uncompressed_bytes = 0

    try:
        with zipfile.ZipFile(
            tmp_path,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=6,
        ) as zf:
            for arcname in sorted(entries.keys()):
                if (
                    "\\" in arcname
                    or arcname.startswith("/")
                    or ".." in arcname.split("/")
                ):
                    raise ValueError(f"Unsafe archive entry path: {arcname!r}")

                payload = entries[arcname].read_bytes()
                uncompressed_bytes += len(payload)

                info = zipfile.ZipInfo(filename=arcname, date_time=zip_dt)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3  # Unix / cross-platform standard permissions
                is_exec = arcname.lower().endswith((".exe", ".dll", ".pyd"))
                mode = 0o100755 if is_exec else 0o100644
                info.external_attr = mode << 16
                try:
                    arcname.encode("ascii")
                except UnicodeEncodeError:
                    info.flag_bits |= UTF8_FILENAME_FLAG

                zf.writestr(info, payload)

        tmp_path.replace(zip_path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise

    compressed_bytes = zip_path.stat().st_size
    return {
        "entry_count": len(entries),
        "uncompressed_bytes": uncompressed_bytes,
        "compressed_bytes": compressed_bytes,
    }


def audit_release_zip(zip_path: Path, *, edition: str) -> dict[str, Any]:
    """Strict Pre-Release Audit Gate inspecting every entry of a built release ZIP."""
    if edition not in ("full", "lite"):
        raise ValueError(f"Unknown edition {edition!r}")
    if not zip_path.is_file():
        raise FileNotFoundError(f"Built ZIP archive not found: {zip_path}")

    zip_size = zip_path.stat().st_size
    if zip_size <= MIN_WAA_SIGNER_EXE_BYTES:
        raise AssertionError(
            f"Archive {zip_path.name} is unexpectedly small ({zip_size} bytes)"
        )
    if zip_size > MAX_RELEASE_ZIP_BYTES:
        raise AssertionError(
            f"Archive {zip_path.name} ({zip_size} bytes) exceeds {MAX_RELEASE_ZIP_BYTES} byte limit"
        )

    violations: list[str] = []
    total_uncompressed = 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        corrupt_entry = zf.testzip()
        if corrupt_entry is not None:
            raise AssertionError(
                f"CRC-32 integrity check failed in {zip_path.name} at entry {corrupt_entry!r}"
            )

        infos = zf.infolist()
        if len(infos) > MAX_RELEASE_ENTRY_COUNT:
            violations.append(
                f"Entry count {len(infos)} exceeds safety limit {MAX_RELEASE_ENTRY_COUNT}"
            )

        info_by_name: dict[str, zipfile.ZipInfo] = {}
        for info in infos:
            name = info.filename
            if name in info_by_name:
                violations.append(f"Duplicate ZIP entry: {name}")
            info_by_name[name] = info
            total_uncompressed += info.file_size

            if "\\" in name or name.startswith("/"):
                violations.append(f"Non-normalized entry path: {name}")

            try:
                name.encode("ascii")
            except UnicodeEncodeError:
                if not (info.flag_bits & UTF8_FILENAME_FLAG):
                    violations.append(
                        f"Non-ASCII entry missing UTF-8 filename flag (0x800): {name}"
                    )

            low = name.lower()
            parts = low.split("/")
            basename = parts[-1]
            is_root = "/" not in name.rstrip("/")

            # 1. ZERO .bat files anywhere in the archive
            if low.endswith(".bat"):
                violations.append(f"Forbidden .bat file in archive: {name}")

            # 2. ZERO .sh, Dockerfile, docker-compose files anywhere in the archive
            if (
                low.endswith(".sh")
                or basename == ".dockerignore"
                or basename.startswith("dockerfile")
                or basename.startswith("docker-compose")
            ):
                violations.append(f"Forbidden Linux/Docker file in archive: {name}")

            # 3. ZERO .cs / .csproj source files anywhere in the archive
            if low.endswith((".cs", ".csproj")):
                violations.append(f"Forbidden C# source/project file in archive: {name}")

            # 4. ZERO .dll or .pdb files in archive root (and zero .pdb anywhere)
            if is_root and low.endswith((".dll", ".pdb")):
                violations.append(
                    f"Forbidden .dll/.pdb file in archive root next to EXE: {name}"
                )
            elif low.endswith(".pdb"):
                violations.append(f"Forbidden debug symbol .pdb file in archive: {name}")

            # 5. ZERO data/accounts, .env, pyvenv.cfg, caches, or dev folders anywhere
            if low.startswith(FORBIDDEN_ARCHIVE_PREFIXES) or low in {
                p.rstrip("/") for p in FORBIDDEN_ARCHIVE_PREFIXES
            }:
                violations.append(f"Forbidden directory entry in archive: {name}")
            if (
                low.startswith("windows-desktop/")
                and name not in ALLOWED_WINDOWS_DESKTOP_ENTRIES
            ):
                violations.append(
                    f"Forbidden windows-desktop file in archive (only windows-desktop/desktop_main.py allowed): {name}"
                )
            if "data/accounts" in low:
                violations.append(f"Forbidden user account data path in archive: {name}")
            if _is_dotenv_secret_filename(basename):
                violations.append(f"Forbidden .env file in archive: {name}")
            if basename == "pyvenv.cfg":
                violations.append(
                    f"Forbidden pyvenv.cfg file in archive (breaks relocatability): {name}"
                )
            if "__pycache__" in parts or low.endswith((".pyc", ".pyo")):
                violations.append(f"Forbidden Python bytecode cache in archive: {name}")

        if total_uncompressed > MAX_RELEASE_UNCOMPRESSED_BYTES:
            violations.append(
                f"Total uncompressed size {total_uncompressed} exceeds {MAX_RELEASE_UNCOMPRESSED_BYTES}"
            )

        # 6. Root EXE and mandatory shared files check
        required_entries = (
            DESKTOP_EXE_NAME,
            "main.py",
            "windows-desktop/desktop_main.py",
            "config.yaml",
            "requirements.txt",
            "VERSION.txt",
            GUIDE_TXT_NAME,
            "waa-signer/bin/waa-signer.exe",
            "src/aistudio_api/main.py",
            "src/aistudio_api/static/index.html",
            "extension/manifest.json",
            "extension-firefox/manifest.json",
            "extension-firefox/aistudio-pg-cookie-sync.xpi",
            *ALLOWED_SCRIPTS,
        )
        for req in required_entries:
            if req not in info_by_name:
                violations.append(f"Missing required archive entry: {req}")
            elif info_by_name[req].file_size <= 0:
                violations.append(f"Required archive entry is empty (0 bytes): {req}")

        if (
            DESKTOP_EXE_NAME in info_by_name
            and info_by_name[DESKTOP_EXE_NAME].file_size <= MIN_DESKTOP_EXE_BYTES
        ):
            violations.append(
                f"Root {DESKTOP_EXE_NAME} is smaller than {MIN_DESKTOP_EXE_BYTES} bytes"
            )
        if (
            "waa-signer/bin/waa-signer.exe" in info_by_name
            and info_by_name["waa-signer/bin/waa-signer.exe"].file_size
            <= MIN_WAA_SIGNER_EXE_BYTES
        ):
            violations.append(
                f"waa-signer/bin/waa-signer.exe is smaller than {MIN_WAA_SIGNER_EXE_BYTES} bytes"
            )

        # 7. Audit staged desktop static assets (JS/CSS presence & zero removed server bloat)
        static_js_entries = [
            n
            for n, inf in info_by_name.items()
            if n.startswith("src/aistudio_api/static/assets/")
            and n.lower().endswith(".js")
            and inf.file_size > 0
        ]
        static_css_entries = [
            n
            for n, inf in info_by_name.items()
            if n.startswith("src/aistudio_api/static/assets/")
            and n.lower().endswith(".css")
            and inf.file_size > 0
        ]
        if not static_js_entries:
            violations.append(
                "Missing non-empty src/aistudio_api/static/assets/*.js bundles in archive"
            )
        if not static_css_entries:
            violations.append(
                "Missing non-empty src/aistudio_api/static/assets/*.css bundles in archive"
            )

        for js_entry in static_js_entries:
            js_text = zf.read(js_entry).decode("utf-8", errors="replace")
            for bloat_str in FORBIDDEN_DESKTOP_UI_BLOAT_STRINGS:
                if bloat_str in js_text:
                    violations.append(
                        f"Staged desktop bundle {js_entry} still contains removed server bloat string {bloat_str!r}"
                    )

        # 8. Verify archived config.yaml & VERSION.txt contents
        if "config.yaml" in info_by_name:
            cfg_txt = zf.read("config.yaml").decode("utf-8")
            _audit_clean_config_yaml(
                cfg_txt, source_label=f"{zip_path.name}:config.yaml"
            )
        if "VERSION.txt" in info_by_name:
            ver_txt = zf.read("VERSION.txt").decode("utf-8")
            if DESKTOP_EXE_NAME not in ver_txt:
                violations.append(
                    f"{zip_path.name}:VERSION.txt launch line was not updated to {DESKTOP_EXE_NAME}"
                )
            if DESKTOP_VERSION_LABEL not in ver_txt:
                violations.append(
                    f"{zip_path.name}:VERSION.txt missing {DESKTOP_VERSION_LABEL!r}"
                )
            if "start.bat" in ver_txt or "start.sh" in ver_txt:
                violations.append(
                    f"{zip_path.name}:VERSION.txt still references legacy start.bat/start.sh"
                )

        # 9. Edition-specific runtime/python check
        runtime_entries = [
            n for n in info_by_name if n == "runtime" or n.startswith("runtime/")
        ]
        if edition == "full":
            if "runtime/python/python.exe" not in info_by_name:
                violations.append(
                    "Full archive is missing runtime/python/python.exe"
                )
            elif (
                info_by_name["runtime/python/python.exe"].file_size
                <= MIN_PYTHON_EXE_BYTES
            ):
                violations.append("Full archive runtime/python/python.exe is too small")
            has_site_pkg = any(
                n.lower().startswith("runtime/python/lib/site-packages/")
                for n in runtime_entries
            )
            if not has_site_pkg:
                violations.append(
                    "Full archive is missing runtime/python/Lib/site-packages/*"
                )
        else:
            if runtime_entries:
                violations.append(
                    f"Lite archive MUST NOT contain runtime/, found {len(runtime_entries)} entries (e.g. {runtime_entries[0]})"
                )

    if violations:
        formatted = "\n  - ".join(violations[:25])
        raise AssertionError(
            f"Pre-release audit failed for {zip_path.name} ({len(violations)} violation(s)):\n  - {formatted}"
        )

    return {
        "edition": edition,
        "archive": zip_path.name,
        "size_bytes": zip_size,
        "size_mib": round(zip_size / (1024 * 1024), 2),
        "uncompressed_bytes": total_uncompressed,
        "entry_count": len(infos),
    }


verify_built_zip = audit_release_zip


def compute_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            hasher.update(chunk)
    return hasher.hexdigest()


def write_sha256sums(
    out_dir: Path,
    records: list[dict[str, Any]],
) -> Path:
    """Write SHA256SUMS.txt recording SHA-256 digests and exact byte sizes."""
    lines = [
        "# AI Studio PG 反代 · Windows x64 Desktop Release Checksums & Byte Sizes",
    ]
    for rec in records:
        lines.append(
            f"# {rec['archive']}: size_bytes={rec['size_bytes']} ({rec['size_mib']:.2f} MiB), entries={rec['entry_count']}"
        )
    for rec in records:
        lines.append(f"{rec['sha256']}  {rec['archive']}")

    sha_path = out_dir / SHA256SUMS_NAME
    sha_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return sha_path


def package_windows_desktop(
    *,
    exe_path: Path,
    portable_python: Path,
    out_dir: Path,
    repo_root: Path | None = None,
    desktop_static: Path | None = None,
) -> dict[str, Any]:
    """Verify inputs, build Full & Lite release ZIPs, run strict audit gate, and write SHA256SUMS.txt."""
    started_at = time.monotonic()
    resolved_root = (repo_root or _default_repo_root()).resolve()
    resolved_static = (
        desktop_static.resolve()
        if desktop_static is not None
        else (resolved_root / "windows-desktop" / "dist-static").resolve()
    )
    resolved_exe = exe_path.resolve()
    resolved_py = portable_python.resolve()
    resolved_out = out_dir.resolve()

    verify_inputs(
        repo_root=resolved_root,
        exe_path=resolved_exe,
        portable_python=resolved_py,
        desktop_static=resolved_static,
    )

    base_entries = collect_base_entries(
        repo_root=resolved_root,
        exe_path=resolved_exe,
        desktop_static=resolved_static,
    )
    runtime_entries = collect_portable_python_entries(resolved_py)

    full_entries = dict(base_entries)
    full_entries.update(runtime_entries)
    lite_entries = dict(base_entries)

    resolved_out.mkdir(parents=True, exist_ok=True)
    full_zip_path = resolved_out / FULL_ZIP_NAME
    lite_zip_path = resolved_out / LITE_ZIP_NAME

    write_deterministic_zip(full_zip_path, full_entries)
    write_deterministic_zip(lite_zip_path, lite_entries)

    full_audit = verify_built_zip(full_zip_path, edition="full")
    lite_audit = verify_built_zip(lite_zip_path, edition="lite")

    full_audit["sha256"] = compute_sha256(full_zip_path)
    full_audit["path"] = str(full_zip_path)
    lite_audit["sha256"] = compute_sha256(lite_zip_path)
    lite_audit["path"] = str(lite_zip_path)

    records = [full_audit, lite_audit]
    sha_file = write_sha256sums(resolved_out, records)

    return {
        "ok": True,
        "out_dir": str(resolved_out),
        "desktop_static": str(resolved_static),
        "sha256sums": str(sha_file),
        "elapsed_seconds": round(time.monotonic() - started_at, 2),
        "packages": {
            "full": full_audit,
            "lite": lite_audit,
        },
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Package and audit AI Studio PG Proxy Windows Desktop (Full + Lite) release ZIPs."
    )
    parser.add_argument(
        "--exe",
        required=True,
        help=f"Path to compiled '{DESKTOP_EXE_NAME}' single-file desktop executable.",
    )
    parser.add_argument(
        "--portable-python",
        required=True,
        help="Path to prepared relocatable CPython 3.12 directory (without pyvenv.cfg).",
    )
    parser.add_argument(
        "--desktop-static",
        default="",
        help=(
            "Path to compiled desktop Web UI static directory containing index.html and assets/ "
            "(defaults to <repo-root>/windows-desktop/dist-static)."
        ),
    )
    parser.add_argument(
        "--out-dir",
        default="dist",
        help="Output directory for Full/Lite ZIPs and SHA256SUMS.txt (default: dist).",
    )
    parser.add_argument(
        "--repo-root",
        default="",
        help="Optional repository root override (defaults to two levels above scripts/).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    summary = package_windows_desktop(
        exe_path=Path(args.exe),
        portable_python=Path(args.portable_python),
        out_dir=Path(args.out_dir),
        repo_root=Path(args.repo_root) if args.repo_root else None,
        desktop_static=Path(args.desktop_static) if args.desktop_static else None,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
