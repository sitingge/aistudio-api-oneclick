"""最近错误环形缓冲：把每一次对客户端可见的报错完整留档，供控制台查看与复制。

设计目标：
1. **不丢信息**：状态码、错误类型、上游原始消息、请求路径、模型、账号、耗时、堆栈片段全部保留；
2. **不占内存**：固定长度环形缓冲（默认 200 条），超过自动淘汰最旧记录；
3. **可定位**：每条记录带 ``err_xxx`` 编号，API 错误响应里也会回传该编号，用户报错时可直接对照。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
import traceback
from collections import deque
from contextlib import suppress
from pathlib import Path
from typing import Any

from aistudio_api.infrastructure.utils.common import atomic_write_text

_MAX_BODY_CHARS = 20000
_CAPACITY = max(20, min(2000, int(os.getenv("AISTUDIO_ERROR_BUFFER", "200") or 200)))

_buffer: deque[dict[str, Any]] = deque(maxlen=_CAPACITY)
_lock = threading.Lock()
_totals: dict[str, int] = {}
_loaded_path: str | None = None

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(cookie|password|passwd|pwd|token|api[_-]?key|authorization|secret|sapisid|__secure-)"
)
# 模型计数与配额参数名称里包含 "token"，但并非凭据密钥，不应被打码以方便排障
_BENIGN_TOKEN_KEY_RE = re.compile(
    r"(?i)^(?:"
    r"max_?(?:output|completion|prompt|input|thinking|reasoning)?_?tokens?"
    r"|(?:prompt|completion|input|output|total|cached|cached_?content|reasoning|thinking|thoughts|candidates|tool_?use_?prompt|billable)_?tokens?(?:_?count)?"
    r"|tokens?_?(?:count|limit|budget|used)"
    r"|thinking_?budget"
    r")$"
)
_SENSITIVE_COOKIE_RE = re.compile(
    r"(?i)((?:__Secure-|__Host-)?(?:1P|3P)?(?:SAPISID|APISID|HSID|SSID|SIDCC|PSIDTS|PSID|LSID|SID|NID|OSID)\s*=\s*)([^;\s\"'&,}\]]+)"
)
_SENSITIVE_BEARER_RE = re.compile(
    r"(?i)\b(Bearer|Basic|SAPISIDHASH)\s+([^\s\"'&,}\]]+)"
)
_SENSITIVE_API_KEY_RE = re.compile(r"\b(sk-[A-Za-z0-9_\-]{6,})\b")
_SENSITIVE_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:key|api[_-]?key|token|access[_-]?token|password|passwd|auth|secret)=)([^&#\s\"']+)"
)
_SENSITIVE_KV_SECRET_RE = re.compile(
    r"(?i)([\"']?(?:password|new_password|current_password|cookie|cookies|set-cookie|api_key|token|x-aistudio-ext-token|authorization)[\"']?\s*[:=]\s*[\"']?)([^\"'\r\n,}\]]+)"
)
_PROXY_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^:@/\s]+:[^@/\s]+@)")


def _sanitize_text(text: str | None) -> str | None:
    if text is None:
        return None
    s = _safe_utf8(str(text)) or ""
    if not s:
        return s
    s = _PROXY_USERINFO_RE.sub(r"\1***@", s)
    s = _SENSITIVE_COOKIE_RE.sub(r"\1***", s)
    s = _SENSITIVE_BEARER_RE.sub(r"\1 ***", s)
    s = _SENSITIVE_API_KEY_RE.sub("sk-***", s)
    s = _SENSITIVE_QUERY_SECRET_RE.sub(r"\1***", s)
    return _SENSITIVE_KV_SECRET_RE.sub(r"\1***", s)


def _sanitize_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 16:
        return "[truncated]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _sanitize_text(value)
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            k_str = str(k)
            if _SENSITIVE_KEY_RE.search(k_str) and not _BENIGN_TOKEN_KEY_RE.match(k_str):
                sanitized[k_str] = "***"
            else:
                sanitized[k_str] = _sanitize_value(v, depth=depth + 1)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, depth=depth + 1) for item in value]
    return _sanitize_text(str(value))


def _resolve_persist_path() -> Path | None:
    """错误记录落盘路径：默认 data/errors.jsonl，可用 AISTUDIO_ERROR_FILE 覆盖。"""
    override = os.getenv("AISTUDIO_ERROR_FILE", "").strip()
    if override:
        path = Path(override)
        with suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
        return path
    try:
        from aistudio_api.config import resolve_data_dir

        path = resolve_data_dir() / "errors.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    except Exception:
        return None


def _safe_utf8(value: str | None) -> str | None:
    """清除孤立 UTF-16 代理项（如半个 emoji），防止 JSON/UTF-8 编码报 500。"""
    if value is None:
        return None
    text = str(value)
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-8", errors="replace").decode("utf-8")


def _load_persisted_locked() -> None:
    """持锁加载上次落盘报错（目录变化时自动重新加载，保证测试与多数据目录隔离）。"""
    global _loaded_path
    path = _resolve_persist_path()
    path_key = str(path.resolve()) if path is not None else ""
    if _loaded_path == path_key:
        return
    _loaded_path = path_key
    _buffer.clear()
    _totals.clear()
    if path is None or not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[
            -_CAPACITY:
        ]
    except Exception:
        return
    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            item = json.loads(text)
        except Exception:
            continue
        if isinstance(item, dict) and item.get("id"):
            _buffer.append(item)
            key = f"{item.get('status')}:{item.get('code') or 'unknown'}"
            _totals[key] = _totals.get(key, 0) + 1


def _append_persisted_locked(record: dict[str, Any]) -> None:
    path = _resolve_persist_path()
    if path is None:
        return
    try:
        raw_line = json.dumps(record, ensure_ascii=False, default=str)
        safe_line = _safe_utf8(raw_line) or ""
        if os.name != "nt":
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8", errors="replace") as fh:
                fh.write(safe_line + "\n")
            with suppress(OSError):
                path.chmod(0o600)
        else:
            with path.open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(safe_line + "\n")
        # 超过 8MB 时在锁内原子截断，仅保留最后 capacity 条，防止并发写损坏文件
        if path.stat().st_size > 8 * 1024 * 1024:
            keep = path.read_text(encoding="utf-8", errors="replace").splitlines()[
                -_CAPACITY:
            ]
            atomic_write_text(path, "\n".join(keep) + "\n", mode=0o600)
    except Exception:
        return


def _clip(text: str | None, limit: int = _MAX_BODY_CHARS) -> str | None:
    if not text:
        return None
    value = _sanitize_text(str(text)) or ""
    if len(value) <= limit:
        return value
    return value[:limit] + f"\n…[已截断，原始长度 {len(value)} 字符]"


def record_error(
    *,
    path: str,
    status: int,
    message: str,
    code: str | None = None,
    model: str | None = None,
    account_id: str | None = None,
    auth_user: str | None = None,
    account_email: str | None = None,
    client_ip: str | None = None,
    method: str = "POST",
    duration_ms: float | None = None,
    detail: Any = None,
    exc: BaseException | None = None,
    upstream_body: str | None = None,
    source: str = "http",
) -> dict[str, Any]:
    """记录一条错误并返回记录（含 error_id），自动对敏感字段与凭据脱敏。"""
    # 没有显式传账号时，用请求上下文里的「本次尝试账号」，保证每条报错都能对上是哪个号
    from aistudio_api.infrastructure.utils.attempt_context import (
        current_attempt_account,
    )

    ctx = current_attempt_account() or {}
    account_id = account_id or ctx.get("account_id")
    auth_user = auth_user or ctx.get("auth_user")
    account_email = account_email or ctx.get("account_email")
    model = model or ctx.get("model")
    if not client_ip:
        with suppress(Exception):
            from aistudio_api.infrastructure.utils import activity_log

            req_ctx = activity_log.current_request_context()
            client_ip = req_ctx.get("client_ip") or None

    sanitized_detail = _sanitize_value(detail) if detail is not None else None
    serialized_detail = (
        json.dumps(sanitized_detail, ensure_ascii=False, default=str)
        if sanitized_detail is not None and not isinstance(sanitized_detail, str)
        else sanitized_detail
    )
    raw_tb = (
        "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        if exc is not None
        else None
    )

    error_id = f"err_{secrets.token_hex(6)}"
    record: dict[str, Any] = {
        "id": error_id,
        "ts": time.time(),
        "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        "method": _safe_utf8(method),
        "path": _sanitize_text(path),
        "status": int(status),
        "code": _safe_utf8(code),
        "message": _sanitize_text(str(message)) or "",
        "model": _safe_utf8(model),
        "account_id": _safe_utf8(account_id),
        "auth_user": _safe_utf8(auth_user),
        "account_email": _safe_utf8(account_email),
        "client_ip": _safe_utf8(client_ip),
        "duration_ms": round(duration_ms, 1) if duration_ms is not None else None,
        "source": source,
        "upstream_body": _clip(upstream_body),
        "detail": _clip(serialized_detail),
        "traceback": _clip(raw_tb),
        "exc_type": type(exc).__name__ if exc is not None else None,
    }
    with _lock:
        _load_persisted_locked()
        _buffer.append(record)
        key = f"{status}:{code or 'unknown'}"
        _totals[key] = _totals.get(key, 0) + 1
        _append_persisted_locked(record)
    return record


def list_errors(limit: int = 100, *, status: int | None = None) -> list[dict[str, Any]]:
    """按时间倒序返回最近错误。"""
    with _lock:
        _load_persisted_locked()
        items = list(_buffer)
    if status is not None:
        items = [it for it in items if int(it.get("status") or 0) == status]
    items.reverse()
    return items[: max(1, min(500, limit))]


def get_error(error_id: str) -> dict[str, Any] | None:
    with _lock:
        _load_persisted_locked()
        for item in _buffer:
            if item.get("id") == error_id:
                return item
    return None


def clear_errors() -> int:
    with _lock:
        _load_persisted_locked()
        count = len(_buffer)
        _buffer.clear()
        _totals.clear()
        path = _resolve_persist_path()
        if path is not None and path.is_file():
            with suppress(OSError):
                atomic_write_text(path, "", mode=0o600)
    return count


def summary() -> dict[str, Any]:
    with _lock:
        _load_persisted_locked()
        return {
            "count": len(_buffer),
            "capacity": _CAPACITY,
            "totals": dict(_totals),
        }


__all__ = [
    "clear_errors",
    "get_error",
    "list_errors",
    "record_error",
    "summary",
]
