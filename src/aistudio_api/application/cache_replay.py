"""断连后台续收与一次性缓存回放（Cache Replay）。

核心目标：
1. 将「客户端 ↔ 反代」连接与「反代 ↔ Google 上游」生成任务解耦。
2. 客户端因切后台、锁屏或网络抖动断开时，后台任务继续把上游回复完整收完并缓存在内存中。
3. 客户端重连后再次发起相同请求（同一通道 + API Key 域 + 基础模型 + 对话内容 + 思考/搜索/画幅等核心参数指纹）：
   - 后台已生成完 → 直接从缓存秒回放，0 次额外上游请求、不重复扣号池与 API Key 额度；
   - 后台仍在生成中 → 先补推已缓存的前半段，再无缝衔接实时流。
4. 防重 Roll（Swipe）污染：采用「一次性消费」策略，一旦某条回复被完整交付给客户端，
   立即移出缓存；用户之后再主动点重新生成，就会正常请求上游生成新回复。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from anyio import CancelScope
from fastapi import Request
from fastapi.responses import StreamingResponse

from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("cache_replay")

T = TypeVar("T")

# 单条缓存最大内存保护（16 MiB）与全局总缓冲上限（64 MiB），避免超大媒体/短连风暴撑爆内存
_MAX_ENTRY_BYTES = 16 * 1024 * 1024
_MAX_TOTAL_BYTES = 64 * 1024 * 1024
_DEFAULT_MAX_ACTIVE_ENTRIES = 16


def is_cache_replay_enabled() -> bool:
    """动态读取当前配置中的缓存回放开关状态（用于在途任务收尾时决定是否留存缓存）。"""
    try:
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_cache_replay_settings,
        )

        return bool(get_configured_cache_replay_settings().get("enabled", False))
    except Exception:
        return False


async def is_client_disconnected(request: Request | None) -> bool:
    """可靠检测客户端是否已断开连接（绕开 Starlette BaseHTTPMiddleware 导致 request.is_disconnected() 恒为 False 的已知缺陷）。"""
    if request is None:
        return False
    try:
        if await request.is_disconnected():
            return True
    except Exception:
        pass
    scope = getattr(request, "scope", None)
    if not isinstance(scope, dict):
        return False
    raw_receive = scope.get("_aistudio_raw_receive")
    if raw_receive is None:
        return False
    # 1. Uvicorn h11 / httptools：直接读取 RequestResponseCycle.disconnected / transport.is_closing()（零副作用）
    cycle = getattr(raw_receive, "__self__", None)
    if cycle is not None:
        if getattr(cycle, "disconnected", False):
            return True
        transport = getattr(cycle, "transport", None)
        is_closing = getattr(transport, "is_closing", None)
        if callable(is_closing):
            try:
                if is_closing():
                    return True
            except Exception:
                pass
    # 2. 其他 ASGI 服务器兜底：仅在请求体已读完后，用预取消作用域直接探测原始 receive
    if getattr(request, "_stream_consumed", False) and callable(raw_receive):
        try:
            import anyio

            msg: dict[str, Any] = {}
            with anyio.CancelScope() as cs:
                cs.cancel()
                got = await raw_receive()
                if isinstance(got, dict):
                    msg = got
            if msg.get("type") == "http.disconnect":
                return True
        except Exception:
            pass
    return False


def replay_scope_from_request(request: Request | None) -> str:
    """提取调用方隔离域：API Key 使用完整 SHA-256；无 Token（如局域网免密）纳入 client_ip 防跨终端串读。"""
    if request is None:
        return "anonymous"
    req_state = getattr(request, "state", None)
    token = getattr(req_state, "api_key_token", None) if req_state is not None else None
    if token:
        return "key:" + hashlib.sha256(str(token).encode("utf-8")).hexdigest()
    client_ip = ""
    try:
        from aistudio_api.infrastructure.utils.activity_log import extract_client_ip

        client_ip = (extract_client_ip(request) or "").strip()
    except Exception:
        client_obj = getattr(request, "client", None)
        client_ip = str(getattr(client_obj, "host", "") or "").strip()
    label = getattr(req_state, "api_key_label", None) if req_state is not None else None
    if label:
        return f"label:{label}|ip:{client_ip or 'unknown'}"
    if client_ip:
        return f"anonymous|ip:{client_ip}"
    return "anonymous"


def flags_replay_extra(flags: Any) -> dict[str, Any]:
    """提取所有会影响生成结果的增强后缀开关，防止不同思考档位/画幅/抗截断撞成同一缓存键。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_hide_native_thinking,
    )

    extra: dict[str, Any] = {}
    if flags is not None:
        extra = {
            "anti_truncation": bool(
                getattr(flags, "anti_truncation", False)
                and getattr(flags, "explicit_anti_truncation", False)
            ),
            "forced_thinking_level": getattr(flags, "forced_thinking_level", None),
            "image_aspect_ratio": getattr(flags, "image_aspect_ratio", None),
            "image_size": getattr(flags, "image_size", None),
        }
    if get_configured_hide_native_thinking():
        extra["hide_native_thinking"] = True
    return extra


def build_replay_key(
    *,
    channel: str,
    model_id: str,
    gemini_req: Any,
    extra: dict[str, Any] | None = None,
    request: Request | None = None,
    api_key_scope: str | None = None,
) -> str:
    """根据通道类型、API Key 隔离域、基础模型与规范化请求体生成稳定指纹。"""
    if hasattr(gemini_req, "model_dump"):
        req_payload = gemini_req.model_dump(mode="json", exclude_none=True)
    else:
        req_payload = gemini_req
    scope = (
        api_key_scope
        if api_key_scope is not None
        else replay_scope_from_request(request)
    )
    envelope: dict[str, Any] = {
        "channel": channel,
        "scope": scope,
        "model": str(model_id or "").strip().removeprefix("models/"),
        "request": req_payload,
    }
    if extra:
        envelope["extra"] = extra
    raw = json.dumps(
        envelope,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8", errors="surrogatepass")).hexdigest()


def _parse_sse_json_objects(chunk: bytes) -> list[dict[str, Any]]:
    """提取 SSE 字节块中的所有合法 JSON 对象，供错误检测、空包过滤与用量抓取共用。"""
    text = chunk.decode("utf-8", errors="ignore").strip()
    if not text:
        return []
    objs: list[dict[str, Any]] = []
    for line in text.split("\n"):
        line = line.rstrip("\r").strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        if isinstance(obj, dict):
            objs.append(obj)
    return objs


def _chunk_looks_like_sse_error(chunk: bytes) -> bool:
    """判断上游 SSE 块是否携带错误帧，避免把失败结果留作后续回放。"""
    return any("error" in obj for obj in _parse_sse_json_objects(chunk))


def _part_has_meaningful_content(part: Any) -> bool:
    """判断单个 Gemini part 是否携带实质内容（排除空心跳包 {"text": ""}）。"""
    if isinstance(part, dict):
        text = part.get("text")
        if isinstance(text, str) and text:
            return True
        return bool(
            part.get("inlineData") is not None
            or part.get("fileData") is not None
            or part.get("functionCall") is not None
            or part.get("executableCode") is not None
        )
    text_attr = getattr(part, "text", None)
    if isinstance(text_attr, str) and text_attr:
        return True
    return any(
        getattr(part, attr, None) is not None
        for attr in ("inlineData", "fileData", "functionCall", "executableCode")
    )


def _chunk_has_meaningful_content(chunk: bytes) -> bool:
    """判断 SSE 块是否包含实际正文、思考、图片或工具调用，过滤纯心跳与安全空候选。"""
    for obj in _parse_sse_json_objects(chunk):
        candidates = obj.get("candidates")
        if isinstance(candidates, list):
            for cand in candidates:
                if not isinstance(cand, dict):
                    continue
                content = cand.get("content")
                parts = content.get("parts") if isinstance(content, dict) else None
                if isinstance(parts, list) and any(
                    _part_has_meaningful_content(p) for p in parts
                ):
                    return True
        # 兼容 OpenAI 风格分片（如有）
        choices = obj.get("choices")
        if isinstance(choices, list):
            for ch in choices:
                if not isinstance(ch, dict):
                    continue
                delta = ch.get("delta") or ch.get("message") or {}
                if isinstance(delta, dict) and (
                    delta.get("content")
                    or delta.get("reasoning_content")
                    or delta.get("tool_calls")
                ):
                    return True
    return False


def _response_has_meaningful_content(resp: Any) -> bool:
    """判断非流式 GeminiGenerateContentResponse 是否包含实质内容。"""
    if resp is None:
        return False
    candidates = getattr(resp, "candidates", None)
    if isinstance(candidates, list):
        for cand in candidates:
            content = getattr(cand, "content", None)
            parts = getattr(content, "parts", None) if content is not None else None
            if isinstance(parts, list) and any(
                _part_has_meaningful_content(p) for p in parts
            ):
                return True
        return False
    if isinstance(resp, dict):
        cands = resp.get("candidates")
        if isinstance(cands, list):
            for cand in cands:
                if not isinstance(cand, dict):
                    continue
                content = cand.get("content")
                parts = content.get("parts") if isinstance(content, dict) else None
                if isinstance(parts, list) and any(
                    _part_has_meaningful_content(p) for p in parts
                ):
                    return True
            return False
    return True


def _estimate_complete_bytes(resp: Any) -> int:
    """估算非流式响应序列化后的内存占用，防止超大生图/媒体结果长期滞留内存。"""
    try:
        if hasattr(resp, "model_dump_json"):
            return len(
                resp.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8")
            )
        if isinstance(resp, (bytes, bytearray)):
            return len(resp)
        if isinstance(resp, str):
            return len(resp.encode("utf-8", errors="ignore"))
        return len(json.dumps(resp, ensure_ascii=False, default=str).encode("utf-8"))
    except Exception:
        return 0


def _extract_usage_from_response(resp: Any) -> dict[str, Any]:
    """从 GeminiGenerateContentResponse 提取活动日志所需的 token 与结束原因。"""
    meta: dict[str, Any] = {}
    if resp is None:
        return meta
    usage = getattr(resp, "usageMetadata", None)
    if usage is not None:
        meta["prompt_tokens"] = int(getattr(usage, "promptTokenCount", 0) or 0)
        meta["completion_tokens"] = int(getattr(usage, "candidatesTokenCount", 0) or 0)
        meta["reasoning_tokens"] = int(getattr(usage, "thoughtsTokenCount", 0) or 0)
        meta["cached_tokens"] = int(getattr(usage, "cachedContentTokenCount", 0) or 0)
        meta["total_tokens"] = int(getattr(usage, "totalTokenCount", 0) or 0)
    model_ver = getattr(resp, "modelVersion", None)
    if model_ver:
        meta["model"] = str(model_ver)
    cands = getattr(resp, "candidates", None)
    if isinstance(cands, list) and cands:
        fr = getattr(cands[0], "finishReason", None)
        if fr:
            meta["finish_reason"] = str(fr)
    return meta


def record_replay_hit_activity(
    *,
    model: str,
    mode: str,
    stream: bool,
    protocol: str | None = None,
    message_count: int | None = None,
    usage_meta: dict[str, Any] | None = None,
    detail: str = "命中断连缓存回放（0 次上游请求）",
    status: str = "ok",
    http_status: int = 200,
    error: str | None = None,
) -> str:
    """在实时调用记录中落盘一条「缓存回放命中」记录，避免命中回放的请求在监控里隐身。"""
    from aistudio_api.infrastructure.utils import activity_log

    meta = usage_meta or {}
    eff_model = str(meta.get("model") or model or "")
    entry_id = activity_log.begin(
        model=eff_model,
        mode=mode,
        protocol=protocol,
        stream=stream,
        message_count=message_count,
        account_id=meta.get("account_id"),
        account_email=meta.get("account_email"),
        auth_user=meta.get("auth_user"),
    )
    activity_log.add_event("缓存回放命中", detail, entry_id=entry_id)
    activity_log.finish(
        entry_id,
        status=status,
        http_status=http_status,
        prompt_tokens=meta.get("prompt_tokens"),
        completion_tokens=meta.get("completion_tokens"),
        reasoning_tokens=meta.get("reasoning_tokens"),
        cached_tokens=meta.get("cached_tokens"),
        total_tokens=meta.get("total_tokens"),
        finish_reason=meta.get("finish_reason"),
        cache_replay_hit=True,
        error=error,
        model=eff_model,
        account_id=meta.get("account_id"),
        account_email=meta.get("account_email"),
        auth_user=meta.get("auth_user"),
    )
    return entry_id


@dataclass
class ReplayStreamEntry:
    key: str
    model_id: str
    ttl_seconds: float
    created_at: float = field(default_factory=time.monotonic)
    completed_at: float | None = None
    chunks: list[bytes] = field(default_factory=list)
    base_idx: int = 0
    total_bytes: int = 0
    overflowed: bool = False
    has_content: bool = False
    done: bool = False
    failed: bool = False
    error: Exception | None = None
    init_error: BaseException | None = None
    delivered: bool = False
    subscribers: int = 0
    next_sub_id: int = 0
    sub_offsets: dict[int, int] = field(default_factory=dict)
    usage_meta: dict[str, Any] = field(default_factory=dict)
    ready_event: asyncio.Event = field(default_factory=asyncio.Event)
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    bg_task: asyncio.Task[None] | None = None

    def is_expired(self, now: float) -> bool:
        if (
            self.delivered
            or self.overflowed
            or self.failed
            or self.init_error is not None
        ):
            return True
        if not self.done:
            return False
        if not self.has_content or not self.chunks:
            return True
        done_ts = (
            self.completed_at if self.completed_at is not None else self.created_at
        )
        return (now - done_ts) > self.ttl_seconds

    def _trim_overflow_chunks(self) -> None:
        """溢出模式下仅保留最慢活跃订阅者尚未消费的分片，避免内存无限膨胀。"""
        if not self.overflowed or not self.chunks:
            return
        if not self.sub_offsets:
            self.base_idx += len(self.chunks)
            self.chunks.clear()
            return
        min_idx = min(self.sub_offsets.values())
        drop = min_idx - self.base_idx
        if drop > 0:
            if drop >= len(self.chunks):
                self.base_idx += len(self.chunks)
                self.chunks.clear()
            else:
                del self.chunks[:drop]
                self.base_idx += drop


class StreamReplayHub:
    """管理真流式（SSE）的后台续收与一次性缓存回放。"""

    def __init__(
        self,
        *,
        max_active_entries: int | None = None,
        max_total_bytes: int = _MAX_TOTAL_BYTES,
    ) -> None:
        self._entries: dict[str, ReplayStreamEntry] = {}
        self._max_active_entries = max_active_entries
        self._max_total_bytes = max(1, int(max_total_bytes))

    def _active_count(self) -> int:
        return sum(1 for v in self._entries.values() if not v.done)

    def _total_buffered_bytes(self) -> int:
        return sum(v.total_bytes for v in self._entries.values() if not v.overflowed)

    def _prune(self, *, max_entries: int) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._entries.items() if v.is_expired(now)]
        for k in expired:
            self._entries.pop(k, None)

        if max_entries > 0 and len(self._entries) > max_entries:
            # 优先淘汰已完成的最旧条目，避免误删仍在运行中的后台任务
            completed = sorted(
                (
                    (v.completed_at or v.created_at, k)
                    for k, v in self._entries.items()
                    if v.done
                ),
                key=lambda item: item[0],
            )
            while len(self._entries) > max_entries and completed:
                _, oldest_key = completed.pop(0)
                self._entries.pop(oldest_key, None)

    def has_valid_entry(self, key: str) -> bool:
        entry = self._entries.get(key)
        return entry is not None and not entry.is_expired(time.monotonic())

    def clear_completed(self) -> int:
        """清除所有已完成的可回放条目（关闭开关或测试隔离时调用）。"""
        to_remove = [k for k, v in self._entries.items() if v.done or v.delivered]
        for k in to_remove:
            self._entries.pop(k, None)
        return len(to_remove)

    def clear_all(self) -> None:
        """彻底清空并取消所有后台条目（仅用于关闭服务或单元测试清理）。"""
        for entry in list(self._entries.values()):
            if entry.bg_task is not None and not entry.bg_task.done():
                entry.bg_task.cancel()
        self._entries.clear()

    def stats(self) -> dict[str, int]:
        self._prune(max_entries=0)
        active = sum(1 for v in self._entries.values() if not v.done)
        ready = sum(
            1
            for v in self._entries.values()
            if v.done
            and not v.delivered
            and not v.failed
            and not v.overflowed
            and v.has_content
        )
        return {"active": active, "ready": ready}

    def mark_delivered(self, entry: ReplayStreamEntry) -> None:
        entry.delivered = True
        if self._entries.get(entry.key) is entry:
            self._entries.pop(entry.key, None)

    async def attach_or_start(
        self,
        *,
        key: str,
        model_id: str,
        upstream_factory: Callable[[], Awaitable[StreamingResponse]],
        ttl_seconds: int = 600,
        max_entries: int = 20,
        on_miss: Callable[[], None] | None = None,
        record_hit_activity: bool = False,
        activity_mode: str = "真流式",
        activity_protocol: str | None = None,
        message_count: int | None = None,
    ) -> tuple[StreamingResponse, bool]:
        """命中未交付缓存则挂载回放，否则先同步占位防并发双发，再启动独立后台续收任务。"""
        self._prune(max_entries=max_entries)
        entry = self._entries.get(key)
        now = time.monotonic()
        if entry is not None and not entry.is_expired(now):
            hit = True
            # 若首位请求仍在 await upstream_factory() 阶段，等待其就绪而不重复发上游
            if not entry.ready_event.is_set():
                await entry.ready_event.wait()
                if entry.init_error is not None:
                    raise entry.init_error
            state = "已完成" if entry.done else "后台续收中"
            logger.info(
                "命中流式缓存回放: key=%s, model=%s, state=%s, 已缓存分片=%d",
                key[:10],
                model_id,
                state,
                len(entry.chunks),
            )
        else:
            hit = False
            active_limit = (
                self._max_active_entries
                if self._max_active_entries is not None
                else max(1, min(max_entries, _DEFAULT_MAX_ACTIVE_ENTRIES))
            )
            if (
                self._active_count() >= active_limit
                or self._total_buffered_bytes() >= self._max_total_bytes
            ):
                logger.warning(
                    "流式缓存回放达到容量保护上限（active=%d/%d, bytes=%d/%d），本次退化为直连透传: model=%s",
                    self._active_count(),
                    active_limit,
                    self._total_buffered_bytes(),
                    self._max_total_bytes,
                    model_id,
                )
                if on_miss is not None:
                    on_miss()
                direct_response = await upstream_factory()
                direct_response.headers["X-Cache-Replay"] = "bypass"
                return direct_response, False
            if on_miss is not None:
                on_miss()
            # 先同步占位再 await upstream_factory()，彻底消除并发重发竞态空窗
            entry = ReplayStreamEntry(
                key=key,
                model_id=model_id,
                ttl_seconds=float(max(30, ttl_seconds)),
            )
            self._entries[key] = entry
            self._prune(max_entries=max_entries)
            try:
                upstream_response = await upstream_factory()
            except BaseException as exc:
                entry.init_error = exc
                entry.failed = True
                entry.done = True
                if self._entries.get(key) is entry:
                    self._entries.pop(key, None)
                entry.ready_event.set()
                raise
            entry.bg_task = asyncio.create_task(
                self._pump_upstream(entry, upstream_response)
            )

            def _ensure_notified_on_exit(
                _done_task: asyncio.Task[None], _entry: ReplayStreamEntry = entry
            ) -> None:
                if _entry.done:
                    return
                _entry.failed = True
                _entry.done = True
                _entry.completed_at = time.monotonic()
                if self._entries.get(_entry.key) is _entry:
                    self._entries.pop(_entry.key, None)

                async def _wake_waiters() -> None:
                    async with _entry.condition:
                        _entry.condition.notify_all()

                with contextlib.suppress(RuntimeError):
                    asyncio.get_running_loop().create_task(_wake_waiters())

            entry.bg_task.add_done_callback(_ensure_notified_on_exit)
            entry.ready_event.set()

        async def subscriber_stream() -> AsyncGenerator[bytes, None]:
            entry.next_sub_id += 1
            sub_id = entry.next_sub_id
            entry.subscribers += 1
            idx = entry.base_idx
            entry.sub_offsets[sub_id] = idx
            completed_cleanly = False
            replay_err: Exception | None = None
            try:
                while True:
                    async with entry.condition:
                        if idx < entry.base_idx:
                            idx = entry.base_idx
                        entry.sub_offsets[sub_id] = idx
                        while (
                            idx >= entry.base_idx + len(entry.chunks) and not entry.done
                        ):
                            await entry.condition.wait()
                        if idx < entry.base_idx:
                            idx = entry.base_idx
                        rel = idx - entry.base_idx
                        if rel < len(entry.chunks):
                            chunk = entry.chunks[rel]
                            idx += 1
                            entry.sub_offsets[sub_id] = idx
                            if entry.overflowed:
                                entry._trim_overflow_chunks()
                        else:
                            if entry.error is not None:
                                replay_err = entry.error
                                raise entry.error
                            completed_cleanly = not entry.failed
                            break
                    yield chunk
            finally:
                async with entry.condition:
                    entry.sub_offsets.pop(sub_id, None)
                    entry.subscribers = max(0, entry.subscribers - 1)
                    if entry.overflowed:
                        entry._trim_overflow_chunks()
                        if (
                            entry.subscribers == 0
                            and entry.bg_task is not None
                            and not entry.bg_task.done()
                        ):
                            entry.bg_task.cancel()
                if completed_cleanly:
                    self.mark_delivered(entry)
                if hit and record_hit_activity:
                    record_replay_hit_activity(
                        model=model_id,
                        mode=activity_mode,
                        stream=True,
                        protocol=activity_protocol,
                        message_count=message_count,
                        usage_meta=entry.usage_meta,
                        detail=(
                            "命中已完成的流式缓存（0 次上游请求）"
                            if completed_cleanly
                            else "流式缓存回放中断或异常"
                        ),
                        status=(
                            "ok"
                            if completed_cleanly
                            else ("error" if replay_err is not None else "aborted")
                        ),
                        http_status=200 if completed_cleanly else 500,
                        error=str(replay_err) if replay_err is not None else None,
                    )

        return (
            StreamingResponse(
                subscriber_stream(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                    "X-Cache-Replay": "hit" if hit else "miss",
                },
            ),
            hit,
        )

    async def _pump_upstream(
        self,
        entry: ReplayStreamEntry,
        upstream_response: StreamingResponse,
    ) -> None:
        body_iter = upstream_response.body_iterator
        try:
            async for raw in body_iter:
                chunk = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
                if not chunk:
                    continue
                objs = _parse_sse_json_objects(chunk)
                for obj in objs:
                    if "error" in obj:
                        entry.failed = True
                    usage = obj.get("usageMetadata")
                    if isinstance(usage, dict):
                        entry.usage_meta["prompt_tokens"] = int(
                            usage.get("promptTokenCount") or 0
                        )
                        entry.usage_meta["completion_tokens"] = int(
                            usage.get("candidatesTokenCount") or 0
                        )
                        entry.usage_meta["reasoning_tokens"] = int(
                            usage.get("thoughtsTokenCount") or 0
                        )
                        entry.usage_meta["cached_tokens"] = int(
                            usage.get("cachedContentTokenCount") or 0
                        )
                        entry.usage_meta["total_tokens"] = int(
                            usage.get("totalTokenCount") or 0
                        )
                    if obj.get("modelVersion"):
                        entry.usage_meta["model"] = str(obj["modelVersion"])
                    cands = obj.get("candidates")
                    if isinstance(cands, list) and cands and isinstance(cands[0], dict):
                        fr = cands[0].get("finishReason")
                        if fr:
                            entry.usage_meta["finish_reason"] = str(fr)
                if not entry.has_content and _chunk_has_meaningful_content(chunk):
                    entry.has_content = True

                async with entry.condition:
                    if not entry.overflowed:
                        if (
                            entry.total_bytes + len(chunk) <= _MAX_ENTRY_BYTES
                            and self._total_buffered_bytes() + len(chunk)
                            <= self._max_total_bytes
                        ):
                            entry.chunks.append(chunk)
                            entry.total_bytes += len(chunk)
                        else:
                            entry.overflowed = True
                            entry.total_bytes = 0
                            if self._entries.get(entry.key) is entry:
                                self._entries.pop(entry.key, None)
                            logger.warning(
                                "流式缓存超出内存上限，停止缓存保留并即时释放历史分片: key=%s, model=%s",
                                entry.key[:10],
                                entry.model_id,
                            )
                            if entry.subscribers == 0:
                                break
                            entry.chunks.append(chunk)
                            entry._trim_overflow_chunks()
                    else:
                        if entry.subscribers == 0:
                            break
                        entry.chunks.append(chunk)
                        entry._trim_overflow_chunks()
                    entry.condition.notify_all()
        except asyncio.CancelledError:
            entry.failed = True
            raise
        except Exception as exc:
            entry.error = exc
            entry.failed = True
        finally:
            with CancelScope(shield=True):
                if hasattr(body_iter, "aclose"):
                    with contextlib.suppress(Exception):
                        await body_iter.aclose()
                entry.done = True
                entry.completed_at = time.monotonic()
                async with entry.condition:
                    entry.condition.notify_all()
                # 让出一次调度，让同轮在线订阅者先完成消费与 mark_delivered，避免正常请求误打“已暂存等待回放”
                await asyncio.sleep(0)
                should_evict = (
                    entry.failed
                    or entry.overflowed
                    or not entry.has_content
                    or not entry.chunks
                    or entry.delivered
                    or not is_cache_replay_enabled()
                )
                if should_evict:
                    if self._entries.get(entry.key) is entry:
                        self._entries.pop(entry.key, None)
                elif entry.subscribers == 0:
                    logger.info(
                        "后台续收完成并已暂存等待回放: key=%s, model=%s, 分片=%d, 字节=%d",
                        entry.key[:10],
                        entry.model_id,
                        len(entry.chunks),
                        entry.total_bytes,
                    )
                else:
                    logger.debug(
                        "流式上游已完成（客户端在线交付中）: key=%s, model=%s, 分片=%d",
                        entry.key[:10],
                        entry.model_id,
                        len(entry.chunks),
                    )


@dataclass
class ReplayCompleteEntry(Generic[T]):
    key: str
    model_id: str
    ttl_seconds: float
    bg_task: asyncio.Task[T]
    created_at: float = field(default_factory=time.monotonic)
    completed_at: float | None = None
    done: bool = False
    failed: bool = False
    uncacheable: bool = False
    delivered: bool = False
    bypassed: bool = False
    estimated_bytes: int = 0
    waiters: int = 0
    usage_meta: dict[str, Any] = field(default_factory=dict)

    def is_expired(self, now: float) -> bool:
        if self.delivered or self.failed or self.uncacheable or self.bypassed:
            return True
        if not self.done:
            return False
        done_ts = (
            self.completed_at if self.completed_at is not None else self.created_at
        )
        return (now - done_ts) > self.ttl_seconds


class CompleteReplayHub:
    """管理非流式 / 假流式 / 抗截断的后台续收与一次性缓存回放。"""

    def __init__(
        self,
        *,
        max_active_entries: int | None = None,
        max_total_bytes: int = _MAX_TOTAL_BYTES,
    ) -> None:
        self._entries: dict[str, ReplayCompleteEntry[Any]] = {}
        self._max_active_entries = max_active_entries
        self._max_total_bytes = max(1, int(max_total_bytes))

    def _active_count(self) -> int:
        return sum(1 for v in self._entries.values() if not v.done)

    def _total_buffered_bytes(self) -> int:
        return sum(v.estimated_bytes for v in self._entries.values())

    def _prune(self, *, max_entries: int) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._entries.items() if v.is_expired(now)]
        for k in expired:
            self._entries.pop(k, None)

        if max_entries > 0 and len(self._entries) > max_entries:
            completed = sorted(
                (
                    (v.completed_at or v.created_at, k)
                    for k, v in self._entries.items()
                    if v.done
                ),
                key=lambda item: item[0],
            )
            while len(self._entries) > max_entries and completed:
                _, oldest_key = completed.pop(0)
                self._entries.pop(oldest_key, None)

    def has_valid_entry(self, key: str) -> bool:
        entry = self._entries.get(key)
        return entry is not None and not entry.is_expired(time.monotonic())

    def clear_completed(self) -> int:
        to_remove = [k for k, v in self._entries.items() if v.done or v.delivered]
        for k in to_remove:
            self._entries.pop(k, None)
        return len(to_remove)

    def clear_all(self) -> None:
        for entry in list(self._entries.values()):
            if not entry.bg_task.done():
                entry.bg_task.cancel()
        self._entries.clear()

    def stats(self) -> dict[str, int]:
        self._prune(max_entries=0)
        active = sum(1 for v in self._entries.values() if not v.done)
        ready = sum(
            1
            for v in self._entries.values()
            if v.done and not v.delivered and not v.failed and not v.uncacheable
        )
        return {"active": active, "ready": ready}

    def mark_delivered(self, entry: ReplayCompleteEntry[Any]) -> None:
        entry.delivered = True
        if self._entries.get(entry.key) is entry:
            self._entries.pop(entry.key, None)

    def attach_or_start(
        self,
        *,
        key: str,
        model_id: str,
        producer: Callable[[], Awaitable[T]],
        ttl_seconds: int = 600,
        max_entries: int = 20,
        on_miss: Callable[[], None] | None = None,
    ) -> tuple[ReplayCompleteEntry[T], bool]:
        """获取已有未交付缓存任务，或启动新的后台非流式续收任务。"""
        self._prune(max_entries=max_entries)
        existing = self._entries.get(key)
        now = time.monotonic()
        if existing is not None and not existing.is_expired(now):
            state = "已完成" if existing.done else "后台续收中"
            logger.info(
                "命中完整响应缓存回放: key=%s, model=%s, state=%s",
                key[:10],
                model_id,
                state,
            )
            return existing, True

        if on_miss is not None:
            on_miss()

        active_limit = (
            self._max_active_entries
            if self._max_active_entries is not None
            else max(1, min(max_entries, _DEFAULT_MAX_ACTIVE_ENTRIES))
        )
        bypassed = (
            self._active_count() >= active_limit
            or self._total_buffered_bytes() >= self._max_total_bytes
        )
        if bypassed:
            logger.warning(
                "完整响应缓存回放达到容量保护上限（active=%d/%d, bytes=%d/%d），本次退化为直连透传: model=%s",
                self._active_count(),
                active_limit,
                self._total_buffered_bytes(),
                self._max_total_bytes,
                model_id,
            )

        from aistudio_api.infrastructure.utils.attempt_context import (
            create_tracked_task,
        )

        async def _runner() -> T:
            return await producer()

        task: asyncio.Task[T] = create_tracked_task(_runner())
        entry: ReplayCompleteEntry[T] = ReplayCompleteEntry(
            key=key,
            model_id=model_id,
            ttl_seconds=float(max(30, ttl_seconds)),
            bg_task=task,
            uncacheable=bypassed,
            bypassed=bypassed,
        )
        if not bypassed:
            self._entries[key] = entry
            self._prune(max_entries=max_entries)

        def _on_done(done_task: asyncio.Task[T]) -> None:
            entry.done = True
            entry.completed_at = time.monotonic()
            if done_task.cancelled():
                entry.failed = True
            else:
                try:
                    exc = done_task.exception()
                except Exception:
                    exc = RuntimeError("task inspection failed")
                if exc is not None:
                    entry.failed = True
                elif not entry.bypassed:
                    try:
                        res = done_task.result()
                        entry.usage_meta.update(_extract_usage_from_response(res))
                        est_bytes = _estimate_complete_bytes(res)
                        if not _response_has_meaningful_content(res):
                            entry.uncacheable = True
                        elif (
                            est_bytes > _MAX_ENTRY_BYTES
                            or self._total_buffered_bytes() + est_bytes
                            > self._max_total_bytes
                        ):
                            entry.uncacheable = True
                            logger.warning(
                                "非流式缓存超出内存上限，跳过缓存保留: key=%s, model=%s",
                                entry.key[:10],
                                entry.model_id,
                            )
                        else:
                            entry.estimated_bytes = est_bytes
                    except Exception:
                        entry.uncacheable = True
            if (
                entry.failed
                or entry.uncacheable
                or entry.delivered
                or entry.bypassed
                or not is_cache_replay_enabled()
            ):
                if self._entries.get(entry.key) is entry:
                    self._entries.pop(entry.key, None)
            elif entry.waiters == 0:
                logger.info(
                    "后台非流式续收完成并已暂存等待回放: key=%s, model=%s",
                    entry.key[:10],
                    entry.model_id,
                )
            else:
                logger.debug(
                    "非流式上游已完成（客户端在线等待中）: key=%s, model=%s",
                    entry.key[:10],
                    entry.model_id,
                )

        task.add_done_callback(_on_done)
        return entry, False

    async def await_for_client(
        self,
        entry: ReplayCompleteEntry[T],
        *,
        request: Request | None = None,
        poll_interval: float = 1.0,
        auto_mark_delivered: bool = True,
    ) -> T:
        """等待后台任务完成；若客户端中途或收尾瞬间断开，保留后台任务与缓存不提前销毁。"""
        entry.waiters += 1
        try:
            while not entry.bg_task.done():
                await asyncio.wait({entry.bg_task}, timeout=poll_interval)
                if (
                    not entry.bg_task.done()
                    and request is not None
                    and await is_client_disconnected(request)
                ):
                    if entry.bypassed:
                        entry.bg_task.cancel()
                    else:
                        logger.info(
                            "客户端已断开，保留后台非流式续收任务等待回放: key=%s, model=%s",
                            entry.key[:10],
                            entry.model_id,
                        )
                    raise asyncio.CancelledError(
                        "client disconnected during replay wait"
                    )
            # 关键：任务刚结束时再核验一次客户端连接，防止 1 秒间隙内断连却提前销毁缓存
            if request is not None and await is_client_disconnected(request):
                logger.info(
                    "后台任务完成瞬间客户端已断开，保留缓存等待重连回放: key=%s, model=%s",
                    entry.key[:10],
                    entry.model_id,
                )
                raise asyncio.CancelledError(
                    "client disconnected before replay delivery"
                )
            result = entry.bg_task.result()
            if auto_mark_delivered:
                self.mark_delivered(entry)
            return result
        finally:
            entry.waiters = max(0, entry.waiters - 1)


stream_replay_hub = StreamReplayHub()
complete_replay_hub = CompleteReplayHub()


def clear_all_replay_caches() -> dict[str, int]:
    """清理已完成但未消费的缓存条目（例如用户关闭开关时）。"""
    return {
        "stream_cleared": stream_replay_hub.clear_completed(),
        "complete_cleared": complete_replay_hub.clear_completed(),
    }


def get_replay_cache_stats() -> dict[str, int]:
    s = stream_replay_hub.stats()
    c = complete_replay_hub.stats()
    return {
        "active": s["active"] + c["active"],
        "ready": s["ready"] + c["ready"],
    }
