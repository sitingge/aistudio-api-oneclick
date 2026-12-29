"""访问拦截与通过审计日志（带来源 IP、精确拦截/通过时间、范围与原因）。

设计目标：
1. **清晰可查**：记录每一次后台访问、API 鉴权、CSRF 拦截与访客申请的「拦截 / 通过」结论、真实 IP 与时间；
2. **防刷屏不挤爆**：后台只读轮询（如页面每 4 秒刷新 /pool/*）在 60 秒内合并计数，不淹没真实登录与拦截记录；
   所有「拦截」事件与「API 调用」「后台写操作」均立即留档；
3. **持久化不丢**：环形缓冲（默认 500 条）+ JSONL 落盘至 ``data/access_audit.jsonl``，超过 8 MiB 自动裁剪。
"""

from __future__ import annotations

import ipaddress
import json
import os
import secrets
import threading
import time
from collections import deque
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

from aistudio_api.infrastructure.utils.common import atomic_write_text

Decision = Literal["blocked", "allowed"]

_CAPACITY = max(
    50, min(5000, int(os.getenv("AISTUDIO_ACCESS_AUDIT_BUFFER", "500") or 500))
)
_SESSION_AUDIT_WINDOW_SECONDS = 1800.0
_BLOCKED_BURST_SECONDS = 2.0

# 扩展长轮询心跳仅在「被拦截」时记录；正常通过属于保活心跳，不刷审计日志
_SILENT_ALLOWED_ADMIN_PATHS: tuple[str, ...] = (
    "/pool/extension/wait",
    "/pool/extension/config",
)

# 控制台只读轮询与页面拉取：同一 IP + 身份在 30 分钟会话窗口内只记一次「通过」，不反复刷屏也不刷出 ×200
_QUIET_ADMIN_POLL_PREFIXES: tuple[str, ...] = (
    "/pool/overview",
    "/pool/activity",
    "/pool/cookies",
    "/pool/errors",
    "/pool/logs",
    "/pool/access-audit",
    "/pool/model-quotas",
    "/pool/enhancements",
    "/pool/experimental-routing",
    "/pool/quota-reset",
    "/pool/network-info",
    "/pool/extension/status",
    "/pool/extension/browsers",
    "/rotation",
    "/api/accounts",
    "/accounts",
    "/config/",
    "/system/update/check",
    "/admin/access",
    "/api-keys",
    "/stats",
)

_buffer: deque[dict[str, Any]] = deque(maxlen=_CAPACITY)
_lock = threading.Lock()
_totals: dict[str, int] = {"blocked": 0, "allowed": 0}
_loaded_path: str | None = None
_last_poll_entry: dict[tuple[str, str, str], dict[str, Any]] = {}
_last_blocked_burst: dict[tuple[str, str, str, int], dict[str, Any]] = {}


def _safe_utf8(value: str | None) -> str:
    if value is None:
        return ""
    text = str(value)
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-8", errors="replace").decode("utf-8")


def classify_ip_source(ip_str: str | None) -> str:
    """将客户端 IP 分类为 本机 / 局域网 / 外网·隧道 / 未知，便于前端直观展示。"""
    clean = (ip_str or "").strip()
    if not clean or clean in ("unknown", "-"):
        return "未知"
    if clean in ("127.0.0.1", "::1", "localhost"):
        return "本机"
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return "外网/隧道"
    if addr.is_loopback:
        return "本机"
    if addr.is_private or addr.is_link_local:
        # 区分真实局域网 RFC1918 与文档测试网段
        rfc1918 = (
            ipaddress.ip_network("10.0.0.0/8"),
            ipaddress.ip_network("172.16.0.0/12"),
            ipaddress.ip_network("192.168.0.0/16"),
            ipaddress.ip_network("fc00::/7"),
            ipaddress.ip_network("fe80::/10"),
        )
        if any(addr.version == net.version and addr in net for net in rfc1918):
            return "局域网"
    return "外网/隧道"


def _resolve_persist_path() -> Path | None:
    override = os.getenv("AISTUDIO_ACCESS_AUDIT_FILE", "").strip()
    if override:
        path = Path(override)
        with suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
        return path
    try:
        from aistudio_api.config import resolve_data_dir

        path = resolve_data_dir() / "access_audit.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    except Exception:
        return None


def _ensure_loaded_locked() -> None:
    global _loaded_path
    path = _resolve_persist_path()
    path_key = str(path.resolve()) if path is not None else ""
    if _loaded_path == path_key:
        return
    _loaded_path = path_key
    _buffer.clear()
    _totals["blocked"] = 0
    _totals["allowed"] = 0
    _last_poll_entry.clear()
    _last_blocked_burst.clear()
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
            dec = str(item.get("decision") or "")
            if dec in _totals:
                _totals[dec] += 1


def _append_persisted_locked(record: dict[str, Any]) -> None:
    path = _resolve_persist_path()
    if path is None:
        return
    try:
        raw_line = json.dumps(record, ensure_ascii=False, default=str)
        safe_line = _safe_utf8(raw_line)
        if os.name != "nt":
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8", errors="replace") as fh:
                fh.write(safe_line + "\n")
            with suppress(OSError):
                path.chmod(0o600)
        else:
            with path.open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(safe_line + "\n")
        if path.stat().st_size > 8 * 1024 * 1024:
            keep = path.read_text(encoding="utf-8", errors="replace").splitlines()[
                -_CAPACITY:
            ]
            atomic_write_text(path, "\n".join(keep) + "\n", mode=0o600)
    except Exception:
        return


def _is_silent_allowed_admin_path(scope: str, method: str, path: str) -> bool:
    return (
        scope == "admin"
        and method.upper() == "GET"
        and path in _SILENT_ALLOWED_ADMIN_PATHS
    )


def _is_quiet_admin_poll(scope: str, method: str, path: str) -> bool:
    return (
        scope == "admin"
        and method.upper() == "GET"
        and path.startswith(_QUIET_ADMIN_POLL_PREFIXES)
    )


def record_access_event(
    *,
    decision: Decision,
    scope: str,
    client_ip: str | None,
    method: str,
    path: str,
    status: int,
    code: str,
    reason: str,
    identity: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """记录一条访问拦截或通过审计事件。"""
    now_ts = time.time()
    now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now_ts))
    clean_ip = _safe_utf8((client_ip or "").strip() or "unknown")[:64]
    clean_method = _safe_utf8(method or "GET").upper()[:12]
    clean_path = _safe_utf8(path or "/")[:240]
    clean_scope = _safe_utf8(scope or "admin")[:32]
    clean_code = _safe_utf8(code or "ok")[:64]
    clean_reason = _safe_utf8(reason or "")[:300]
    clean_identity = _safe_utf8((identity or "").strip())[:80]
    clean_ua = _safe_utf8((user_agent or "").strip())[:160]
    norm_decision: Decision = "blocked" if decision == "blocked" else "allowed"

    # 0) 扩展长轮询心跳（GET /pool/extension/wait）正常通过时不写入审计日志，彻底避免后台心跳刷屏
    if norm_decision == "allowed" and _is_silent_allowed_admin_path(
        clean_scope, clean_method, clean_path
    ):
        return {
            "id": "",
            "ts": now_ts,
            "time": now_str,
            "decision": norm_decision,
            "scope": clean_scope,
            "client_ip": clean_ip,
            "ip_source": classify_ip_source(clean_ip),
            "method": clean_method,
            "path": clean_path,
            "status": int(status),
            "code": clean_code,
            "reason": clean_reason,
            "identity": clean_identity or None,
            "user_agent": clean_ua or None,
            "repeat_count": 1,
            "suppressed": True,
        }

    with _lock:
        _ensure_loaded_locked()

        # 1) 后台只读轮询（GET /stats、/pool/*、/system/update/check 等）在同一 IP+身份的 30 分钟会话窗口内
        #    仅保留首次通过记录，不反复新增行也不刷出 ×20 / ×200 计数；写操作、API 调用与拦截永远立即完整记录。
        if norm_decision == "allowed" and _is_quiet_admin_poll(
            clean_scope, clean_method, clean_path
        ):
            poll_key = (clean_ip, clean_identity, clean_scope)
            prev = _last_poll_entry.get(poll_key)
            if (
                prev is not None
                and (now_ts - float(prev.get("ts") or 0.0))
                < _SESSION_AUDIT_WINDOW_SECONDS
            ):
                prev["last_path"] = clean_path
                return dict(prev)

        # 2) 极高频重复拦截（2 秒内完全同 IP+路径+原因+状态码）合并计数，防止扫描器瞬间冲垮环形队列
        if norm_decision == "blocked":
            burst_key = (clean_ip, clean_path, clean_code, int(status))
            prev_b = _last_blocked_burst.get(burst_key)
            if (
                prev_b is not None
                and (now_ts - float(prev_b.get("ts") or 0.0)) < _BLOCKED_BURST_SECONDS
            ):
                prev_b["ts"] = now_ts
                prev_b["time"] = now_str
                prev_b["repeat_count"] = int(prev_b.get("repeat_count") or 1) + 1
                return dict(prev_b)

        record: dict[str, Any] = {
            "id": f"aud_{secrets.token_hex(6)}",
            "ts": now_ts,
            "time": now_str,
            "decision": norm_decision,
            "scope": clean_scope,
            "client_ip": clean_ip,
            "ip_source": classify_ip_source(clean_ip),
            "method": clean_method,
            "path": clean_path,
            "status": int(status),
            "code": clean_code,
            "reason": clean_reason,
            "identity": clean_identity or None,
            "user_agent": clean_ua or None,
            "repeat_count": 1,
        }
        _buffer.append(record)
        _totals[norm_decision] = _totals.get(norm_decision, 0) + 1

        if norm_decision == "allowed" and _is_quiet_admin_poll(
            clean_scope, clean_method, clean_path
        ):
            if len(_last_poll_entry) > 500:
                _last_poll_entry.clear()
            _last_poll_entry[(clean_ip, clean_identity, clean_scope)] = record
        elif norm_decision == "blocked":
            if len(_last_blocked_burst) > 500:
                _last_blocked_burst.clear()
            _last_blocked_burst[(clean_ip, clean_path, clean_code, int(status))] = (
                record
            )

        _append_persisted_locked(record)
    return dict(record)


def list_access_events(
    limit: int = 150,
    *,
    decision: str | None = None,
    scope: str | None = None,
    query: str | None = None,
) -> list[dict[str, Any]]:
    """按时间倒序返回最近访问拦截/通过记录。"""
    with _lock:
        _ensure_loaded_locked()
        items = [dict(it) for it in _buffer]

    dec_filter = (decision or "").strip().lower()
    if dec_filter in ("blocked", "allowed"):
        items = [it for it in items if it.get("decision") == dec_filter]

    scope_filter = (scope or "").strip().lower()
    if scope_filter and scope_filter != "all":
        items = [
            it for it in items if str(it.get("scope") or "").lower() == scope_filter
        ]

    kw = (query or "").strip().lower()
    if kw:
        items = [
            it
            for it in items
            if kw
            in " ".join(
                str(it.get(k) or "")
                for k in (
                    "client_ip",
                    "ip_source",
                    "path",
                    "method",
                    "code",
                    "reason",
                    "identity",
                    "time",
                    "status",
                )
            ).lower()
        ]

    items.sort(key=lambda x: float(x.get("ts") or 0.0), reverse=True)
    return items[: max(1, min(1000, int(limit or 150)))]


def summary() -> dict[str, Any]:
    with _lock:
        _ensure_loaded_locked()
        blocked_in_buf = sum(1 for it in _buffer if it.get("decision") == "blocked")
        allowed_in_buf = sum(1 for it in _buffer if it.get("decision") == "allowed")
        return {
            "count": len(_buffer),
            "capacity": _CAPACITY,
            "totals": {
                "blocked": _totals.get("blocked", 0),
                "allowed": _totals.get("allowed", 0),
                "total": _totals.get("blocked", 0) + _totals.get("allowed", 0),
                "buffer_blocked": blocked_in_buf,
                "buffer_allowed": allowed_in_buf,
            },
        }


def clear_access_events() -> int:
    with _lock:
        _ensure_loaded_locked()
        count = len(_buffer)
        _buffer.clear()
        _totals["blocked"] = 0
        _totals["allowed"] = 0
        _last_poll_entry.clear()
        _last_blocked_burst.clear()
        path = _resolve_persist_path()
        if path is not None and path.is_file():
            with suppress(OSError):
                atomic_write_text(path, "", mode=0o600)
    return count


__all__ = [
    "classify_ip_source",
    "clear_access_events",
    "list_access_events",
    "record_access_event",
    "summary",
]
