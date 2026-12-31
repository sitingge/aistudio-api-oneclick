"""Unified logging subsystem and request dump instrumentation.

Provides standardized log formatting, dynamic log level adjustments,
and full-payload request dumping controlled via the DEBUG environment
variable or web configuration.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
from collections import deque
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

_UNIFIED_LOG_FORMAT = "%(asctime)s [%(levelname)s] [%(name)s] %(message)s"
_UNIFIED_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# ANSI Color codes for TTY output
_COLORS = {
    "DEBUG": "\033[36m",  # Cyan
    "INFO": "\033[32m",  # Green
    "WARNING": "\033[33m",  # Yellow
    "ERROR": "\033[31m",  # Red
    "CRITICAL": "\033[1;31m",  # Bold Red
}
_RESET = "\033[0m"
# 请求路径等外部输入会进日志：转义控制字符，防止有人借此清屏、改标题或伪造终端输出（保留换行与制表符）
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _console_supports_color() -> bool:
    """控制台能否正确显示 ANSI 颜色；旧版 Windows 控制台要先开启 VT 模式，否则会显示成 ``□[33m`` 乱码。"""
    stream = sys.stderr
    if os.getenv("NO_COLOR") or not (hasattr(stream, "isatty") and stream.isatty()):
        return False
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        std_error_handle = -12
        enable_virtual_terminal_processing = 0x0004
        handle = kernel32.GetStdHandle(std_error_handle)
        mode = wintypes.DWORD(0)
        if (
            not handle
            or handle == -1
            or not kernel32.GetConsoleMode(handle, ctypes.byref(mode))
        ):
            return False
        if mode.value & enable_virtual_terminal_processing:
            return True
        return bool(
            kernel32.SetConsoleMode(
                handle, mode.value | enable_virtual_terminal_processing
            )
        )
    except Exception:
        return False


class UnifiedFormatter(logging.Formatter):
    """Unified formatter supporting optional ANSI colors on TTY streams."""

    def __init__(self, use_color: bool | None = None) -> None:
        super().__init__(fmt=_UNIFIED_LOG_FORMAT, datefmt=_UNIFIED_DATE_FORMAT)
        if use_color is None:
            use_color = _console_supports_color()
        self.use_color = use_color

    def formatMessage(self, record: logging.LogRecord) -> str:
        record.message = _CONTROL_CHARS_RE.sub(
            lambda m: f"\\x{ord(m.group()):02x}", record.message
        )
        return super().formatMessage(record)

    def format(self, record: logging.LogRecord) -> str:
        orig_levelname = record.levelname
        if self.use_color and record.levelname in _COLORS:
            color = _COLORS[record.levelname]
            record.levelname = f"{color}{record.levelname}{_RESET}"
        else:
            record.levelname = record.levelname

        try:
            return super().format(record)
        finally:
            record.levelname = orig_levelname


_root_handler: logging.Handler | None = None
_ring_handler: logging.Handler | None = None
_file_handler: logging.Handler | None = None
_log_buffer: deque[dict[str, object]] = deque(maxlen=500)
_log_lock = threading.Lock()
_log_seq = 0
_current_level: str = "INFO"
_dump_requests_override: bool | None = None
_dump_to_file_override: bool | None = None
_dump_dir_override: str | None = None


class _RingLogHandler(logging.Handler):
    """在内存中保留最近 500 条后端运行日志，供控制台实时查看与排查。"""

    def emit(self, record: logging.LogRecord) -> None:
        global _log_seq
        try:
            msg = record.getMessage()
            if record.exc_info:
                msg = f"{msg}\n{logging.Formatter().formatException(record.exc_info)}"
            try:
                msg.encode("utf-8")
            except UnicodeEncodeError:
                msg = msg.encode("utf-8", errors="replace").decode("utf-8")
            ts = record.created or time.time()
            entry = {
                "ts": ts,
                "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
                "level": record.levelname,
                "logger": record.name,
                "message": msg,
            }
            with _log_lock:
                _log_seq += 1
                entry["id"] = _log_seq
                _log_buffer.append(entry)
        except Exception:
            pass


def get_recent_logs(
    *, limit: int = 200, level: str | None = None
) -> list[dict[str, object]]:
    """读取最近内存缓冲的后端运行日志（最新在前）。"""
    want_level = (level or "").strip().upper()
    with _log_lock:
        items = list(_log_buffer)
    if want_level and want_level != "ALL":
        items = [x for x in items if str(x.get("level") or "").upper() == want_level]
    items.reverse()
    return items[: max(1, min(500, int(limit)))]


def clear_recent_logs() -> int:
    with _log_lock:
        count = len(_log_buffer)
        _log_buffer.clear()
        return count


def is_dump_to_file_enabled() -> bool:
    """检查是否启用将请求与响应转储至本地文件。

    优先级：
    1. 运行时动态配置 (_dump_to_file_override)
    2. 环境变量 AISTUDIO_DUMP_FILE / AISTUDIO_DUMP_TO_FILE
    3. config.yaml 中 logging.dump_to_file
    4. 当 dump_requests 开启时，若 dump_to_file 未显式禁用则默认开启
    """
    global _dump_to_file_override
    if _dump_to_file_override is not None:
        return _dump_to_file_override

    for name in ("AISTUDIO_DUMP_FILE", "AISTUDIO_DUMP_TO_FILE"):
        val = os.getenv(name)
        if val is not None:
            return val.strip().lower() in ("1", "true", "yes", "on", "dump", "y", "t")

    from aistudio_api.config import settings

    if getattr(settings, "dump_to_file", False):
        return True

    try:
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_logging_settings,
        )

        cfg = get_configured_logging_settings()
        if cfg.get("dump_to_file_configured"):
            return bool(cfg["dump_to_file"])
        return bool(cfg.get("dump_requests", False)) or is_debug_env_active()
    except Exception:
        return is_debug_env_active()


def set_dump_to_file(enabled: bool | None) -> None:
    """动态设置是否将转储数据持久化为文件。"""
    global _dump_to_file_override
    _dump_to_file_override = enabled
    from aistudio_api.config import _load_dump_to_file_env, settings

    settings.dump_to_file = enabled if enabled is not None else _load_dump_to_file_env()


def validate_safe_dump_dir(raw_dir: str | Path) -> Path:
    """校验 dump_dir 必须位于 dumps/ 或 data/dumps/ 子目录内，严禁指向 data 根、data/accounts 或 static/。"""
    from aistudio_api.config import _PROJECT_ROOT, resolve_data_dir

    raw_text = str(raw_dir).strip()
    if not raw_text:
        raise ValueError("dump_dir 不能为空")
    candidate = Path(raw_text).expanduser().resolve()
    data_root = resolve_data_dir().resolve()
    accounts_dir = (data_root / "accounts").resolve()
    allowed_roots = (
        (data_root / "dumps").resolve(),
        (_PROJECT_ROOT / "dumps").resolve(),
    )
    if candidate in (data_root, accounts_dir) or candidate.is_relative_to(accounts_dir):
        raise ValueError(
            "dump_dir 禁止指向 data/ 根目录或 data/accounts/ 凭据目录，请使用 dumps/ 或 data/dumps/ 子目录"
        )
    if not any(
        candidate == root or candidate.is_relative_to(root) for root in allowed_roots
    ):
        raise ValueError(
            "dump_dir 仅允许位于 dumps/ 或 data/dumps/ 子目录内（防止混入凭据目录或越界写入）"
        )
    return candidate


def get_dump_dir() -> Path:
    """获取或创建请求转储文件存放目录（强制约束在安全目录边界内）。"""
    global _dump_dir_override
    from aistudio_api.config import _PROJECT_ROOT, settings

    default_dir = (_PROJECT_ROOT / "dumps").resolve()
    candidates: list[str] = []
    if _dump_dir_override:
        candidates.append(_dump_dir_override)
    val = os.getenv("AISTUDIO_DUMP_DIR")
    if val and val.strip():
        candidates.append(val.strip())
    try:
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_logging_settings,
        )

        cfg = get_configured_logging_settings()
        custom_dir = str(cfg.get("dump_dir") or "").strip()
        if custom_dir:
            candidates.append(custom_dir)
    except Exception:
        pass
    cfg_dir = getattr(settings, "dump_dir", None)
    if cfg_dir and str(cfg_dir).strip():
        candidates.append(str(cfg_dir).strip())

    for cand in candidates:
        try:
            safe_p = validate_safe_dump_dir(cand)
            safe_p.mkdir(parents=True, exist_ok=True)
            return safe_p
        except Exception:
            continue

    default_dir.mkdir(parents=True, exist_ok=True)
    return default_dir


def set_dump_dir(dump_dir: str | Path | None) -> None:
    """动态设置转储文件存放目录（拒绝越界目录）。"""
    global _dump_dir_override
    from aistudio_api.config import _PROJECT_ROOT, settings

    if dump_dir is not None and str(dump_dir).strip():
        safe_p = validate_safe_dump_dir(dump_dir)
        _dump_dir_override = str(safe_p)
        settings.dump_dir = str(safe_p)
    else:
        _dump_dir_override = None
        settings.dump_dir = os.getenv("AISTUDIO_DUMP_DIR", str(_PROJECT_ROOT / "dumps"))


def is_debug_env_active() -> bool:
    """检查是否通过 DEBUG / AISTUDIO_DEBUG 环境变量显式启用了请求转储。

    注意：此环境变量专用于触发请求信息 Dump，绝不作为显示 DEBUG 级别日志的依据。
    """
    for name in ("DEBUG", "AISTUDIO_DEBUG", "AISTUDIO_DUMP_REQUESTS"):
        val = os.getenv(name)
        if val is not None and val.strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
            "dump",
            "y",
            "t",
        ):
            return True
    return False


def is_dump_requests_enabled() -> bool:
    """判断当前是否开启了请求信息转储 (Dump) 功能。

    优先级：
    1. 运行时动态配置 (_dump_requests_override)
    2. DEBUG / AISTUDIO_DEBUG 环境变量
    3. config.yaml 中 logging.dump_requests 配置
    """
    global _dump_requests_override
    if _dump_requests_override is not None:
        return _dump_requests_override

    if is_debug_env_active():
        return True

    from aistudio_api.config import settings

    if getattr(settings, "dump_requests", False):
        return True

    try:
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_logging_settings,
        )

        cfg = get_configured_logging_settings()
        return bool(cfg.get("dump_requests", False))
    except Exception:
        return False


def set_dump_requests(enabled: bool | None) -> None:
    """动态更新请求转储开关。"""
    global _dump_requests_override
    _dump_requests_override = enabled
    from aistudio_api.config import _load_dump_requests_env, settings

    settings.dump_requests = (
        enabled if enabled is not None else _load_dump_requests_env()
    )


def get_log_level() -> str:
    """获取当前全局配置的日志级别名称 (如 'INFO', 'DEBUG')。"""
    return _current_level


def set_log_level(level: str | int) -> None:
    """动态设置全局与 aistudio 系列日志器的日志级别。"""
    global _current_level
    if isinstance(level, int):
        level_name = logging.getLevelName(level)
    else:
        level_name = str(level).strip().upper()

    numeric_level = getattr(logging, level_name, logging.INFO)
    _current_level = level_name

    root = logging.getLogger()
    root.setLevel(numeric_level)

    aistudio_logger = logging.getLogger("aistudio")
    aistudio_logger.setLevel(numeric_level)

    # 同步更新已挂载的 handler 级别
    if _root_handler:
        _root_handler.setLevel(numeric_level)

    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(logger_name).setLevel(numeric_level)

    # 非 DEBUG 模式下静默外部 HTTP 客户端的冗余网络日志
    httpx_level = logging.DEBUG if level_name == "DEBUG" else logging.WARNING
    for logger_name in ("httpx", "httpcore"):
        logging.getLogger(logger_name).setLevel(httpx_level)


def disable_windows_console_quick_edit() -> bool:
    """在 Windows 控制台下禁用 QuickEdit 快速编辑模式，避免误点窗口选中文本挂起 WriteConsoleW 导致整进程假死。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        std_input_handle = -10
        enable_quick_edit_mode = 0x0040
        enable_extended_flags = 0x0080

        handle = kernel32.GetStdHandle(std_input_handle)
        if not handle or handle == -1:
            return False
        mode = wintypes.DWORD(0)
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        new_mode = (mode.value & ~enable_quick_edit_mode) | enable_extended_flags
        if new_mode == mode.value:
            return True
        return bool(kernel32.SetConsoleMode(handle, new_mode))
    except Exception:
        return False


def setup_logging(level: str | int = "INFO") -> None:
    """初始化全局日志系统并统一所有子系统的格式与输出。"""
    global _root_handler, _ring_handler, _file_handler
    disable_windows_console_quick_edit()

    formatter = UnifiedFormatter()
    plain_formatter = UnifiedFormatter(use_color=False)

    root = logging.getLogger()
    if _ring_handler is None:
        _ring_handler = _RingLogHandler()

    if _file_handler is None:
        try:
            from aistudio_api.config import settings

            log_dir = Path(getattr(settings, "data_dir", "data"))
            log_dir.mkdir(parents=True, exist_ok=True)
            _file_handler = RotatingFileHandler(
                log_dir / "gateway.log",
                maxBytes=5 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            _file_handler.setFormatter(plain_formatter)
        except Exception:
            _file_handler = None

    if _root_handler is None:
        _root_handler = logging.StreamHandler(sys.stderr)
    _root_handler.setFormatter(formatter)

    # 内存环形缓冲与文件日志排在控制台 StreamHandler 之前：
    # 即使极端情况下控制台输出受阻，gateway.log 依然优先落盘。
    ordered_handlers: list[logging.Handler] = [_ring_handler]
    if _file_handler is not None:
        ordered_handlers.append(_file_handler)
    ordered_handlers.append(_root_handler)
    keep_ids = {id(h) for h in ordered_handlers}

    def _replace_handlers(target_logger: logging.Logger) -> None:
        old_handlers = list(target_logger.handlers)
        target_logger.handlers.clear()
        for old_h in old_handlers:
            if id(old_h) not in keep_ids and isinstance(old_h, logging.FileHandler):
                try:
                    old_h.close()
                except Exception:
                    pass
        for handler in ordered_handlers:
            target_logger.addHandler(handler)

    _replace_handlers(root)

    # 将 uvicorn 与 httpx 的日志器也接入统一格式与内存/文件记录
    for logger_name in (
        "uvicorn",
        "uvicorn.error",
        "uvicorn.access",
        "httpx",
        "httpcore",
    ):
        lgr = logging.getLogger(logger_name)
        _replace_handlers(lgr)
        lgr.propagate = False

    set_log_level(level)


def get_logger(name: str = "aistudio") -> logging.Logger:
    """获取遵循统一命名空间的日志器实例。"""
    if not name.startswith("aistudio.") and name != "aistudio":
        full_name = f"aistudio.{name}"
    else:
        full_name = name
    return logging.getLogger(full_name)


dump_logger = get_logger("dump")

_SENSITIVE_FIELD_RE = re.compile(
    r"(?i)(authorization|api[_-]?key|^key$|cookie|set-cookie|token|secret|password|passwd|auth)"
)
_URL_KEY_RE = re.compile(
    r"(?i)([?&](?:key|api[_-]?key|token|access[_-]?token|password|passwd|pwd|auth|secret|client_secret)=)([^&#]+)"
)
_DUMP_FILE_LOCK = threading.Lock()
_DEFAULT_MAX_DUMP_FILES = 200
_DEFAULT_MAX_DUMP_TOTAL_BYTES = 100 * 1024 * 1024


def _get_dump_limits() -> tuple[int, int]:
    try:
        max_files = max(
            1,
            int(os.getenv("AISTUDIO_MAX_DUMP_FILES", str(_DEFAULT_MAX_DUMP_FILES))),
        )
    except ValueError:
        max_files = _DEFAULT_MAX_DUMP_FILES
    try:
        max_bytes = max(
            1024 * 1024,
            int(
                os.getenv("AISTUDIO_MAX_DUMP_BYTES", str(_DEFAULT_MAX_DUMP_TOTAL_BYTES))
            ),
        )
    except ValueError:
        max_bytes = _DEFAULT_MAX_DUMP_TOTAL_BYTES
    return max_files, max_bytes


def _prune_dump_dir_locked(dump_folder: Path) -> None:
    """对 dumps/ 目录执行滚动文件数量与总大小上限裁剪。"""
    max_files, max_bytes = _get_dump_limits()
    entries: list[tuple[float, int, Path]] = []
    total_size = 0
    try:
        for item in dump_folder.iterdir():
            if not item.is_file() or item.suffix != ".json":
                continue
            if item.name == "latest_request.json":
                continue
            try:
                st = item.stat()
            except OSError:
                continue
            total_size += st.st_size
            entries.append((st.st_mtime, st.st_size, item))
    except OSError:
        return

    if len(entries) <= max_files and total_size <= max_bytes:
        return
    entries.sort(key=lambda x: x[0])
    remaining_files = len(entries)
    for _mtime, fsize, fpath in entries:
        if remaining_files <= max_files and total_size <= max_bytes:
            break
        try:
            fpath.unlink(missing_ok=True)
            remaining_files -= 1
            total_size = max(0, total_size - fsize)
        except OSError:
            continue


def prune_dump_dir(dump_folder: Path | None = None) -> None:
    """线程安全地对 dumps/ 目录执行滚动文件数量与总大小上限裁剪。"""
    target = dump_folder
    if target is None:
        from aistudio_api.config import _PROJECT_ROOT

        cand = (_PROJECT_ROOT / "dumps").resolve()
        if not cand.is_dir():
            return
        target = cand
    if not target.is_dir():
        return
    with _DUMP_FILE_LOCK:
        _prune_dump_dir_locked(target)


def _mask_url_secrets(raw_url: str) -> str:
    if not raw_url:
        return raw_url
    from aistudio_api.infrastructure.utils.common import redact_proxy_url

    redacted = redact_proxy_url(raw_url) or raw_url
    return _URL_KEY_RE.sub(lambda m: f"{m.group(1)}***", redacted)


def _mask_sensitive_value(key: str, val: str) -> str:
    if not val:
        return "***"
    k_lower = key.lower()
    if "authorization" in k_lower:
        scheme, sep, _rest = val.strip().partition(" ")
        if sep and scheme and len(scheme) <= 24 and scheme.replace("-", "").isalnum():
            return f"{scheme} ***"
        return "***"
    if _SENSITIVE_FIELD_RE.search(k_lower):
        return "***"
    return val


def _mask_headers(h: dict[str, str] | None) -> dict[str, str]:
    if not h:
        return {}
    return {k: _mask_sensitive_value(k, str(v)) for k, v in h.items()}


def _mask_query_params(qp: dict[str, str] | None) -> dict[str, str]:
    if not qp:
        return {}
    return {k: _mask_sensitive_value(k, str(v)) for k, v in qp.items()}


def dump_request_exchange(
    *,
    req_id: str,
    method: str,
    url: str,
    client: str,
    headers: dict[str, str],
    query_params: dict[str, str],
    body_text: str | None,
    status_code: int,
    elapsed_ms: float,
    response_headers: dict[str, str] | None = None,
    response_text: str | None = None,
    is_stream: bool = False,
    model: str | None = None,
    account_id: str | None = None,
    auth_user: str | None = None,
    token_usage: dict[str, object] | None = None,
    finish_reason: str | None = None,
    error_detail: str | None = None,
    emit_console: bool = True,
) -> None:
    """转储单次完整请求与响应详细信息。"""
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")

    safe_url = _mask_url_secrets(url)
    safe_headers = _mask_headers(headers)
    safe_query_params = _mask_query_params(query_params)
    header_lines = "\n".join(f"    {k}: {v}" for k, v in safe_headers.items())

    # 格式化请求体
    pretty_body = ""
    if body_text:
        try:
            parsed = json.loads(body_text)
            pretty_body = json.dumps(parsed, ensure_ascii=False, indent=2)
        except Exception:
            pretty_body = body_text
        if len(pretty_body) > 4000:
            pretty_body = (
                pretty_body[:4000] + f"\n... [truncated, total {len(body_text)} chars]"
            )
    else:
        pretty_body = "(空请求体)"
    # 格式化响应体
    pretty_resp = ""
    if response_text:
        try:
            parsed = json.loads(response_text)
            pretty_resp = json.dumps(parsed, ensure_ascii=False, indent=2)
        except Exception:
            pretty_resp = response_text
        if len(pretty_resp) > 4000:
            pretty_resp = (
                pretty_resp[:4000]
                + f"\n... [truncated, total {len(response_text)} chars]"
            )
    elif is_stream:
        pretty_resp = f"(流式传输中，已开始分发，截至首包耗时 {elapsed_ms:.1f}ms)"
    else:
        pretty_resp = "(空响应体)"
    safe_resp_headers = _mask_headers(response_headers)
    resp_header_lines = ""
    if response_headers:
        resp_header_lines = (
            "响应头:\n"
            + "\n".join(f"    {k}: {v}" for k, v in safe_resp_headers.items())
            + "\n"
        )
    dump_file_path: Path | None = None
    # 跳过 401/403 未鉴权或拒绝请求的文件落盘，避免扫描器写满磁盘
    if is_dump_to_file_enabled() and int(status_code) not in (401, 403):
        try:
            from aistudio_api.infrastructure.utils.common import atomic_write_text

            dump_folder = get_dump_dir()
            clean_id = re.sub(r"[^\w\-.]", "_", req_id)
            dump_file_path = dump_folder / f"{clean_id}.json"

            parsed_body = None
            if body_text:
                try:
                    parsed_body = json.loads(body_text)
                except Exception:
                    parsed_body = body_text

            parsed_resp = None
            if response_text:
                try:
                    parsed_resp = json.loads(response_text)
                except Exception:
                    parsed_resp = response_text

            # 仅保留去重后的单份脱敏字段，避免双份大报文倍增磁盘占用与泄露敏感凭据
            record_data = {
                "req_id": req_id,
                "timestamp": timestamp,
                "iso_timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "method": method,
                "url": safe_url,
                "client": client,
                "model": model,
                "account_id": account_id,
                "auth_user": auth_user,
                "headers": safe_headers,
                "query_params": safe_query_params,
                "body": parsed_body,
                "status_code": status_code,
                "elapsed_ms": elapsed_ms,
                "is_stream": is_stream,
                "response_headers": safe_resp_headers if response_headers else {},
                "response_body": parsed_resp,
                "token_usage": token_usage,
                "finish_reason": finish_reason,
                "error_detail": error_detail,
            }
            serialized = json.dumps(record_data, ensure_ascii=False, indent=2)
            with _DUMP_FILE_LOCK:
                atomic_write_text(dump_file_path, serialized, mode=0o600)
                latest_file = dump_folder / "latest_request.json"
                atomic_write_text(latest_file, serialized, mode=0o600)
                _prune_dump_dir_locked(dump_folder)
        except Exception as e:
            dump_logger.warning("请求文件转储失败: %s", e)

    file_line = f"转储文件:     {dump_file_path}\n" if dump_file_path else ""
    model_line = f"目标模型:     {model}\n" if model else ""
    acc_line = (
        f"调度账号:     {account_id} (u/{auth_user or '0'})\n" if account_id else ""
    )
    usage_line = (
        f"Token统计:    {json.dumps(token_usage, ensure_ascii=False)}\n"
        if token_usage
        else ""
    )
    finish_line = f"结束原因:     {finish_reason}\n" if finish_reason else ""
    error_line = f"错误详情:     {error_detail}\n" if error_detail else ""
    dump_msg = (
        f"\n==================== [请求报文转储: {req_id}] ====================\n"
        f"记录时间:     {timestamp}\n"
        f"客户端:       {client}\n"
        f"请求接口:     {method} {safe_url}\n"
        f"{model_line}"
        f"{acc_line}"
        f"{file_line}"
        f"查询参数:     {safe_query_params if safe_query_params else '(无)'}\n"
        f"请求头:\n{header_lines}\n"
        f"请求体:\n{pretty_body}\n"
        f"-------------------- [响应报文转储: {req_id}] --------------------\n"
        f"响应状态:     HTTP {status_code}\n"
        f"处理耗时:     {elapsed_ms:.2f} ms\n"
        f"{usage_line}"
        f"{finish_line}"
        f"{error_line}"
        f"{resp_header_lines}"
        f"响应内容:\n{pretty_resp}\n"
        f"==================== [转储结束: {req_id}] ===================="
    )

    if emit_console:
        dump_logger.info(dump_msg)
