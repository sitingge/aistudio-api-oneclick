"""Runtime configuration helpers."""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

# 加载 .env 文件（如果存在）
load_dotenv()

DEFAULT_TEXT_MODEL = os.getenv("AISTUDIO_DEFAULT_TEXT_MODEL", "gemini-flash-latest")


def _load_env(*names: str) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value not in (None, ""):
            return value
    return None


def _load_bool_env(*names: str, default: bool) -> bool:
    value = _load_env(*names)
    if value is None:
        return default
    return value not in ("0", "false", "False")


def _load_web_password() -> str | None:
    return os.getenv("AISTUDIO_WEB_PASSWORD") or os.getenv("AISTUDIO_ADMIN_PASSWORD")


def _load_dump_requests_env() -> bool:
    """检查 DEBUG / AISTUDIO_DEBUG 环境变量是否启用请求转储。

    注意：此环境变量专用于触发请求详细信息转储 (Dump)，不影响日志输出级别。
    """
    val = _load_env("DEBUG", "AISTUDIO_DEBUG", "AISTUDIO_DUMP_REQUESTS")
    if val is None:
        return False
    return val.strip().lower() in ("1", "true", "yes", "on", "dump", "y", "t")


def _load_dump_to_file_env() -> bool:
    """检查 AISTUDIO_DUMP_FILE / AISTUDIO_DUMP_TO_FILE 环境变量是否启用将请求转储持久化保存到文件。"""
    val = _load_env("AISTUDIO_DUMP_FILE", "AISTUDIO_DUMP_TO_FILE")
    if val is None:
        return False
    return val.strip().lower() in ("1", "true", "yes", "on", "dump", "y", "t")


_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_DATA_DIR = _PROJECT_ROOT / "data"
_DEFAULT_CONFIG_PATH = _PROJECT_ROOT / "config.yaml"
_TEMPLATE_CONFIG_PATHS = (
    _PROJECT_ROOT / "defaults" / "config.yaml",
    _DEFAULT_CONFIG_PATH,
)


def resolve_config_file(config_path: str | os.PathLike[str] | None = None) -> Path:
    """解析配置文件路径（优先使用 AISTUDIO_CONFIG_FILE 环境变量）。

    若目标路径配置文件不存在，则自动从内置配置模板初始化复制，绝不覆盖已有配置文件。
    """
    if config_path is not None:
        target = Path(config_path)
    else:
        override = os.getenv("AISTUDIO_CONFIG_FILE")
        target = Path(override) if override else _DEFAULT_CONFIG_PATH

    if not target.exists():
        from aistudio_api.infrastructure.utils.common import atomic_write_text

        for template in _TEMPLATE_CONFIG_PATHS:
            if template.is_file():
                try:
                    if template.resolve() == target.resolve():
                        break
                except OSError:
                    pass
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(
                        target,
                        template.read_text(encoding="utf-8"),
                        mode=0o600,
                    )
                    break
                except OSError:
                    pass
    return target


def resolve_data_dir() -> Path:
    """解析数据存储根目录（优先使用 AISTUDIO_DATA_DIR 环境变量）。"""
    override = os.getenv("AISTUDIO_DATA_DIR")
    if override:
        path = Path(override).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path
    _DEFAULT_DATA_DIR.mkdir(parents=True, exist_ok=True)
    return _DEFAULT_DATA_DIR.resolve()


def resolve_stats_file() -> Path:
    """解析调用量与 Token 统计持久化文件路径（优先使用 AISTUDIO_STATS_FILE）。"""
    override = os.getenv("AISTUDIO_STATS_FILE")
    if override:
        path = Path(override).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    return resolve_data_dir() / "stats.json"


def resolve_rotator_state_file() -> Path:
    """解析账号调度与 429 冷却状态持久化文件路径（优先使用 AISTUDIO_ROTATOR_STATE_FILE）。"""
    override = os.getenv("AISTUDIO_ROTATOR_STATE_FILE")
    if override:
        path = Path(override).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    return resolve_data_dir() / "rotator_state.json"


_AUTH_SEARCH_ROOTS = [
    _DEFAULT_DATA_DIR,  # 项目内 data/ 目录
]


def discover_auth_file() -> str | None:
    override = os.getenv("AISTUDIO_AUTH_FILE")
    if override:
        return override

    for root in _AUTH_SEARCH_ROOTS:
        if not root.is_dir():
            continue
        # 优先从 registry.json 读取活跃账号
        registry_path = root / "accounts" / "registry.json"
        if registry_path.exists():
            try:
                registry = json.loads(registry_path.read_text(encoding="utf-8"))
                active_id = registry.get("active_account_id")
                if active_id:
                    auth_path = root / "accounts" / active_id / "auth.json"
                    if auth_path.exists():
                        return str(auth_path)
            except (json.JSONDecodeError, KeyError):
                pass
    return None


def _normalize_proxy_url(
    raw: str | None, *, default_scheme: str = "http"
) -> str | None:
    """将各种代理格式规范为带协议头的 URL（兼容 httpx 与 Go waa-signer）。"""
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.lower() in ("none", "off", "direct", "disabled", "false"):
        return None

    # Windows 注册表 ProxyServer 可能是分协议格式：http=127.0.0.1:7890;https=127.0.0.1:7890;socks=127.0.0.1:10808
    if "=" in text and "://" not in text.split("=", 1)[0]:
        mapping: dict[str, str] = {}
        for item in text.split(";"):
            part = item.strip()
            if "=" not in part:
                continue
            key, _, val = part.partition("=")
            k = key.strip().lower()
            v = val.strip()
            if k and v:
                mapping[k] = v
        for key, scheme in (
            ("https", "http"),
            ("http", "http"),
            ("socks", "socks5"),
            ("socks5", "socks5"),
        ):
            if key in mapping:
                return _normalize_proxy_url(mapping[key], default_scheme=scheme)
        return None

    if "://" in text:
        scheme, _, rest = text.partition("://")
        s = scheme.strip().lower()
        rest = rest.strip()
        if not rest:
            return None
        if s in ("socks", "socks5h", "socks4", "socks4a"):
            return f"socks5://{rest}"
        if s in ("http", "https", "socks5"):
            return f"{s}://{rest}"
        return f"{default_scheme}://{rest}"

    return f"{default_scheme}://{text}"


def _read_windows_system_proxy_signature() -> tuple[int, str, str] | None:
    """轻量读取 Windows 注册表系统代理原始状态（仅读内存注册表，不做任何端口扫描）。"""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            try:
                enabled_raw, _ = winreg.QueryValueEx(key, "ProxyEnable")
                enabled = 1 if int(enabled_raw or 0) == 1 else 0
            except OSError:
                enabled = 0
            try:
                server_raw, _ = winreg.QueryValueEx(key, "ProxyServer")
                server = str(server_raw or "").strip()
            except OSError:
                server = ""
            try:
                pac_raw, _ = winreg.QueryValueEx(key, "AutoConfigURL")
                pac_url = str(pac_raw or "").strip()
            except OSError:
                pac_url = ""
            return (enabled, server, pac_url)
    except Exception:
        return None


_COMMON_LOCAL_PROXY_PORTS: tuple[int, ...] = (
    7897,
    7890,
    7891,
    10808,
    10809,
    10810,
    1080,
    1081,
    2080,
    2081,
    17890,
    20171,
    33210,
    4780,
    8889,
    9910,
)

_PAC_PROXY_RE = re.compile(
    r"\b(HTTPS?|SOCKS5?|PROXY)\s+([0-9A-Za-z.\-\[\]:]+:\d{2,5})",
    re.IGNORECASE,
)


def _is_local_proxy_reachable(proxy_url: str | None, *, timeout: float = 0.08) -> bool:
    """检查本地环回代理端口当前是否处于监听状态；远端代理默认视为可达。"""
    if not proxy_url:
        return False
    try:
        parsed = urlparse(proxy_url)
        host = (parsed.hostname or "").strip().lower()
        port = parsed.port
        if not host or not port:
            return False
        if host not in ("127.0.0.1", "localhost", "::1"):
            return True
        target_host = "127.0.0.1" if host == "localhost" else host
        family = socket.AF_INET6 if ":" in target_host else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            return s.connect_ex((target_host, port)) == 0
    except Exception:
        return False


def _extract_proxy_from_pac(pac_url: str) -> str | None:
    """兼容 PAC / AutoConfigURL 模式：仅允许 http/https 本机回环 PAC 并禁止外部重定向。"""
    url = (pac_url or "").strip()
    if not url:
        return None
    try:
        parsed = urlparse(url)
        scheme = (parsed.scheme or "").strip().lower()
        host = (parsed.hostname or "").strip().lower()
        if scheme not in ("http", "https") or host not in (
            "127.0.0.1",
            "localhost",
            "::1",
        ):
            return None

        import urllib.error
        import urllib.request

        class _NoExternalRedirectHandler(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                redir = urlparse(newurl)
                r_scheme = (redir.scheme or "").strip().lower()
                r_host = (redir.hostname or "").strip().lower()
                if r_scheme not in ("http", "https") or r_host not in (
                    "127.0.0.1",
                    "localhost",
                    "::1",
                ):
                    raise urllib.error.HTTPError(
                        newurl,
                        code,
                        "Blocked non-loopback or non-HTTP(S) PAC redirect",
                        headers,
                        fp,
                    )
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoExternalRedirectHandler(),
        )
        with opener.open(url, timeout=0.6) as resp:
            body = resp.read(65536).decode("utf-8", errors="ignore")
        for match in _PAC_PROXY_RE.finditer(body):
            kind = match.group(1).upper()
            addr = match.group(2).strip()
            proxy_scheme = "socks5" if kind.startswith("SOCKS") else "http"
            cand = _normalize_proxy_url(addr, default_scheme=proxy_scheme)
            if cand and _is_local_proxy_reachable(cand):
                return cand
    except Exception:
        pass
    return None


def _discover_macos_system_proxy() -> str | None:
    """读取 macOS 系统代理设置（scutil --proxy，兼容 Clash / Surge / V2RayU 等）。"""
    if sys.platform != "darwin":
        return None
    try:
        import subprocess

        out = subprocess.check_output(
            ["scutil", "--proxy"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        )
    except Exception:
        return None

    kv: dict[str, str] = {}
    for line in out.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        kv[k.strip()] = v.strip()

    for enable_key, host_key, port_key, scheme in (
        ("HTTPSEnable", "HTTPSProxy", "HTTPSPort", "http"),
        ("HTTPEnable", "HTTPProxy", "HTTPPort", "http"),
        ("SOCKSEnable", "SOCKSProxy", "SOCKSPort", "socks5"),
    ):
        if kv.get(enable_key) == "1" and kv.get(host_key) and kv.get(port_key):
            normalized = _normalize_proxy_url(
                f"{kv[host_key]}:{kv[port_key]}", default_scheme=scheme
            )
            if normalized:
                return normalized
    if kv.get("ProxyAutoConfigEnable") == "1" and kv.get("ProxyAutoConfigURLString"):
        pac_proxy = _extract_proxy_from_pac(kv["ProxyAutoConfigURLString"])
        if pac_proxy:
            return pac_proxy
    return None


def _discover_windows_system_proxy() -> str | None:
    """读取 Windows 系统代理设置（支持 Clash / Clash Verge / v2rayN 等任意端口及 PAC，无需开 TUN）。"""
    sig = _read_windows_system_proxy_signature()
    if sig is not None:
        enabled, server, pac_url = sig
        if enabled == 1 and server:
            normalized = _normalize_proxy_url(server)
            if normalized:
                return normalized
        if pac_url:
            pac_proxy = _extract_proxy_from_pac(pac_url)
            if pac_proxy:
                return pac_proxy
        return None
    try:
        if sys.platform != "win32":
            return None
        import urllib.request

        proxies = urllib.request.getproxies()
        for k in ("https", "http", "socks", "all"):
            val = proxies.get(k)
            if val:
                normalized = _normalize_proxy_url(
                    str(val), default_scheme="socks5" if k == "socks" else "http"
                )
                if normalized:
                    return normalized
    except Exception:
        pass
    return None


def _is_http_proxy_endpoint(proxy_url: str | None, *, timeout: float = 0.2) -> bool:
    """确认本地监听端口确实是可用的 HTTP 代理，而不是普通 Web / Node.js 服务。

    仅做 TCP 连通检查会把恰好占用 8889 等常见代理端口的开发服务误判为代理。
    这里发送一次 ``CONNECT aistudio.google.com:443``，只有代理返回 ``HTTP/1.x 200``
    才认定为 HTTP 代理；普通服务常见的 400/404/非 HTTP 响应都会被拒绝。
    """
    if not proxy_url:
        return False
    try:
        parsed = urlparse(proxy_url)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").strip()
        port = parsed.port
        if scheme not in ("http", "https") or not host or not port:
            return False
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(
                b"CONNECT aistudio.google.com:443 HTTP/1.1\r\n"
                b"Host: aistudio.google.com:443\r\n"
                b"Proxy-Connection: keep-alive\r\n\r\n"
            )
            data = b""
            while len(data) < 512 and b"\r\n" not in data:
                chunk = s.recv(256)
                if not chunk:
                    break
                data += chunk
        return bool(re.match(rb"^HTTP/\d+(?:\.\d+)?\s+200\b", data, re.IGNORECASE))
    except Exception:
        return False


def _probe_common_local_proxy_ports(*, exclude: str | None = None) -> str | None:
    """按需探测常见本地代理端口，并用 HTTP CONNECT 握手排除撞埠的普通服务。"""
    exclude_norm = (exclude or "").strip().lower()
    for port in _COMMON_LOCAL_PROXY_PORTS:
        cand = f"http://127.0.0.1:{port}"
        if exclude_norm and cand.lower() == exclude_norm:
            continue
        if _is_http_proxy_endpoint(cand):
            return cand
    return None


def _read_env_proxy_signature() -> tuple[str | None, str | None]:
    explicit_override = os.getenv("AISTUDIO_PROXY")
    if explicit_override is not None and explicit_override.strip():
        return ("explicit", explicit_override.strip())
    for env_key in (
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        val = os.environ.get(env_key)
        if val and val.strip():
            return ("env", val.strip())
    return (None, None)


def discover_proxy_url(*, allow_port_probe: bool = False) -> str | None:
    kind, raw = _read_env_proxy_signature()
    if kind == "explicit":
        return _normalize_proxy_url(raw)
    if kind == "env":
        normalized_env = _normalize_proxy_url(raw)
        if normalized_env:
            return normalized_env

    # 优先读取系统代理（Windows 注册表 / macOS scutil，兼容任意端口的代理软件，无需开 TUN）
    win_proxy = _discover_windows_system_proxy()
    if win_proxy:
        return win_proxy

    mac_proxy = _discover_macos_system_proxy()
    if mac_proxy:
        return mac_proxy

    if allow_port_probe:
        return _probe_common_local_proxy_ports()
    return None


_PROXY_STATE_LOCK = threading.RLock()
_PROXY_STATE_INITIALIZED: bool = False
_PROXY_STATE_SIGNATURE: tuple[object, ...] | None = None
_PROXY_STATE_VALUE: str | None = None
_LAST_ERROR_PROBE_TS: float = 0.0


def _resolve_proxy_from_signatures(
    env_sig: tuple[str | None, str | None],
    win_sig: tuple[int, str, str] | None,
    *,
    allow_probe: bool,
    verify_local: bool = False,
    exclude_port: str | None = None,
) -> str | None:
    if env_sig[0] in ("explicit", "env"):
        return _normalize_proxy_url(env_sig[1])

    if win_sig is not None:
        enabled, server, pac_url = win_sig
        value: str | None = None
        if enabled == 1 and server:
            cand = _normalize_proxy_url(server)
            if cand and (not verify_local or _is_local_proxy_reachable(cand)):
                value = cand
        if value is None and pac_url:
            value = _extract_proxy_from_pac(pac_url)
        # 启动阶段若系统代理明确关闭，allow_probe 为 False，保持直连/TUN，绝不猜本地端口；
        # 真正的网络失败会走 refresh_proxy_on_network_error()，显式允许后才重新探测。
        if value is None and allow_probe:
            value = _probe_common_local_proxy_ports(exclude=exclude_port)
        return value

    return discover_proxy_url(allow_port_probe=allow_probe)


def get_current_proxy_url(
    *, force_refresh: bool = False, probe_ports: bool = False
) -> str | None:
    """事件式感知代理变化：平时不扫描端口；仅当环境变量或 Windows 系统代理值变化或显式刷新时才更新。"""
    global _PROXY_STATE_INITIALIZED, _PROXY_STATE_SIGNATURE, _PROXY_STATE_VALUE

    with _PROXY_STATE_LOCK:
        env_sig = _read_env_proxy_signature()
        win_sig = _read_windows_system_proxy_signature()
        current_sig: tuple[object, ...] = (env_sig, win_sig)

        if (
            _PROXY_STATE_INITIALIZED
            and not force_refresh
            and not probe_ports
            and current_sig == _PROXY_STATE_SIGNATURE
        ):
            return _PROXY_STATE_VALUE

        sig_changed = _PROXY_STATE_INITIALIZED and current_sig != _PROXY_STATE_SIGNATURE
        # 启动阶段默认只信任环境变量/系统代理；系统代理明确关闭时保持直连/TUN，不盲扫本地端口。
        # 仅当 Windows 明确开启系统代理或配置了 PAC 时，才允许在启动时校验/回退探测常见端口。
        allow_probe = probe_ports
        if (
            not _PROXY_STATE_INITIALIZED
            and win_sig is not None
            and (win_sig[0] == 1 or bool(win_sig[2]))
        ):
            allow_probe = True
        # 首次初始化同样校验注册表记录的本地代理端口是否真在监听，防止残留死端口导致首次启动直接超时
        verify_local = (
            (not _PROXY_STATE_INITIALIZED)
            or force_refresh
            or sig_changed
            or probe_ports
        )
        if (
            sig_changed
            and win_sig is not None
            and (win_sig[0] == 1 or bool(win_sig[2]))
        ):
            allow_probe = True

        value = _resolve_proxy_from_signatures(
            env_sig,
            win_sig,
            allow_probe=allow_probe,
            verify_local=verify_local,
        )

        _PROXY_STATE_INITIALIZED = True
        _PROXY_STATE_SIGNATURE = current_sig
        _PROXY_STATE_VALUE = value
        return value


def refresh_proxy_on_network_error(
    *, failed_proxy: str | None = None, min_interval: float = 2.0
) -> tuple[str | None, bool]:
    """仅在网络/WAA 实际发生断连或超时错误时触发一次代理与端口自动检测（平时零扫描）。

    返回 ``(new_proxy_url, changed)``。典型场景：用户运行途中关闭 TUN 切到系统代理，
    或切换代理软件导致端口变更，当前连接报错后自动探测新端口并热切。
    """
    global \
        _PROXY_STATE_INITIALIZED, \
        _PROXY_STATE_SIGNATURE, \
        _PROXY_STATE_VALUE, \
        _LAST_ERROR_PROBE_TS

    if getattr(settings, "_has_proxy_url_override", False):
        return (settings._proxy_url_override, False)

    with _PROXY_STATE_LOCK:
        now = time.monotonic()
        old_value = _PROXY_STATE_VALUE if _PROXY_STATE_INITIALIZED else failed_proxy
        env_sig = _read_env_proxy_signature()
        win_sig = _read_windows_system_proxy_signature()
        current_sig: tuple[object, ...] = (env_sig, win_sig)
        sig_changed = (
            not _PROXY_STATE_INITIALIZED or current_sig != _PROXY_STATE_SIGNATURE
        )

        # 若注册表签名没变且刚探测过，直接返回当前值，避免并发请求重复探测
        if not sig_changed and (now - _LAST_ERROR_PROBE_TS) < min_interval:
            return (_PROXY_STATE_VALUE, False)

        _LAST_ERROR_PROBE_TS = now

        # 若旧本地代理端口已经不通，探测时跳过该死端口
        exclude_dead: str | None = None
        if failed_proxy and not _is_local_proxy_reachable(failed_proxy):
            exclude_dead = failed_proxy

        new_value = _resolve_proxy_from_signatures(
            env_sig,
            win_sig,
            allow_probe=True,
            verify_local=True,
            exclude_port=exclude_dead,
        )
        _PROXY_STATE_INITIALIZED = True
        _PROXY_STATE_SIGNATURE = current_sig
        _PROXY_STATE_VALUE = new_value
        changed = new_value != old_value
        return (new_value, changed)


_WATCHER_LOCK = threading.Lock()
_WATCHER_THREAD: threading.Thread | None = None
_WATCHER_STOP_EVENT: int | None = None


def _bind_win32_proxy_watcher_apis():
    """显式声明 64 位安全的 Win32 ctypes 函数签名，避免句柄截断。"""
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.CreateEventW.argtypes = [
        wintypes.LPVOID,
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    kernel32.CreateEventW.restype = wintypes.HANDLE

    kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    kernel32.SetEvent.restype = wintypes.BOOL

    kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
    kernel32.ResetEvent.restype = wintypes.BOOL

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD

    kernel32.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    kernel32.WaitForMultipleObjects.restype = wintypes.DWORD

    advapi32.RegNotifyChangeKeyValue.argtypes = [
        wintypes.HKEY,
        wintypes.BOOL,
        wintypes.DWORD,
        wintypes.HANDLE,
        wintypes.BOOL,
    ]
    advapi32.RegNotifyChangeKeyValue.restype = wintypes.LONG
    return advapi32, kernel32


def start_windows_proxy_watcher() -> bool:
    """启动零轮询的 Windows 系统代理注册表事件监听线程（内核等待，平时 0 扫描 0 CPU）。"""
    global _WATCHER_THREAD, _WATCHER_STOP_EVENT

    if sys.platform != "win32":
        return False

    with _WATCHER_LOCK:
        if _WATCHER_THREAD is not None and _WATCHER_THREAD.is_alive():
            return True

        try:
            _, kernel32 = _bind_win32_proxy_watcher_apis()
            stop_event = int(kernel32.CreateEventW(None, True, False, None) or 0)
            if not stop_event:
                return False
            _WATCHER_STOP_EVENT = stop_event
        except Exception:
            return False

        def _watch_loop() -> None:
            import logging
            import winreg
            from ctypes import wintypes

            log = logging.getLogger("aistudio_api.proxy_watcher")
            advapi32, k32 = _bind_win32_proxy_watcher_apis()
            reg_notify_change_last_set = 0x00000004
            wait_object_0 = 0x00000000
            wait_object_1 = 0x00000001
            infinite = 0xFFFFFFFF

            notify_event = int(k32.CreateEventW(None, True, False, None) or 0)
            if not notify_event:
                return
            try:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
                    0,
                    winreg.KEY_NOTIFY | winreg.KEY_READ,
                ) as key:
                    hkey = int(key.handle)
                    handles = (wintypes.HANDLE * 2)(stop_event, notify_event)
                    while True:
                        k32.ResetEvent(notify_event)
                        rc = advapi32.RegNotifyChangeKeyValue(
                            hkey,
                            False,
                            reg_notify_change_last_set,
                            notify_event,
                            True,
                        )
                        if rc != 0:
                            break
                        res = k32.WaitForMultipleObjects(2, handles, False, infinite)
                        if res == wait_object_0 or res != wait_object_1:
                            break
                        # 注册表发生写入：轻微防抖 150ms 等待代理软件把 ProxyEnable 与 ProxyServer 都写完
                        if k32.WaitForSingleObject(stop_event, 150) == wait_object_0:
                            break
                        prev_proxy = _PROXY_STATE_VALUE
                        new_proxy = get_current_proxy_url(force_refresh=True)
                        if new_proxy != prev_proxy:
                            from aistudio_api.infrastructure.utils.common import (
                                redact_proxy_url,
                            )

                            log.info(
                                "监听到 Windows 系统代理切换，已自动检测端口: %s -> %s",
                                redact_proxy_url(prev_proxy) or "直连/TUN",
                                redact_proxy_url(new_proxy) or "直连/TUN",
                            )
            except Exception as exc:
                log.debug("Windows 系统代理监听结束: %s", exc)
            finally:
                k32.CloseHandle(notify_event)

        thread = threading.Thread(
            target=_watch_loop,
            name="win-proxy-watcher",
            daemon=True,
        )
        _WATCHER_THREAD = thread
        thread.start()
        return True


def stop_windows_proxy_watcher() -> None:
    """优雅停止 Windows 系统代理事件监听线程。"""
    global _WATCHER_THREAD, _WATCHER_STOP_EVENT

    if sys.platform != "win32":
        return
    with _WATCHER_LOCK:
        stop_event = _WATCHER_STOP_EVENT
        thread = _WATCHER_THREAD
        _WATCHER_STOP_EVENT = None
        _WATCHER_THREAD = None
    if stop_event:
        try:
            _, kernel32 = _bind_win32_proxy_watcher_apis()
            kernel32.SetEvent(stop_event)
            if thread is not None and thread.is_alive():
                thread.join(timeout=1.5)
            kernel32.CloseHandle(stop_event)
        except Exception:
            pass


def resolve_timezone() -> str:
    """解析系统或配置时区（优先使用 AISTUDIO_TIMEZONE 环境变量）。"""
    override = os.getenv("AISTUDIO_TIMEZONE")
    if override and override.strip():
        return override.strip()
    try:
        from datetime import datetime

        tz = datetime.now().astimezone().tzinfo
        if tz:
            tz_str = str(tz)
            if "/" in tz_str:
                return tz_str
    except Exception:
        pass
    return "America/Los_Angeles"


def _read_server_config_from_yaml() -> dict[str, object]:
    """轻量读取 config.yaml 中的 server 段（避免与 model_defaults 循环导入）。"""
    try:
        import yaml

        cfg_path = resolve_config_file()
        if not cfg_path.is_file():
            return {}
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("server"), dict):
            return dict(raw["server"])
    except Exception:
        pass
    return {}


def _is_docker_runtime() -> bool:
    """检测当前是否运行于 Docker/容器环境中。"""
    return (
        Path("/.dockerenv").exists()
        or Path("/run/.containerenv").exists()
        or os.getenv("AISTUDIO_DOCKER_SUPERVISED") == "1"
    )


def _default_listen_host() -> str:
    """非 Docker 环境默认仅绑定 127.0.0.1；容器内默认绑定 0.0.0.0 以便宿主机端口映射。"""
    return "0.0.0.0" if _is_docker_runtime() else "127.0.0.1"


def normalize_listen_host(raw: object, *, strict: bool = False) -> str:
    """校验并规范化服务监听地址（支持 0.0.0.0 / 127.0.0.1 / :: / ::1 / 合法 IP / localhost）。"""
    import ipaddress

    text = str(raw or "").strip()
    if not text:
        if strict:
            raise ValueError("监听地址不能为空")
        return _default_listen_host()
    if text.lower() == "localhost":
        return "127.0.0.1"
    try:
        addr = ipaddress.ip_address(text)
        return str(addr)
    except ValueError as exc:
        if strict:
            raise ValueError(
                f"无效的监听地址: {text}（请填写 0.0.0.0、127.0.0.1 或合法本机 IP）"
            ) from exc
        return _default_listen_host()


def normalize_listen_port(raw: object, *, strict: bool = False) -> int:
    """校验并规范化服务监听端口（1 ~ 65535）。"""
    if isinstance(raw, bool):
        if strict:
            raise ValueError("监听端口必须是 1~65535 之间的整数")
        return 8080
    try:
        port = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        if strict:
            raise ValueError("监听端口必须是 1~65535 之间的整数") from exc
        return 8080
    if not (1 <= port <= 65535):
        if strict:
            raise ValueError("监听端口必须在 1~65535 范围内")
        return 8080
    return port


def resolve_server_port() -> int:
    """解析默认监听端口：优先 AISTUDIO_PORT 环境变量，其次 config.yaml 的 server.port，默认 8080。"""
    env_val = _load_env("AISTUDIO_PORT")
    if env_val is not None:
        return normalize_listen_port(env_val, strict=False)
    server_cfg = _read_server_config_from_yaml()
    if "port" in server_cfg and server_cfg["port"] is not None:
        return normalize_listen_port(server_cfg["port"], strict=False)
    return 8080


def resolve_server_host() -> str:
    """解析默认监听地址：优先 AISTUDIO_HOST / AISTUDIO_BIND_IP 环境变量，其次 config.yaml 的 server.host，非容器默认 127.0.0.1。"""
    env_val = _load_env("AISTUDIO_HOST", "AISTUDIO_BIND_IP")
    if env_val is not None:
        return normalize_listen_host(env_val, strict=False)
    server_cfg = _read_server_config_from_yaml()
    if "host" in server_cfg and server_cfg["host"] is not None:
        return normalize_listen_host(server_cfg["host"], strict=False)
    return _default_listen_host()


@dataclass(slots=True)
class Settings:
    port: int = resolve_server_port()
    host: str = resolve_server_host()
    auth_file: str | None = discover_auth_file()
    tmp_dir: str = os.getenv("AISTUDIO_TMP_DIR", tempfile.gettempdir())
    _proxy_url_override: str | None = None
    _has_proxy_url_override: bool = False
    web_password: str | None = _load_web_password()
    api_keys: frozenset[str] = frozenset()
    timezone: str = resolve_timezone()
    data_dir: str = str(resolve_data_dir())
    accounts_dir: str = os.getenv("AISTUDIO_ACCOUNTS_DIR", "")
    stats_file: str = str(resolve_stats_file())
    rotator_state_file: str = str(resolve_rotator_state_file())
    config_file: str = str(resolve_config_file())
    persist_stats: bool = _load_bool_env("AISTUDIO_PERSIST_STATS", default=True)
    persist_rotator: bool = _load_bool_env("AISTUDIO_PERSIST_ROTATOR", default=True)
    dump_requests: bool = _load_dump_requests_env()
    dump_to_file: bool = _load_dump_to_file_env()
    dump_dir: str = os.getenv("AISTUDIO_DUMP_DIR", str(_PROJECT_ROOT / "dumps"))
    log_level: str = "INFO"

    @property
    def proxy_url(self) -> str | None:
        """动态返回当前有效代理，运行期切换代理软件或端口时自动生效。"""
        if self._has_proxy_url_override:
            return self._proxy_url_override
        return get_current_proxy_url()

    @proxy_url.setter
    def proxy_url(self, value: str | None) -> None:
        self._proxy_url_override = value
        self._has_proxy_url_override = True

    def reset_proxy_override(self) -> None:
        """清除运行时覆盖，恢复环境变量/系统代理/自动探测流程。"""
        self._proxy_url_override = None
        self._has_proxy_url_override = False

    @property
    def auth_enabled(self) -> bool:
        """网页管理端鉴权是否开启（支持环境变量 AISTUDIO_WEB_PASSWORD 或网页端自定义密码）。"""
        if (self.web_password or "").strip():
            return True
        try:
            from aistudio_api.application.admin_access import admin_access_store

            return admin_access_store.has_ui_password()
        except Exception:
            return False


settings = Settings()


def _classify_proxy_source(effective_url: str | None) -> tuple[str, str]:
    """根据当前环境证据给出有效代理的来源（不重新扫描端口）。"""
    env_kind, env_raw = _read_env_proxy_signature()
    if getattr(settings, "_has_proxy_url_override", False):
        if effective_url is None:
            return "runtime_direct", "控制台强制直连"
        return "runtime_override", "控制台手动指定"

    if env_kind in ("explicit", "env"):
        normalized = _normalize_proxy_url(env_raw)
        if normalized == effective_url:
            if env_kind == "explicit":
                if normalized is None:
                    return "env_direct", "环境变量 AISTUDIO_PROXY 指定直连"
                return "env_explicit", "环境变量 AISTUDIO_PROXY"
            return "env", "HTTP(S)_PROXY / ALL_PROXY 环境变量"

    win_sig = _read_windows_system_proxy_signature()
    if win_sig is not None:
        enabled, server, pac_url = win_sig
        system_url = _normalize_proxy_url(server) if enabled == 1 and server else None
        if system_url and system_url == effective_url:
            return "system", "Windows 系统代理"
        if pac_url and effective_url:
            return "pac", "Windows PAC 自动配置"
        if effective_url:
            return "auto_probe", "本地代理端口自动探测"
        if enabled == 0 and not pac_url:
            return "direct", "直连 / TUN（系统代理已关闭）"
        return "direct", "直连 / TUN"

    if effective_url:
        return "auto_probe", "本地代理端口自动探测"
    return "direct", "直连 / TUN"


def get_proxy_status() -> dict[str, object]:
    """返回当前生效代理（已脱敏账密）、来源与运行时强直连状态，供 /config 和诊断 UI 展示。"""
    from aistudio_api.infrastructure.utils.common import redact_proxy_url

    effective_url = settings.proxy_url
    safe_url = redact_proxy_url(effective_url)
    source, source_label = _classify_proxy_source(effective_url)
    env_kind, env_raw = _read_env_proxy_signature()
    runtime_direct = (
        bool(getattr(settings, "_has_proxy_url_override", False))
        and effective_url is None
    )
    env_direct = env_kind == "explicit" and _normalize_proxy_url(env_raw) is None
    win_sig = _read_windows_system_proxy_signature()
    return {
        "url": safe_url,
        "configured": bool(effective_url),
        "source": source,
        "source_label": source_label,
        "runtime_direct": runtime_direct,
        "env_direct": env_direct,
        "forced_direct": runtime_direct or env_direct,
        "system_proxy_enabled": bool(win_sig and win_sig[0] == 1),
    }


def set_proxy_mode(mode: str) -> dict[str, object]:
    """切换运行时代理模式：``direct`` 强制直连，``auto`` 恢复自动检测。"""
    normalized = mode.strip().lower()
    if normalized not in ("direct", "auto"):
        raise ValueError("代理模式必须是 direct 或 auto")
    if normalized == "direct":
        settings.proxy_url = None
    else:
        settings.reset_proxy_override()
        get_current_proxy_url(force_refresh=True)
    return {"ok": True, **get_proxy_status()}
