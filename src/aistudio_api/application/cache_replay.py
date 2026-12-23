"""断连后台续收与一次性缓存回放（Cache Replay）。

核心目标：
1. 将「客户端 ↔ 反代」连接与「反代 ↔ Google 上游」生成任务解耦。
2. 客户端因切后台、锁屏或网络抖动断开时，后台任务继续把上游回复完整收完并缓存在内存中。
3. 客户端重连后再次发起相同请求（同一模型 + 对话内容 + 核心参数指纹）：
   - 后台已生成完 → 直接从缓存秒回放，0 次额外上游请求、不重复扣额度；
   - 后台仍在生成中 → 先补推已缓存的前半段，再无缝衔接实时流。
4. 防重 Roll（Swipe）污染：采用「一次性消费」策略，一旦某条回复被完整交付给客户端，
   立即移出缓存；用户之后再主动点重新生成，就会正常请求上游生成新回复。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from fastapi import Request
from fastapi.responses import StreamingResponse

from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("cache_replay")

T = TypeVar("T")

# 单条流式缓存最大内存保护（16 MiB），避免超大媒体/视频响应撑爆内存
_MAX_ENTRY_BYTES = 16 * 1024 * 1024


def replay_scope_from_request(request: Request | None) -> str:
    """提取调用方 API Key 隔离域，避免不同 Key 之间共享同一份缓存回放。"""
    if request is None:
        return "anonymous"
    req_state = getattr(request, "state", None)
    token = getattr(req_state, "api_key_token", None) if req_state is not None else None
    if token:
        return "key:" + hashlib.sha256(str(token).encode("utf-8")).hexdigest()[:16]
    label = getattr(req_state, "api_key_label", None) if req_state is not None else None
    if label:
        return "label:" + str(label)
    return "anonymous"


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
    scope = api_key_scope if api_key_scope is not None else replay_scope_from_request(request)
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


def _chunk_looks_like_sse_error(chunk: bytes) -> bool:
    """粗略判断上游 SSE 块是否携带错误帧，避免把失败结果留作后续回放。"""
    text = chunk.decode("utf-8", errors="ignore").strip()
    if not text:
        return False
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
        if isinstance(obj, dict) and "error" in obj:
            return True
    return False


@dataclass
class ReplayStreamEntry:
    key: str
    model_id: str
    ttl_seconds: float
    created_at: float = field(default_factory=time.monotonic)
    completed_at: float | None = None
    chunks: list[bytes] = field(default_factory=list)
    total_bytes: int = 0
    overflowed: bool = False
    done: bool = False
    failed: bool = False
    error: Exception | None = None
    delivered: bool = False
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    bg_task: asyncio.Task[None] | None = None

    def is_expired(self, now: float) -> bool:
        if self.delivered:
            return True
        if not self.done:
            return False
        if self.failed or self.overflowed or not self.chunks:
            return True
        done_ts = self.completed_at if self.completed_at is not None else self.created_at
        return (now - done_ts) > self.ttl_seconds


class StreamReplayHub:
    """管理真流式（SSE）的后台续收与一次性缓存回放。"""

    def __init__(self) -> None:
        self._entries: dict[str, ReplayStreamEntry] = {}

    def _prune(self, *, max_entries: int) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._entries.items() if v.is_expired(now)]
        for k in expired:
            self._entries.pop(k, None)

        if max_entries > 0 and len(self._entries) > max_entries:
            # 优先淘汰已完成的最旧条目，避免误删仍在运行中的后台任务
            completed = sorted(
                ((v.completed_at or v.created_at, k) for k, v in self._entries.items() if v.done),
                key=lambda item: item[0],
            )
            while len(self._entries) > max_entries and completed:
                _, oldest_key = completed.pop(0)
                self._entries.pop(oldest_key, None)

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
            if v.done and not v.delivered and not v.failed and not v.overflowed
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
    ) -> tuple[StreamingResponse, bool]:
        """命中未交付缓存则挂载回放，否则启动独立后台续收任务并返回订阅流。"""
        self._prune(max_entries=max_entries)
        entry = self._entries.get(key)
        now = time.monotonic()
        if entry is not None and not entry.is_expired(now):
            hit = True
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
            # 先确保上游 StreamingResponse 对象已构造（若同步校验报错直接抛出，不污染缓存）
            upstream_response = await upstream_factory()
            entry = ReplayStreamEntry(
                key=key,
                model_id=model_id,
                ttl_seconds=float(max(30, ttl_seconds)),
            )
            self._entries[key] = entry
            self._prune(max_entries=max_entries)
            entry.bg_task = asyncio.create_task(
                self._pump_upstream(entry, upstream_response)
            )

        async def subscriber_stream() -> AsyncGenerator[bytes, None]:
            idx = 0
            completed_cleanly = False
            try:
                while True:
                    async with entry.condition:
                        while idx >= len(entry.chunks) and not entry.done:
                            await entry.condition.wait()
                        if idx < len(entry.chunks):
                            chunk = entry.chunks[idx]
                            idx += 1
                        else:
                            if entry.error is not None:
                                raise entry.error
                            completed_cleanly = not entry.failed
                            break
                    yield chunk
            finally:
                if completed_cleanly:
                    self.mark_delivered(entry)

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
                if _chunk_looks_like_sse_error(chunk):
                    entry.failed = True
                if not entry.overflowed:
                    if entry.total_bytes + len(chunk) <= _MAX_ENTRY_BYTES:
                        entry.chunks.append(chunk)
                        entry.total_bytes += len(chunk)
                    else:
                        entry.overflowed = True
                        logger.warning(
                            "流式缓存超出单条上限(%d MiB)，停止缓存保留: key=%s, model=%s",
                            _MAX_ENTRY_BYTES // (1024 * 1024),
                            entry.key[:10],
                            entry.model_id,
                        )
                        entry.chunks.append(chunk)
                else:
                    entry.chunks.append(chunk)
                async with entry.condition:
                    entry.condition.notify_all()
        except Exception as exc:
            entry.error = exc
            entry.failed = True
        finally:
            if hasattr(body_iter, "aclose"):
                try:
                    await body_iter.aclose()
                except Exception:
                    pass
            entry.done = True
            entry.completed_at = time.monotonic()
            async with entry.condition:
                entry.condition.notify_all()
            if entry.failed or entry.overflowed or not entry.chunks or entry.delivered:
                if self._entries.get(entry.key) is entry:
                    self._entries.pop(entry.key, None)
            else:
                logger.info(
                    "后台续收完成并已暂存等待回放: key=%s, model=%s, 分片=%d, 字节=%d",
                    entry.key[:10],
                    entry.model_id,
                    len(entry.chunks),
                    entry.total_bytes,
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
    delivered: bool = False

    def is_expired(self, now: float) -> bool:
        if self.delivered:
            return True
        if not self.done:
            return False
        if self.failed:
            return True
        done_ts = self.completed_at if self.completed_at is not None else self.created_at
        return (now - done_ts) > self.ttl_seconds


class CompleteReplayHub:
    """管理非流式 / 假流式 / 抗截断的后台续收与一次性缓存回放。"""

    def __init__(self) -> None:
        self._entries: dict[str, ReplayCompleteEntry[Any]] = {}

    def _prune(self, *, max_entries: int) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._entries.items() if v.is_expired(now)]
        for k in expired:
            self._entries.pop(k, None)

        if max_entries > 0 and len(self._entries) > max_entries:
            completed = sorted(
                ((v.completed_at or v.created_at, k) for k, v in self._entries.items() if v.done),
                key=lambda item: item[0],
            )
            while len(self._entries) > max_entries and completed:
                _, oldest_key = completed.pop(0)
                self._entries.pop(oldest_key, None)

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
            1 for v in self._entries.values() if v.done and not v.delivered and not v.failed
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

        async def _runner() -> T:
            return await producer()

        task: asyncio.Task[T] = asyncio.create_task(_runner())
        entry: ReplayCompleteEntry[T] = ReplayCompleteEntry(
            key=key,
            model_id=model_id,
            ttl_seconds=float(max(30, ttl_seconds)),
            bg_task=task,
        )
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
            if entry.failed or entry.delivered:
                if self._entries.get(entry.key) is entry:
                    self._entries.pop(entry.key, None)
            else:
                logger.info(
                    "后台非流式续收完成并已暂存等待回放: key=%s, model=%s",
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
    ) -> T:
        """等待后台任务完成；若客户端中途断开则退出等待但不取消后台任务。"""
        while not entry.bg_task.done():
            await asyncio.wait({entry.bg_task}, timeout=poll_interval)
            if not entry.bg_task.done() and request is not None:
                if await request.is_disconnected():
                    logger.info(
                        "客户端已断开，保留后台非流式续收任务等待回放: key=%s, model=%s",
                        entry.key[:10],
                        entry.model_id,
                    )
                    raise asyncio.CancelledError("client disconnected during replay wait")
        result = entry.bg_task.result()
        self.mark_delivered(entry)
        return result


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
