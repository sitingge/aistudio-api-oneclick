"""实时调用活动表：记录每笔请求的完整时间轴、首包/总耗时、路由模型、账号与 token 明细。

用途与控制台「实时调用记录」面板对应：

- ``set_request_context()`` 在 HTTP 入口登记收到请求时间、路径、客户端 IP、API Key 标签与原始模型名；
- ``begin()`` 在请求进入模型调用时登记一条「进行中」记录（前端可显示实时并发数与实时等待耗时）；
- ``mark_account()`` / ``mark_upstream_start()`` / ``mark_first_token()`` / ``add_event()`` 记录各阶段时间节点；
- ``finish()`` 在拿到响应/异常后补齐结果、结束原因、token、生成速度与完整耗时；
- ``snapshot()`` 返回当前进行中的数量 + 最近若干条历史（按时间倒序）。

记录只放内存（环形缓冲），重启即清空；历史 token 汇总仍由 rotator 负责。
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections import deque
from contextvars import ContextVar, Token
from typing import Any

_CAPACITY = max(20, min(2000, int(os.getenv("AISTUDIO_ACTIVITY_BUFFER", "200") or 200)))
_STALE_SECONDS = 600.0
_MAX_EVENTS_PER_ENTRY = 20

_entries: deque[dict[str, Any]] = deque(maxlen=_CAPACITY)
_by_id: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()
_active_count = 0
_protocol: ContextVar[str] = ContextVar("aistudio_protocol", default="gemini")
_current_entry_id: ContextVar[str | None] = ContextVar(
    "aistudio_activity_entry_id", default=None
)
_request_meta: ContextVar[dict[str, Any] | None] = ContextVar(
    "aistudio_activity_request_meta", default=None
)


def _fmt_hms(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts))


def _fmt_hms_ms(ts: float) -> str:
    ms = int(round((ts - int(ts)) * 1000))
    sec = int(ts)
    if ms >= 1000:
        sec += 1
        ms -= 1000
    return f"{time.strftime('%H:%M:%S', time.localtime(sec))}.{ms:03d}"


def _fmt_full_ms(ts: float) -> str:
    ms = int(round((ts - int(ts)) * 1000))
    sec = int(ts)
    if ms >= 1000:
        sec += 1
        ms -= 1000
    return f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(sec))}.{ms:03d}"


def mask_api_key(token: str | None, note: str | None = None) -> str | None:
    """将 API Key 转为安全的展示标签（优先备注名，否则仅保留前后脱敏片段）。"""
    clean_note = (note or "").strip()
    clean_tok = (token or "").strip()
    if clean_note:
        return clean_note[:40]
    if not clean_tok:
        return None
    if len(clean_tok) <= 10:
        return f"{clean_tok[:3]}***"
    return f"{clean_tok[:6]}...{clean_tok[-4:]}"


def set_protocol(protocol: str) -> None:
    """由路由层声明当前请求走的是哪套协议（gemini / openai）。"""
    _protocol.set(protocol or "gemini")


def current_protocol() -> str:
    return _protocol.get() or "gemini"


def current_entry_id() -> str | None:
    return _current_entry_id.get()


def current_request_context() -> dict[str, Any]:
    """返回当前请求上下文的浅拷贝，便于在 StreamingResponse 构造阶段同步捕获。"""
    return dict(_request_meta.get() or {})


def normalize_client_ip(raw: str | None) -> str | None:
    """规范化客户端 IP：剥离端口与 IPv6 映射前缀，本地回环统一归一化为 127.0.0.1。"""
    if not raw:
        return None
    text = str(raw).strip().strip('"').strip("'")
    if not text:
        return None
    # 处理 [IPv6]:port 或 [IPv6]
    if text.startswith("["):
        end = text.find("]")
        if end > 1:
            text = text[1:end].strip()
    elif text.count(":") == 1 and "." in text:
        # IPv4:port
        host_part, port_part = text.rsplit(":", 1)
        if port_part.isdigit():
            text = host_part.strip()
    if text.lower() == "localhost":
        return "127.0.0.1"
    # 剥离 IPv6 zone id（如 fe80::1%eth0）
    zone_stripped = text.split("%", 1)[0]
    try:
        import ipaddress

        ip_obj = ipaddress.ip_address(zone_stripped)
        if isinstance(ip_obj, ipaddress.IPv6Address):
            if ip_obj.ipv4_mapped is not None:
                ip_obj = ip_obj.ipv4_mapped
            elif ip_obj.is_loopback:
                return "127.0.0.1"
        if isinstance(ip_obj, ipaddress.IPv4Address) and str(ip_obj) == "127.0.0.1":
            return "127.0.0.1"
        return str(ip_obj)[:64]
    except ValueError:
        return text[:64]


def extract_client_ip(request: Any) -> str | None:
    """从 FastAPI/Starlette Request 中提取客户端真实 IP（优先隧道/反代头，本地统一为 127.0.0.1）。"""
    if request is None:
        return None
    headers = getattr(request, "headers", None)
    if headers is not None:
        for hdr in ("cf-connecting-ip", "true-client-ip"):
            val = (headers.get(hdr) or "").strip()
            if val:
                norm = normalize_client_ip(val)
                if norm:
                    return norm
        xff = (headers.get("x-forwarded-for") or "").strip()
        if xff:
            for part in xff.split(","):
                norm = normalize_client_ip(part)
                if norm and norm.lower() != "unknown":
                    return norm
        xri = (headers.get("x-real-ip") or "").strip()
        if xri:
            norm = normalize_client_ip(xri)
            if norm:
                return norm
        fwd = (headers.get("forwarded") or "").strip()
        if fwd:
            for item in fwd.split(","):
                for kv in item.split(";"):
                    k, sep, v = kv.strip().partition("=")
                    if sep and k.strip().lower() == "for":
                        norm = normalize_client_ip(v)
                        if norm and norm.lower() != "unknown":
                            return norm
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) if client is not None else None
    return normalize_client_ip(str(host)) if host else None


def set_request_context(
    *,
    received_at: float | None = None,
    path: str | None = None,
    method: str | None = None,
    client_ip: str | None = None,
    api_key_label: str | None = None,
    requested_model: str | None = None,
    protocol: str | None = None,
    reset: bool = False,
) -> Token[dict[str, Any] | None]:
    """登记/合并当前 HTTP 请求上下文，供后续 ``begin()`` 继承精确的收包时间与来源信息。"""
    base = {} if reset else dict(_request_meta.get() or {})
    if received_at is not None:
        base["received_at"] = float(received_at)
    if path is not None:
        base["path"] = str(path)
    if method is not None:
        base["method"] = str(method)
    if client_ip is not None:
        base["client_ip"] = str(client_ip)
    if api_key_label is not None:
        base["api_key_label"] = str(api_key_label)
    if requested_model is not None:
        base["requested_model"] = str(requested_model)
    if protocol is not None:
        base["protocol"] = str(protocol)
        _protocol.set(str(protocol) or "gemini")
    return _request_meta.set(base)


def reset_request_context(token: Token[dict[str, Any] | None]) -> None:
    """恢复上一层请求上下文（用于 HTTP 中间件 finally）。"""
    try:
        _request_meta.reset(token)
    except Exception:
        _request_meta.set(None)


def _append_event_locked(
    entry: dict[str, Any],
    *,
    stage: str,
    detail: str = "",
    ts: float | None = None,
) -> None:
    events: list[dict[str, Any]] = entry.setdefault("events", [])
    if len(events) >= _MAX_EVENTS_PER_ENTRY:
        return
    event_ts = float(ts if ts is not None else time.time())
    base_ts = float(entry.get("received_at") or entry.get("ts") or event_ts)
    offset_ms = round(max(0.0, (event_ts - base_ts) * 1000.0), 1)
    events.append(
        {
            "ts": event_ts,
            "time": _fmt_hms_ms(event_ts),
            "offset_ms": offset_ms,
            "stage": stage,
            "detail": (detail or "")[:240],
        }
    )


def begin(
    *,
    model: str | None,
    mode: str | None = None,
    stream: bool = False,
    protocol: str | None = None,
    thinking: str | None = None,
    account_id: str | None = None,
    account_email: str | None = None,
    auth_user: str | None = None,
    requested_model: str | None = None,
    message_count: int | None = None,
    path: str | None = None,
    client_ip: str | None = None,
    api_key_label: str | None = None,
    received_at: float | None = None,
) -> str:
    """登记一条进行中的调用，返回记录 id。"""
    global _active_count
    entry_id = f"req_{secrets.token_hex(6)}"
    now = time.time()
    req_meta = _request_meta.get() or {}

    eff_received = float(
        received_at
        if received_at is not None
        else (req_meta.get("received_at") or now)
    )
    if eff_received > now:
        eff_received = now
    eff_protocol = protocol or req_meta.get("protocol") or current_protocol() or "gemini"
    eff_path = path if path is not None else req_meta.get("path")
    eff_method = req_meta.get("method")
    eff_ip = client_ip if client_ip is not None else req_meta.get("client_ip")
    eff_key = api_key_label if api_key_label is not None else req_meta.get("api_key_label")
    eff_req_model = requested_model or req_meta.get("requested_model") or model
    eff_mode = mode or ("stream" if stream else "sync")

    entry: dict[str, Any] = {
        "id": entry_id,
        "ts": eff_received,
        "received_at": eff_received,
        "time": _fmt_hms(eff_received),
        "received_time": _fmt_hms_ms(eff_received),
        "received_full_time": _fmt_full_ms(eff_received),
        "protocol": eff_protocol,
        "method": eff_method,
        "path": eff_path,
        "client_ip": eff_ip,
        "api_key_label": eff_key,
        "requested_model": eff_req_model,
        "model": model,
        "mode": eff_mode,
        "thinking": thinking,
        "stream": bool(stream),
        "message_count": int(message_count) if message_count is not None else None,
        "attempts": 1,
        "account_id": account_id,
        "account_email": account_email,
        "auth_user": auth_user,
        "status": "active",
        "http_status": None,
        "finish_reason": None,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "reasoning_tokens": 0,
        "cached_tokens": 0,
        "cache_hit_percent": 0.0,
        "cache_replay_hit": False,
        "total_tokens": 0,
        "upstream_started_at": None,
        "upstream_started_time": None,
        "first_token_at": None,
        "first_token_time": None,
        "finished_at": None,
        "finished_time": None,
        "finished_full_time": None,
        "prepare_ms": None,
        "sign_ms": None,
        "pre_sign_ms": None,
        "sign_pool_state": None,
        "upstream_wait_ms": None,
        "ttft_ms": None,
        "generation_ms": None,
        "duration_ms": None,
        "elapsed_ms": 0.0,
        "tokens_per_sec": None,
        "error": None,
        "events": [],
    }

    init_detail_parts: list[str] = []
    if eff_path:
        init_detail_parts.append(str(eff_path))
    if message_count is not None:
        init_detail_parts.append(f"{int(message_count)} 条消息")
    if eff_req_model and model and eff_req_model != model:
        init_detail_parts.append(f"请求 {eff_req_model}")
    _append_event_locked(
        entry,
        stage="收到请求",
        detail=" · ".join(init_detail_parts) or f"{eff_protocol} · {eff_mode}",
        ts=eff_received,
    )

    with _lock:
        _entries.append(entry)
        _by_id[entry_id] = entry
        _active_count += 1
        while len(_by_id) > _CAPACITY * 2:
            oldest = next(iter(_by_id))
            _by_id.pop(oldest, None)
    _current_entry_id.set(entry_id)
    return entry_id


def set_thinking(entry_id: str | None, thinking: str | None) -> None:
    """更新指定调用记录的思考强度。"""
    if not entry_id or not thinking:
        return
    with _lock:
        entry = _by_id.get(entry_id)
        if entry is not None:
            prev = entry.get("thinking")
            entry["thinking"] = thinking
            if prev and prev != thinking:
                _append_event_locked(
                    entry,
                    stage="思考档位调整",
                    detail=f"{prev} -> {thinking}",
                )


def update_current_thinking(thinking: str | None) -> None:
    """更新当前请求上下文关联调用记录的思考强度（例如降级或归一化之后）。"""
    set_thinking(_current_entry_id.get(), thinking)


def mark_account(
    entry_id: str | None = None,
    *,
    account_id: str | None = None,
    account_email: str | None = None,
    auth_user: str | None = None,
    attempt: int | None = None,
    note: str | None = None,
) -> None:
    """登记或更新本次请求实际命中的账号与尝试次数。"""
    eid = entry_id or _current_entry_id.get()
    if not eid:
        return
    with _lock:
        entry = _by_id.get(eid)
        if entry is None:
            return
        prev_acc = entry.get("account_email") or entry.get("account_id")
        if account_id:
            entry["account_id"] = account_id
        if account_email:
            entry["account_email"] = account_email
        if auth_user is not None:
            entry["auth_user"] = auth_user
        if attempt is not None and attempt > 0:
            entry["attempts"] = max(int(entry.get("attempts") or 1), int(attempt))
        curr_acc = entry.get("account_email") or entry.get("account_id")
        if curr_acc and (curr_acc != prev_acc or (attempt and attempt > 1)):
            stage = "切换账号重试" if (attempt and attempt > 1) else "分配账号"
            detail = curr_acc
            if auth_user is not None:
                detail = f"{detail} (u/{auth_user})"
            if attempt and attempt > 1:
                detail = f"第 {attempt} 次尝试 · {detail}"
            if note:
                detail = f"{detail} · {note}"
            _append_event_locked(entry, stage=stage, detail=detail)


def mark_upstream_start(
    entry_id: str | None = None,
    *,
    model: str | None = None,
    attempt: int | None = None,
    note: str | None = None,
    sign_ms: float | None = None,
    sign_pool_state: str | None = None,
) -> None:
    """记录完成鉴权/WAA签名、开始向上游发送请求的时刻。"""
    eid = entry_id or _current_entry_id.get()
    if not eid:
        return
    now = time.time()
    with _lock:
        entry = _by_id.get(eid)
        if entry is None:
            return
        if model:
            entry["model"] = model
        if attempt is not None and attempt > 0:
            entry["attempts"] = max(int(entry.get("attempts") or 1), int(attempt))
        if entry.get("upstream_started_at") is None:
            entry["upstream_started_at"] = now
            entry["upstream_started_time"] = _fmt_hms_ms(now)
            base_ts = float(entry.get("received_at") or entry.get("ts") or now)
            prep_ms = round(max(0.0, (now - base_ts) * 1000.0), 1)
            entry["prepare_ms"] = prep_ms
            if sign_ms is not None:
                clean_sign = round(max(0.0, min(prep_ms, float(sign_ms))), 1)
                entry["sign_ms"] = clean_sign
                entry["pre_sign_ms"] = round(max(0.0, prep_ms - clean_sign), 1)
            if sign_pool_state:
                entry["sign_pool_state"] = str(sign_pool_state)
            stage = "发送上游请求"
        else:
            stage = f"重试上游请求 (#{entry['attempts']})"
        detail_parts: list[str] = []
        if model:
            detail_parts.append(str(model).removeprefix("models/"))
        if entry.get("prepare_ms") is not None and stage == "发送上游请求":
            prep_txt = f"准备/签名 {entry['prepare_ms']:.0f} ms"
            if entry.get("sign_ms") is not None:
                pool_map = {"hot": "热签", "cold": "冷启动", "cached": "缓存签名"}
                pool_label = pool_map.get(str(entry.get("sign_pool_state") or ""), "签名")
                pre_ms = float(entry.get("pre_sign_ms") or 0.0)
                if pre_ms >= 50.0:
                    prep_txt += f"（前序准备 {pre_ms:.0f} ms + {pool_label} {entry['sign_ms']:.0f} ms）"
                else:
                    prep_txt += f"（{pool_label} {entry['sign_ms']:.0f} ms）"
            detail_parts.append(prep_txt)
        if note:
            detail_parts.append(note)
        _append_event_locked(
            entry,
            stage=stage,
            detail=" · ".join(detail_parts),
            ts=now,
        )


def mark_first_token(
    entry_id: str | None = None,
    *,
    detail: str | None = None,
) -> None:
    """记录首次收到上游响应（流式首包或非流式返回）的时刻（幂等，只记首次）。"""
    eid = entry_id or _current_entry_id.get()
    if not eid:
        return
    now = time.time()
    with _lock:
        entry = _by_id.get(eid)
        if entry is None or entry.get("first_token_at") is not None:
            return
        entry["first_token_at"] = now
        entry["first_token_time"] = _fmt_hms_ms(now)
        base_ts = float(entry.get("received_at") or entry.get("ts") or now)
        ttft_ms = round(max(0.0, (now - base_ts) * 1000.0), 1)
        entry["ttft_ms"] = ttft_ms
        if entry.get("prepare_ms") is not None:
            entry["upstream_wait_ms"] = round(
                max(0.0, ttft_ms - float(entry["prepare_ms"])), 1
            )
        label = detail or ("首包到达" if entry.get("stream") else "上游响应返回")
        _append_event_locked(
            entry,
            stage="首次响应",
            detail=f"{label}（距收包 {ttft_ms:.0f} ms）",
            ts=now,
        )


def add_event(
    stage: str,
    detail: str = "",
    *,
    entry_id: str | None = None,
) -> None:
    """向当前（或指定）请求的时间轴追加一个可读里程碑。"""
    eid = entry_id or _current_entry_id.get()
    if not eid:
        return
    with _lock:
        entry = _by_id.get(eid)
        if entry is None:
            return
        _append_event_locked(entry, stage=stage, detail=detail)


def finish(
    entry_id: str | None,
    *,
    status: str = "ok",
    http_status: int | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    reasoning_tokens: int | None = None,
    cached_tokens: int | None = None,
    cache_replay_hit: bool | None = None,
    total_tokens: int | None = None,
    error: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
    finish_reason: str | None = None,
    account_id: str | None = None,
    account_email: str | None = None,
    auth_user: str | None = None,
) -> None:
    """补齐调用结果、token、生成速度与完整耗时。"""
    global _active_count
    if not entry_id:
        return
    if _current_entry_id.get() == entry_id:
        _current_entry_id.set(None)
    with _lock:
        entry = _by_id.get(entry_id)
        if entry is None:
            return
        was_stale_aborted = bool(entry.get("_stale_aborted"))
        if entry["status"] != "active" and not was_stale_aborted:
            return
        now = time.time()
        base_ts = float(entry.get("received_at") or entry.get("ts") or now)
        duration_ms = round(max(0.0, (now - base_ts) * 1000.0), 1)

        entry["status"] = status
        if was_stale_aborted:
            entry.pop("_stale_aborted", None)
            if status == "ok" and not error:
                entry["error"] = None
        entry["finished_at"] = now
        entry["finished_time"] = _fmt_hms_ms(now)
        entry["finished_full_time"] = _fmt_full_ms(now)
        entry["duration_ms"] = duration_ms
        entry["elapsed_ms"] = duration_ms

        first_ts = entry.get("first_token_at")
        if first_ts is not None:
            entry["generation_ms"] = round(max(0.0, (now - float(first_ts)) * 1000.0), 1)
        elif status == "ok":
            # 若上游成功但未显式打首包（如极短同步调用），默认把首包时间视同完成时间
            entry["first_token_at"] = now
            entry["first_token_time"] = _fmt_hms_ms(now)
            entry["ttft_ms"] = duration_ms
            entry["generation_ms"] = 0.0

        if http_status is not None:
            entry["http_status"] = int(http_status)
        if finish_reason:
            entry["finish_reason"] = str(finish_reason)
        if prompt_tokens:
            entry["prompt_tokens"] = int(prompt_tokens)
        if completion_tokens:
            entry["completion_tokens"] = int(completion_tokens)
        if reasoning_tokens:
            entry["reasoning_tokens"] = int(reasoning_tokens)
        if cached_tokens:
            entry["cached_tokens"] = int(cached_tokens)
        if cache_replay_hit is not None:
            entry["cache_replay_hit"] = bool(cache_replay_hit)
        p_tok = int(entry.get("prompt_tokens") or 0)
        c_tok = int(entry.get("cached_tokens") or 0)
        if p_tok > 0 and c_tok > 0:
            entry["cache_hit_percent"] = round(min(100.0, (c_tok / p_tok) * 100.0), 1)
        entry["total_tokens"] = int(
            total_tokens
            or (entry["prompt_tokens"] or 0) + (entry["completion_tokens"] or 0)
        )

        # 生成速度：优先按「首包到结束」计算流式出字速率，否则按总耗时估算
        out_tokens = int(entry["completion_tokens"] or 0)
        if out_tokens > 0:
            gen_ms = entry.get("generation_ms")
            denom_ms = (
                float(gen_ms)
                if (gen_ms is not None and float(gen_ms) >= 50.0)
                else duration_ms
            )
            if denom_ms >= 50.0:
                entry["tokens_per_sec"] = round(out_tokens / (denom_ms / 1000.0), 1)

        if error:
            entry["error"] = str(error)[:500]
        if model:
            entry["model"] = model
        if thinking is not None:
            entry["thinking"] = thinking
        if account_id:
            entry["account_id"] = account_id
        if account_email:
            entry["account_email"] = account_email
        if auth_user is not None:
            entry["auth_user"] = auth_user

        if status == "ok":
            fin_parts = [f"HTTP {entry['http_status'] or 200}"]
            if entry.get("finish_reason"):
                fin_parts.append(str(entry["finish_reason"]))
            if entry["total_tokens"]:
                fin_parts.append(f"共 {entry['total_tokens']:,} tok")
            if entry.get("cached_tokens"):
                pct = entry.get("cache_hit_percent")
                pct_txt = f" ({pct}%)" if pct else ""
                fin_parts.append(f"缓存命中 {int(entry['cached_tokens']):,} tok{pct_txt}")
            _append_event_locked(
                entry,
                stage="请求完成",
                detail=" · ".join(fin_parts),
                ts=now,
            )
        elif status == "aborted":
            _append_event_locked(
                entry,
                stage="请求中断",
                detail=str(error or "客户端断开或取消"),
                ts=now,
            )
        else:
            err_prefix = f"HTTP {entry['http_status']} · " if entry.get("http_status") else ""
            _append_event_locked(
                entry,
                stage="请求失败",
                detail=f"{err_prefix}{error or '未知错误'}",
                ts=now,
            )

        if not was_stale_aborted:
            _active_count = max(0, _active_count - 1)


def _sweep_stale() -> None:
    """客户端断开等情况下没走 finish 的记录，超时后标成中断，避免并发数一直挂着。"""
    global _active_count
    now = time.time()
    with _lock:
        for entry in _entries:
            if entry["status"] != "active":
                continue
            base_ts = float(entry.get("received_at") or entry["ts"])
            if now - base_ts < _STALE_SECONDS:
                continue
            entry["status"] = "aborted"
            entry["_stale_aborted"] = True
            entry["error"] = "客户端断开或超时未完成"
            entry["finished_at"] = now
            entry["finished_time"] = _fmt_hms_ms(now)
            entry["finished_full_time"] = _fmt_full_ms(now)
            dur = round(max(0.0, (now - base_ts) * 1000.0), 1)
            entry["duration_ms"] = dur
            entry["elapsed_ms"] = dur
            _append_event_locked(
                entry,
                stage="超时中断",
                detail="客户端断开或超时未完成",
                ts=now,
            )
            _active_count = max(0, _active_count - 1)


def snapshot(limit: int = 100) -> dict[str, Any]:
    """当前进行中数量 + 最近调用记录（倒序），进行中条目附带实时 elapsed_ms。"""
    _sweep_stale()
    now = time.time()
    with _lock:
        raw_items = list(_entries)[::-1][: max(1, min(500, limit))]
        items: list[dict[str, Any]] = []
        for e in raw_items:
            copied = dict(e)
            copied["events"] = [dict(ev) for ev in (e.get("events") or ())]
            if copied.get("status") == "active":
                base_ts = float(copied.get("received_at") or copied.get("ts") or now)
                copied["elapsed_ms"] = round(max(0.0, (now - base_ts) * 1000.0), 1)
            items.append(copied)

        active = sum(1 for e in _entries if e["status"] == "active")
        ok = sum(1 for e in _entries if e["status"] == "ok")
        failed = sum(1 for e in _entries if e["status"] == "error")
        aborted = sum(1 for e in _entries if e["status"] == "aborted")
        durations = [
            float(e["duration_ms"]) for e in _entries if e["duration_ms"] is not None
        ]
        ttfts = [
            float(e["ttft_ms"]) for e in _entries if e.get("ttft_ms") is not None
        ]
        cached_requests = sum(1 for e in _entries if int(e.get("cached_tokens") or 0) > 0)
        total_cached_tokens = sum(int(e.get("cached_tokens") or 0) for e in _entries)
        return {
            "active": active,
            "capacity": _CAPACITY,
            "items": items,
            "totals": {
                "ok": ok,
                "error": failed,
                "aborted": aborted,
                "avg_ms": round(sum(durations) / len(durations), 1) if durations else 0,
                "avg_ttft_ms": round(sum(ttfts) / len(ttfts), 1) if ttfts else 0,
                "cached_requests": cached_requests,
                "total_cached_tokens": total_cached_tokens,
            },
        }


def active_count() -> int:
    _sweep_stale()
    with _lock:
        return sum(1 for e in _entries if e["status"] == "active")


def clear() -> int:
    global _active_count
    with _lock:
        count = len(_entries)
        _entries.clear()
        _by_id.clear()
        _active_count = 0
    return count


__all__ = [
    "active_count",
    "add_event",
    "begin",
    "clear",
    "current_entry_id",
    "current_protocol",
    "current_request_context",
    "extract_client_ip",
    "finish",
    "mark_account",
    "mark_first_token",
    "mark_upstream_start",
    "mask_api_key",
    "reset_request_context",
    "set_protocol",
    "set_request_context",
    "set_thinking",
    "snapshot",
    "update_current_thinking",
]
