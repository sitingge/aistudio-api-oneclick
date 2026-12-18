"""OpenAI 兼容路由：/v1/chat/completions、/v1/models、/v1/images/generations。

与 /v1beta 的 Google 原生协议并存，两条协议共用同一个账号池与调度器：
Google 原生：  POST /v1beta/models/{model}:generateContent
OpenAI 兼容： POST /v1/chat/completions
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from typing import Any

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from aistudio_api.api.dependencies import get_client, get_runtime_state
from aistudio_api.api.schemas import (
    GeminiContent,
    GeminiGenerateContentRequest,
    GeminiGenerationConfig,
    GeminiPart,
)
from aistudio_api.application.enhancements import (
    EnhancementFlags,
    resolve_flags,
    sleep_seconds_for_chunk,
    split_text_for_stream,
)
from aistudio_api.application.openai_compat import (
    gemini_response_to_openai,
    gemini_sse_event_to_openai_deltas,
    make_chunk,
    openai_error_payload,
    openai_request_to_gemini,
    resolve_model_id,
)
from aistudio_api.config import DEFAULT_TEXT_MODEL
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("routes.openai")

router = APIRouter()
# 模型列表对客户端公开（很多客户端在配 Key 前先探测模型）
public_router = APIRouter()

DEFAULT_IMAGE_MODEL = "gemini-3.1-flash-image"


def _error_response(
    status_code: int,
    message: str,
    error_type: str = "invalid_request_error",
    *,
    request: Request | None = None,
    detail: Any = None,
) -> JSONResponse:
    """统一 OpenAI 错误体，并把整条错误写进控制台的「报错记录」。"""
    from aistudio_api.infrastructure.utils.error_log import record_error

    record = record_error(
        path=request.url.path if request is not None else "/v1",
        method=request.method if request is not None else "POST",
        status=status_code,
        message=message,
        code=error_type,
        detail=detail,
        source="openai",
    )
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": message,
                "type": error_type,
                "param": None,
                "code": status_code,
                "error_id": record["id"],
            }
        },
    )


def _error_from_exc(
    exc: Exception, request: Request | None = None
) -> JSONResponse:
    """把内部异常翻译成 OpenAI 错误体，同时完整留档（含堆栈）。"""
    from aistudio_api.infrastructure.utils.error_log import record_error

    status, body = openai_error_payload(exc)
    err = body.get("error") if isinstance(body, dict) else {}
    err_dict = err if isinstance(err, dict) else {}
    record = record_error(
        path=request.url.path if request is not None else "/v1",
        method=request.method if request is not None else "POST",
        status=status,
        message=str(err_dict.get("message") or exc),
        code=str(err_dict.get("type") or "api_error"),
        exc=exc,
        upstream_body=str(exc),
        source="openai",
    )
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body["error"]["error_id"] = record["id"]
    return JSONResponse(status_code=status, content=body)


def _iter_sse_payloads(raw_text: str) -> list[str]:
    payloads: list[str] = []
    for block in raw_text.split("\n\n"):
        for line in block.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                data = line[5:].strip()
                if data:
                    payloads.append(data)
    return payloads


def _wants_usage(payload: dict[str, Any]) -> bool:
    opts = payload.get("stream_options")
    if isinstance(opts, dict):
        return bool(opts.get("include_usage", True))
    return True


async def _sse_json(
    response: StreamingResponse,
) -> AsyncGenerator[dict[str, Any], None]:
    iterator = response.body_iterator
    buffer = ""
    async with aclosing(iterator):  # type: ignore[arg-type]
        async for raw in iterator:
            text = (
                raw.decode("utf-8", errors="replace")
                if isinstance(raw, bytes)
                else str(raw)
            )
            buffer += text
            while "\n\n" in buffer:
                frame, buffer = buffer.split("\n\n", 1)
                for data in _iter_sse_payloads(frame):
                    if data == "[DONE]":
                        continue
                    try:
                        event = json.loads(data)
                    except Exception:
                        continue
                    if isinstance(event, dict):
                        yield event


EMPTY_FALLBACK_TEXT = (
    "（上游这次没有返回内容：常见于模型侧安全拦截或空候选。"
    "若开启了自动重试，网关已按设定次数重试；若仍为空请直接重发，或改用 -假流式 变体/其他模型。）"
)

_EMPTY_RECOVERY_ROUNDS = 2
_SSE_KEEPALIVE_INTERVAL_SECONDS = 1.0


def _format_stream_failure_notice(
    exc: Exception,
    body: dict[str, Any],
    *,
    has_prefix: bool = False,
) -> str:
    err = body.get("error") if isinstance(body, dict) else {}
    msg = str(err.get("message") or exc or "上游响应异常").strip() if isinstance(err, dict) else str(exc)
    lowered = msg.lower()
    is_timeout = (
        isinstance(exc, TimeoutError)
        or "timeout" in lowered
        or "timed out" in lowered
        or "超时" in msg
    )
    tag = "[超时中断提醒]" if is_timeout else "[调用中断提醒]"
    prefix = "\n\n" if has_prefix else ""
    return f"{prefix}{tag} {msg}"


def _effective_empty_recovery_rounds() -> int:
    """空响应非流式补偿重试轮数：默认关闭自动重试时为 0。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_auto_retry_settings,
    )

    cfg = get_configured_auto_retry_settings()
    if not cfg.get("enabled"):
        return 0
    raw = cfg.get("max_retries", 0)
    retries = int(raw) if isinstance(raw, int) and not isinstance(raw, bool) else 0
    return min(_EMPTY_RECOVERY_ROUNDS, max(0, retries))


def _build_stream_response(
    *,
    gemini_response: StreamingResponse,
    requested_model: str,
    include_usage: bool,
    path: str = "/v1/chat/completions",
    request: Request | None = None,
    recover_empty: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> StreamingResponse:
    chunk_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())

    async def event_stream() -> AsyncGenerator[str, None]:
        finish_reason: str | None = None
        # Gemini 一个 SSE 事件只吐一个 functionCall，而 openai_compat 里的 index
        # 是「本事件内」的序号，跨事件恒为 0。客户端按 index 累加 arguments，
        # 会把多个不同 tool call 的参数拼成一条。这里统一改成跨事件全局递增。
        tool_call_seq = 0
        role_sent = False
        last_usage: dict[str, Any] | None = None
        recovered_usage: dict[str, Any] | None = None
        visible_chunks = 0

        def _keepalive_sse() -> str:
            nonlocal role_sent
            delta = (
                {"role": "assistant", "content": ""}
                if not role_sent
                else {"content": ""}
            )
            role_sent = True
            return _sse(
                make_chunk(
                    chunk_id=chunk_id,
                    created=created,
                    model=requested_model,
                    delta=delta,
                )
            )

        async def emit(delta: dict[str, Any]) -> AsyncGenerator[str, None]:
            nonlocal role_sent, visible_chunks
            if not delta:
                return
            if delta.get("content") or delta.get("tool_calls"):
                visible_chunks += 1
            if not role_sent:
                delta = {"role": "assistant", **delta}
                role_sent = True
            yield (
                "data: "
                + json.dumps(
                    make_chunk(
                        chunk_id=chunk_id,
                        created=created,
                        model=requested_model,
                        delta=delta,
                    ),
                    ensure_ascii=False,
                )
                + "\n\n"
            )

        stream_failure: Exception | None = None
        client_disconnected = False
        sse_iter = _sse_json(gemini_response)
        pending_next: asyncio.Task[dict[str, Any]] | None = None
        try:
            while True:
                if pending_next is None:
                    pending_next = asyncio.create_task(sse_iter.__anext__())
                done, _ = await asyncio.wait(
                    {pending_next}, timeout=_SSE_KEEPALIVE_INTERVAL_SECONDS
                )
                if not done:
                    if request is not None and await request.is_disconnected():
                        client_disconnected = True
                        break
                    # 对齐 uncut-bridge：每秒发送空 JSON 增量保持客户端计时与连接活跃，同时 1s 内感知停止/重生成
                    yield _keepalive_sse()
                    continue
                task = pending_next
                pending_next = None
                try:
                    event = task.result()
                except StopAsyncIteration:
                    break
                if "error" in event:
                    err = (
                        event.get("error")
                        if isinstance(event.get("error"), dict)
                        else {}
                    )
                    # 一个字都还没吐给客户端时，这个错误可以靠非流式补偿救回来，
                    # 不要直接把错误帧推给客户端（客户端会整轮失败）。
                    stream_failure = RuntimeError(
                        str(err.get("message") or "upstream error")
                    )
                    break

                usage = event.get("usageMetadata")
                if isinstance(usage, dict):
                    last_usage = usage

                delta, fr = gemini_sse_event_to_openai_deltas(event)
                if fr:
                    finish_reason = fr
                if delta:
                    # 把本事件内从 0 开始的 index 重排到全局序号，避免跨事件撞车。
                    pending_calls = delta.get("tool_calls")
                    if pending_calls:
                        for call in pending_calls:
                            call["index"] = tool_call_seq
                            tool_call_seq += 1
                    async for chunk in emit(delta):
                        yield chunk
        except Exception as exc:  # 流中断保留异常，稍后决定是重试还是报错
            stream_failure = exc
        finally:
            with CancelScope(shield=True):
                # 必须先取消并等待挂起的 __anext__() 任务结束，再关闭异步生成器，
                # 否则会触发 "aclose(): asynchronous generator is already running"。
                if pending_next is not None:
                    if not pending_next.done():
                        pending_next.cancel()
                    await asyncio.gather(pending_next, return_exceptions=True)
                await sse_iter.aclose()
                body_iter = getattr(gemini_response, "body_iterator", None)
                if body_iter is not None and hasattr(body_iter, "aclose"):
                    await body_iter.aclose()

        if client_disconnected:
            return

        if stream_failure is not None and visible_chunks:
            from aistudio_api.infrastructure.utils.error_log import record_error

            logger.warning("OpenAI 流式转发异常: %s", stream_failure)
            status = openai_error_payload(stream_failure)[0]
            _err = record_error(
                path=path,
                method="POST",
                status=status,
                message=str(stream_failure),
                code="timeout_error" if isinstance(stream_failure, TimeoutError) else "stream_error",
                model=requested_model,
                exc=stream_failure,
                source="openai_stream",
            )
            _status, body = openai_error_payload(stream_failure)
            body["error"]["error_id"] = _err["id"]
            notice = _format_stream_failure_notice(
                stream_failure, body, has_prefix=True
            )
            async for chunk in emit({"content": notice}):
                yield chunk
            yield _sse(
                make_chunk(
                    chunk_id=chunk_id,
                    created=created,
                    model=requested_model,
                    delta={},
                    finish_reason="stop",
                )
            )
            yield "data: " + json.dumps(body, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"
            return

        # 上游 0 正文（安全拦截 / 空候选 / 首包即错误）时，先改用非流式重试拿真实内容；
        # 若已超时则不再二次阻塞等待，直接向前端报告超时中断。
        if (
            visible_chunks == 0
            and recover_empty is not None
            and not isinstance(stream_failure, TimeoutError)
        ):
            logger.warning(
                "上游流式返回空内容(finish=%s, error=%s)，切换非流式补偿重试",
                finish_reason,
                stream_failure,
            )
            recovered = await recover_empty()
            if recovered:
                delta: dict[str, Any] = {}
                text = recovered.get("text")
                if isinstance(text, str) and text:
                    delta["content"] = text
                tool_calls = recovered.get("tool_calls")
                if isinstance(tool_calls, list) and tool_calls:
                    delta["tool_calls"] = tool_calls
                if delta:
                    async for chunk in emit(delta):
                        yield chunk
                usage_payload = recovered.get("usage")
                if isinstance(usage_payload, dict):
                    recovered_usage = usage_payload
                finish_reason = "stop"

        if visible_chunks == 0 and stream_failure is not None:
            # 补偿也没救回来（或超时中断）：同时输出可读提示与标准 error 帧，确保酒馆等客户端立刻停止等待并显示提醒。
            from aistudio_api.infrastructure.utils.error_log import record_error

            logger.warning("OpenAI 流式转发异常(补偿失败): %s", stream_failure)
            status = openai_error_payload(stream_failure)[0]
            _err = record_error(
                path=path,
                method="POST",
                status=status,
                message=str(stream_failure),
                code="timeout_error" if isinstance(stream_failure, TimeoutError) else "stream_error",
                model=requested_model,
                exc=stream_failure,
                source="openai_stream",
            )
            _status, body = openai_error_payload(stream_failure)
            body["error"]["error_id"] = _err["id"]
            notice = _format_stream_failure_notice(
                stream_failure, body, has_prefix=False
            )
            async for chunk in emit({"content": notice}):
                yield chunk
            yield _sse(
                make_chunk(
                    chunk_id=chunk_id,
                    created=created,
                    model=requested_model,
                    delta={},
                    finish_reason="stop",
                )
            )
            yield "data: " + json.dumps(body, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"
            return

        if visible_chunks == 0:
            # 兜底：宁可给一句可读提示，也不要让客户端收到「流结束但零内容」。
            logger.warning("上游多次空响应，返回兜底提示文本: model=%s", requested_model)
            async for chunk in emit({"content": EMPTY_FALLBACK_TEXT}):
                yield chunk

        final_finish = finish_reason or "stop"
        # Gemini 把 functionCall 和 finishReason 拆在不同 SSE 事件里发，
        # 事件内的 "tool_calls 覆盖 stop" 修正永远命中不到。流末尾统一补判。
        if tool_call_seq > 0 and final_finish == "stop":
            final_finish = "tool_calls"
        if final_finish not in ("stop", "length", "tool_calls"):
            final_finish = "stop"
        yield (
            "data: "
            + json.dumps(
                make_chunk(
                    chunk_id=chunk_id,
                    created=created,
                    model=requested_model,
                    delta={},
                    finish_reason=final_finish,
                ),
                ensure_ascii=False,
            )
            + "\n\n"
        )
        if include_usage and recovered_usage is not None:
            yield (
                "data: "
                + json.dumps(
                    {
                        "id": chunk_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": requested_model,
                        "choices": [],
                        "usage": recovered_usage,
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )
            yield "data: [DONE]\n\n"
            return
        if include_usage:
            from aistudio_api.application.openai_compat import _usage_to_openai

            usage_payload = _usage_to_openai(last_usage) or {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            }
            yield (
                "data: "
                + json.dumps(
                    {
                        "id": chunk_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": requested_model,
                        "choices": [],
                        "usage": usage_payload,
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )
        yield "data: [DONE]\n\n"

    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    if extra_headers:
        headers.update(extra_headers)
    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers=headers,
    )


def _sse(payload: dict[str, Any]) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


async def _fake_stream_response(
    *,
    client: AIStudioClient,
    gemini_req: GeminiGenerateContentRequest,
    model_id: str,
    requested_model: str,
    flags: EnhancementFlags,
    include_usage: bool,
    request: Request | None = None,
) -> Any:
    """假流式 / 抗截断：非流式拿完整结果，等待期间保活心跳，拿到后再切片以 SSE 推给客户端。"""
    from aistudio_api.application.api_service_gemini import (
        _close_generation_task,
        _RequestStreamingResponse,
        generate_complete,
    )

    from aistudio_api.application.cache_replay import (
        ReplayCompleteEntry,
        build_replay_key,
        complete_replay_hub,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cache_replay_settings,
    )

    started = time.perf_counter()
    chunk_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    replay_cfg = get_configured_cache_replay_settings()
    replay_entry: ReplayCompleteEntry[Any] | None = None
    replay_hit = False
    if replay_cfg["enabled"]:
        replay_key = build_replay_key(
            channel="openai_fake_stream",
            model_id=model_id,
            gemini_req=gemini_req,
            extra={
                "anti_truncation": bool(
                    flags.anti_truncation and flags.explicit_anti_truncation
                ),
            },
        )
        replay_entry, replay_hit = complete_replay_hub.attach_or_start(
            key=replay_key,
            model_id=model_id,
            producer=lambda: generate_complete(model_id, gemini_req, client, flags),
            ttl_seconds=int(replay_cfg["ttl_seconds"]),
            max_entries=int(replay_cfg["max_entries"]),
        )
        gen_task = replay_entry.bg_task
    else:
        gen_task = asyncio.create_task(
            generate_complete(model_id, gemini_req, client, flags)
        )

    async def event_stream() -> AsyncGenerator[str, None]:
        role_sent = False
        try:
            while not gen_task.done():
                await asyncio.wait(
                    {gen_task}, timeout=_SSE_KEEPALIVE_INTERVAL_SECONDS
                )
                if not gen_task.done():
                    if request is not None and await request.is_disconnected():
                        return
                    yield _sse(
                        make_chunk(
                            chunk_id=chunk_id,
                            created=created,
                            model=requested_model,
                            delta=(
                                {"role": "assistant", "content": ""}
                                if not role_sent
                                else {"content": ""}
                            ),
                        )
                    )
                    role_sent = True
            try:
                resp = gen_task.result() if replay_entry is not None else await gen_task
                content = gemini_response_to_openai(
                    resp, requested_model=requested_model
                )
            except Exception as exc:
                from aistudio_api.infrastructure.utils.error_log import record_error

                status, body = openai_error_payload(exc)
                err = body.get("error") if isinstance(body, dict) else {}
                err_dict = err if isinstance(err, dict) else {}
                _err = record_error(
                    path=request.url.path if request is not None else "/v1/chat/completions",
                    method=request.method if request is not None else "POST",
                    status=status,
                    message=str(err_dict.get("message") or exc),
                    code=str(err_dict.get("type") or "api_error"),
                    model=requested_model,
                    exc=exc,
                    upstream_body=str(exc),
                    source="openai_fake_stream",
                )
                if isinstance(body, dict) and isinstance(body.get("error"), dict):
                    body["error"]["error_id"] = _err["id"]
                notice = _format_stream_failure_notice(exc, body, has_prefix=False)
                delta = (
                    {"role": "assistant", "content": notice}
                    if not role_sent
                    else {"content": notice}
                )
                role_sent = True
                yield _sse(
                    make_chunk(
                        chunk_id=chunk_id,
                        created=created,
                        model=requested_model,
                        delta=delta,
                    )
                )
                yield _sse(
                    make_chunk(
                        chunk_id=chunk_id,
                        created=created,
                        model=requested_model,
                        delta={},
                        finish_reason="stop",
                    )
                )
                yield _sse(body)
                yield "data: [DONE]\n\n"
                return

            choice = content["choices"][0]
            message = choice["message"]
            usage = content.get("usage")
            finish_reason = choice.get("finish_reason") or "stop"
            raw_content = message.get("content")
            reasoning = message.get("reasoning_content")
            tool_calls = message.get("tool_calls")
            has_content = bool(raw_content) if isinstance(raw_content, (str, list)) else False
            if not has_content and not tool_calls:
                # 假流式同样是「一次非流式取全量」，空内容会让客户端判定整轮失败。
                logger.warning("假流式上游空响应，返回兜底提示: model=%s", requested_model)
                raw_content = EMPTY_FALLBACK_TEXT
                finish_reason = "stop"
            delay = sleep_seconds_for_chunk(flags)
            # 当间隔为 0（默认假流式）或包含 base64 媒体数据时一次性推出，避免切碎图片/音频载荷
            if isinstance(raw_content, list):
                pieces: list[Any] = [raw_content]
            else:
                text = raw_content if isinstance(raw_content, str) else ""
                has_base64_media = "data:" in text and ";base64," in text
                pieces = (
                    ([text] if text else [])
                    if (delay <= 0 or flags.chunk_chars <= 0 or has_base64_media)
                    else split_text_for_stream(text, flags.chunk_chars)
                )
            logger.info(
                "假流式响应: model=%s, 字符=%d, 切片=%d, 用时=%.1fms",
                requested_model,
                len(text),
                len(pieces),
                (time.perf_counter() - started) * 1000,
            )

            if not role_sent:
                yield _sse(
                    make_chunk(
                        chunk_id=chunk_id,
                        created=created,
                        model=requested_model,
                        delta={"role": "assistant"},
                    )
                )
                role_sent = True
            if isinstance(reasoning, str) and reasoning:
                yield _sse(
                    make_chunk(
                        chunk_id=chunk_id,
                        created=created,
                        model=requested_model,
                        delta={"reasoning_content": reasoning},
                    )
                )
            for piece in pieces:
                yield _sse(
                    make_chunk(
                        chunk_id=chunk_id,
                        created=created,
                        model=requested_model,
                        delta={"content": piece},
                    )
                )
                if delay > 0:
                    await asyncio.sleep(delay)
            if isinstance(tool_calls, list) and tool_calls:
                indexed = [
                    {"index": index, **call} for index, call in enumerate(tool_calls)
                ]
                yield _sse(
                    make_chunk(
                        chunk_id=chunk_id,
                        created=created,
                        model=requested_model,
                        delta={"tool_calls": indexed},
                    )
                )
            yield _sse(
                make_chunk(
                    chunk_id=chunk_id,
                    created=created,
                    model=requested_model,
                    delta={},
                    finish_reason=finish_reason,
                )
            )
            if include_usage:
                yield _sse(
                    {
                        "id": chunk_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": requested_model,
                        "choices": [],
                        "usage": usage
                        or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    }
                )
            yield "data: [DONE]\n\n"
            if replay_entry is not None:
                complete_replay_hub.mark_delivered(replay_entry)
        finally:
            if replay_entry is None:
                await _close_generation_task(gen_task)

    streaming_resp = _RequestStreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        generation_task=None if replay_entry is not None else gen_task,
    )
    if replay_entry is not None:
        streaming_resp.headers["X-Cache-Replay"] = "hit" if replay_hit else "miss"
    return streaming_resp


@router.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    client: AIStudioClient = Depends(get_client),
):
    """OpenAI Chat Completions（支持 stream / tools / json_schema）。"""
    from aistudio_api.application.api_service_gemini import (
        generate_complete,
        handle_gemini_generate_content,
    )
    from aistudio_api.infrastructure.utils import activity_log

    activity_log.set_protocol("openai")

    try:
        payload: Any = await request.json()
    except Exception:
        return _error_response(400, "请求体必须是合法 JSON", request=request)
    if not isinstance(payload, dict):
        return _error_response(400, "请求体必须是 JSON 对象", request=request)

    requested_model = str(payload.get("model") or DEFAULT_TEXT_MODEL)
    flags = resolve_flags(model_id=requested_model, payload=payload)
    stream = bool(payload.get("stream"))
    include_usage = _wants_usage(payload)

    try:
        model_id = resolve_model_id(flags.model_hint or requested_model)
        lower_model = model_id.lower()
        if "decision" in lower_model:
            return _error_response(
                400,
                f"模型 {model_id} 为决策评估模型，不支持 /v1/chat/completions；请改用原生端点 POST /v1beta/decisions",
                request=request,
            )
        if "embedding" in lower_model:
            return _error_response(
                400,
                f"模型 {model_id} 为嵌入模型，不支持 /v1/chat/completions 对话接口；当前上游 MakerSuite 网关仅支持 GenerateContent / CountTokens / CreateDecision",
                request=request,
            )
        gemini_req = openai_request_to_gemini(payload, model_id)
    except ValueError as exc:
        return _error_response(400, str(exc), request=request)
    except Exception as exc:
        return _error_from_exc(exc, request)

    from aistudio_api.application.api_key_policy import enforce_api_key_policy

    try:
        enforce_api_key_policy(request, model_id)
    except HTTPException as exc:
        resp_err = _error_from_exc(exc, request)
        if exc.headers:
            for hk, hv in exc.headers.items():
                resp_err.headers[hk] = hv
        return resp_err

    logger.info(
        "OpenAI 请求: model=%s -> %s, stream=%s, fake_stream=%s, anti_trunc=%s, messages=%d",
        requested_model,
        model_id,
        stream,
        flags.fake_stream,
        bool(flags.anti_truncation and flags.explicit_anti_truncation),
        len(gemini_req.contents),
    )

    # 空响应补偿：仅在用户开启自动重试时改用非流式再要一遍；默认关闭时不自动重试。
    async def _recover_empty() -> dict[str, Any] | None:
        recovery_rounds = _effective_empty_recovery_rounds()
        for round_index in range(recovery_rounds):
            if await request.is_disconnected():
                return None
            try:
                retry_resp = await generate_complete(
                    model_id, gemini_req, client, flags
                )
            except Exception as exc:  # 重试本身失败就继续下一轮
                logger.warning(
                    "空响应补偿重试失败(%d/%d): %s",
                    round_index + 1,
                    recovery_rounds,
                    exc,
                )
                continue
            chat = gemini_response_to_openai(
                retry_resp, requested_model=requested_model
            )
            message = chat["choices"][0]["message"]
            text = message.get("content")
            tool_calls = message.get("tool_calls")
            has_text = isinstance(text, (str, list)) and bool(text)
            if has_text or (
                isinstance(tool_calls, list) and tool_calls
            ):
                logger.info(
                    "空响应补偿成功(%d/%d): 字符=%d, tool_calls=%d",
                    round_index + 1,
                    recovery_rounds,
                    len(text) if isinstance(text, (str, list)) else 0,
                    len(tool_calls) if isinstance(tool_calls, list) else 0,
                )
                return {
                    "text": text if isinstance(text, (str, list)) else "",
                    "tool_calls": tool_calls,
                    "usage": chat.get("usage"),
                }
        return None

    # 抗截断 / 假流式：客户端要 stream，但上游用非流式一次拿完整结果，再由网关切片推送
    # ``-流式`` 显式要求真流式直通（force_stream），优先级最高。
    if stream and not flags.force_stream and (
        flags.fake_stream
        or (flags.anti_truncation and flags.explicit_anti_truncation)
    ):
        return await _fake_stream_response(
            client=client,
            gemini_req=gemini_req,
            model_id=model_id,
            requested_model=requested_model,
            flags=flags,
            include_usage=include_usage,
            request=request,
        )

    from aistudio_api.application.cache_replay import (
        build_replay_key,
        complete_replay_hub,
        stream_replay_hub,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cache_replay_settings,
    )

    replay_cfg = get_configured_cache_replay_settings()

    if stream:
        replay_headers: dict[str, str] | None = None
        try:
            if replay_cfg["enabled"]:
                replay_key = build_replay_key(
                    channel="openai_stream",
                    model_id=model_id,
                    gemini_req=gemini_req,
                    extra={"anti_truncation": bool(flags.anti_truncation)},
                )
                gemini_response, replay_hit = await stream_replay_hub.attach_or_start(
                    key=replay_key,
                    model_id=model_id,
                    upstream_factory=lambda: handle_gemini_generate_content(
                        model_id, gemini_req, client, stream=True, flags=flags
                    ),
                    ttl_seconds=int(replay_cfg["ttl_seconds"]),
                    max_entries=int(replay_cfg["max_entries"]),
                )
                replay_headers = {"X-Cache-Replay": "hit" if replay_hit else "miss"}
            else:
                gemini_response = await handle_gemini_generate_content(
                    model_id, gemini_req, client, stream=True, flags=flags
                )
        except Exception as exc:
            return _error_from_exc(exc, request)
        return _build_stream_response(
            gemini_response=gemini_response,
            requested_model=requested_model,
            include_usage=include_usage,
            path=request.url.path,
            request=request,
            recover_empty=_recover_empty,
            extra_headers=replay_headers,
        )

    complete_replay_headers: dict[str, str] | None = None
    try:
        if replay_cfg["enabled"]:
            replay_key = build_replay_key(
                channel="openai_complete",
                model_id=model_id,
                gemini_req=gemini_req,
                extra={"anti_truncation": bool(flags.anti_truncation)},
            )
            replay_entry, replay_hit = complete_replay_hub.attach_or_start(
                key=replay_key,
                model_id=model_id,
                producer=lambda: generate_complete(model_id, gemini_req, client, flags),
                ttl_seconds=int(replay_cfg["ttl_seconds"]),
                max_entries=int(replay_cfg["max_entries"]),
            )
            resp = await complete_replay_hub.await_for_client(
                replay_entry, request=request
            )
            complete_replay_headers = {
                "X-Cache-Replay": "hit" if replay_hit else "miss"
            }
        else:
            resp = await generate_complete(model_id, gemini_req, client, flags)
        content = gemini_response_to_openai(resp, requested_model=requested_model)
    except Exception as exc:
        return _error_from_exc(exc, request)

    choice = content["choices"][0]
    message = choice["message"]
    text = message.get("content")
    tool_calls = message.get("tool_calls")
    if not (isinstance(text, (str, list)) and bool(text)) and not tool_calls:
        recovered = await _recover_empty()
        if recovered:
            content = {
                **content,
                "choices": [
                    {
                        **choice,
                        "message": {
                            "role": "assistant",
                            "content": recovered["text"]
                            if recovered["text"]
                            else None,
                            **(
                                {"tool_calls": recovered["tool_calls"]}
                                if recovered.get("tool_calls")
                                else {}
                            ),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": recovered.get("usage") or content.get("usage"),
            }
        else:
            logger.warning("上游非流式空响应，返回兜底提示: model=%s", requested_model)
            content = {
                **content,
                "choices": [
                    {
                        **choice,
                        "message": {
                            "role": "assistant",
                            "content": EMPTY_FALLBACK_TEXT,
                        },
                        "finish_reason": "stop",
                    }
                ],
            }
    return JSONResponse(content=content, headers=complete_replay_headers)


@router.post("/v1/completions")
async def legacy_completions(
    request: Request,
    client: AIStudioClient = Depends(get_client),
):
    """OpenAI legacy /v1/completions：prompt 直接包装成单轮对话。"""
    try:
        payload: Any = await request.json()
    except Exception:
        return _error_response(400, "请求体必须是合法 JSON", request=request)
    if not isinstance(payload, dict):
        return _error_response(400, "请求体必须是 JSON 对象", request=request)

    prompt = payload.get("prompt")
    if isinstance(prompt, list):
        prompt = "\n".join(str(p) for p in prompt if p is not None)
    if not isinstance(prompt, str) or not prompt:
        return _error_response(400, "prompt 不能为空", request=request)

    requested_model = str(payload.get("model") or DEFAULT_TEXT_MODEL)
    flags = resolve_flags(model_id=requested_model, payload=payload)
    model_id = resolve_model_id(flags.model_hint or requested_model)
    chat_payload: dict[str, Any] = {
        "model": model_id,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": payload.get("temperature"),
        "top_p": payload.get("top_p"),
        "max_tokens": payload.get("max_tokens"),
        "stop": payload.get("stop"),
        "seed": payload.get("seed"),
    }
    for extra_key in (
        "reasoning_effort",
        "reasoningEffort",
        "reasoning",
        "thinking",
        "thinking_level",
        "thinkingLevel",
        "thinking_budget",
        "thinkingBudget",
        "thinking_config",
        "thinkingConfig",
        "generationConfig",
        "generation_config",
        "google",
        "extra_body",
    ):
        if extra_key in payload:
            chat_payload[extra_key] = payload[extra_key]
    try:
        from aistudio_api.application.api_key_policy import enforce_api_key_policy
        from aistudio_api.application.api_service_gemini import (
            generate_complete,
        )

        enforce_api_key_policy(request, model_id)
        gemini_req = openai_request_to_gemini(chat_payload, model_id)
        resp = await generate_complete(model_id, gemini_req, client, flags)
    except HTTPException as exc:
        resp_err = _error_from_exc(exc, request)
        if exc.headers:
            for hk, hv in exc.headers.items():
                resp_err.headers[hk] = hv
        return resp_err
    except Exception as exc:
        return _error_from_exc(exc, request)

    chat = gemini_response_to_openai(resp, requested_model=requested_model)
    choice = chat["choices"][0]
    message = choice["message"]
    text = message.get("content") if isinstance(message.get("content"), str) else ""
    return JSONResponse(
        content={
            "id": chat["id"].replace("chatcmpl", "cmpl"),
            "object": "text_completion",
            "created": chat["created"],
            "model": requested_model,
            "choices": [
                {
                    "index": 0,
                    "text": text or "",
                    "finish_reason": choice["finish_reason"],
                    "logprobs": None,
                }
            ],
            "usage": chat.get("usage"),
        }
    )


@router.post("/v1/images/generations")
async def images_generations(
    request: Request,
    client: AIStudioClient = Depends(get_client),
):
    """OpenAI 图片生成：复用 Gemini 原生图片模型，返回 b64_json。"""
    from aistudio_api.application.api_service_gemini import _do_generate_content

    try:
        payload: Any = await request.json()
    except Exception:
        return _error_response(400, "请求体必须是合法 JSON", request=request)
    if not isinstance(payload, dict):
        return _error_response(400, "请求体必须是 JSON 对象", request=request)

    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return _error_response(400, "prompt 不能为空", request=request)
    requested_model = str(payload.get("model") or DEFAULT_IMAGE_MODEL)
    flags = resolve_flags(model_id=requested_model, payload=payload)
    base_hint = flags.model_hint or requested_model
    lower_req_model = base_hint.lower()
    if (
        "image" not in lower_req_model
        and "imagen" not in lower_req_model
        and "nano-banana" not in lower_req_model
    ):
        base_hint = DEFAULT_IMAGE_MODEL
    model_id = resolve_model_id(base_hint)

    from aistudio_api.application.enhancements import (
        apply_flags_to_request,
        normalize_image_aspect_ratio,
        normalize_image_size,
    )

    img_cfg: dict[str, Any] = {}
    raw_ratio = payload.get("aspect_ratio") or payload.get("aspectRatio")
    raw_size = payload.get("image_size") or payload.get("imageSize")
    norm_ratio = normalize_image_aspect_ratio(raw_ratio)
    norm_size = normalize_image_size(raw_size)
    if norm_ratio is not None:
        img_cfg["aspectRatio"] = norm_ratio
    if norm_size is not None:
        img_cfg["imageSize"] = norm_size

    gemini_req = GeminiGenerateContentRequest(
        contents=[GeminiContent(role="user", parts=[GeminiPart(text=prompt)])],
        generationConfig=GeminiGenerationConfig(
            responseModalities=["TEXT", "IMAGE"],
            imageConfig=img_cfg or None,
        ),
    )
    gemini_req = apply_flags_to_request(gemini_req, flags, model_id=model_id)  # type: ignore[assignment]
    try:
        from aistudio_api.application.api_key_policy import enforce_api_key_policy

        enforce_api_key_policy(request, model_id)
        resp = await _do_generate_content(model_id, gemini_req, client)
    except HTTPException as exc:
        resp_err = _error_from_exc(exc, request)
        if exc.headers:
            for hk, hv in exc.headers.items():
                resp_err.headers[hk] = hv
        return resp_err
    except Exception as exc:
        return _error_from_exc(exc, request)

    data: list[dict[str, Any]] = []
    for candidate in resp.candidates:
        for part in candidate.content.parts:
            if part.inlineData is not None:
                data.append(
                    {"b64_json": part.inlineData.data, "revised_prompt": prompt}
                )
    if not data:
        text_parts = [
            part.text
            for candidate in resp.candidates
            for part in candidate.content.parts
            if part.text
        ]
        return _error_response(
            502,
            "上游未返回图片数据: " + (" ".join(text_parts)[:400] or "empty response"),
            "upstream_error",
            request=request,
        )
    return JSONResponse(content={"created": int(time.time()), "data": data})


@router.post("/v1/embeddings")
async def embeddings(request: Request):
    return _error_response(
        400,
        "本网关基于 Google AI Studio，不支持 /v1/embeddings；请使用 /v1/chat/completions 或 Gemini 原生 /v1beta 接口。",
        "invalid_request_error",
        request=request,
    )


@public_router.get("/v1/models/", include_in_schema=False)
@public_router.get("/v1/models")
async def list_models(
    request: Request,
    runtime_state: Any = Depends(get_runtime_state),
    full: bool = False,
):
    """OpenAI 模型列表（与 /v1beta/models 同源）。

    默认只列对话模型 × 三个变体（约 50 条，避免客户端下拉框截断）；
    ``?full=1`` 返回完整列表（含非对话模型与基础名）。
    """
    from aistudio_api.api.routes_models import _model_list_options
    from aistudio_api.application.api_key_policy import filter_model_items_for_request
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    client = getattr(runtime_state, "client", None)
    session = client.session if client is not None else None
    discovered = await model_discovery.get_models(session=session)
    from aistudio_api.application.enhancements import build_model_variants

    expanded = build_model_variants(
        discovered,
        prefix_models=False,
        **_model_list_options(full=full),  # type: ignore[arg-type]
    )
    expanded = filter_model_items_for_request(request, expanded)
    from aistudio_api.api.routes_models import _resolve_model_limits

    created = int(time.time())
    data = []
    for item in expanded:
        raw_id = str(item.get("id") or item.get("name") or "")
        clean_id = raw_id.removeprefix("models/")
        if not clean_id:
            continue
        in_lim, out_lim = _resolve_model_limits(item, clean_id)
        data.append(
            {
                "id": clean_id,
                "object": "model",
                "created": created,
                "owned_by": "google-aistudio",
                "context_length": in_lim,
                "max_output_tokens": out_lim,
            }
        )
    return {"object": "list", "data": data}


@public_router.get("/v1/models/{model_id:path}")
async def get_model(
    model_id: str,
    request: Request,
    runtime_state: Any = Depends(get_runtime_state),
):
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    client = getattr(runtime_state, "client", None)
    session = client.session if client is not None else None
    clean = model_id.removeprefix("models/")
    info = await model_discovery.get_model_by_id(clean, session=session)
    if info is None:
        return _error_response(404, f"模型不存在: {clean}", "not_found_error", request=request)
    from aistudio_api.api.routes_models import _resolve_model_limits

    in_lim, out_lim = _resolve_model_limits(info, clean)
    return {
        "id": clean,
        "object": "model",
        "created": int(time.time()),
        "owned_by": "google-aistudio",
        "context_length": in_lim,
        "max_output_tokens": out_lim,
    }
