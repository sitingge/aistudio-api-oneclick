"""OpenAI 兼容路由：/v1/chat/completions、/v1/models、/v1/images/generations。

与 /v1beta 的 Google 原生协议并存，两条协议共用同一个账号池与调度器：
Google 原生：  POST /v1beta/models/{model}:generateContent
OpenAI 兼容： POST /v1/chat/completions
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from typing import Any

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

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
    EMPTY_FALLBACK_TEXT,
    build_openai_response_object,
    gemini_response_to_openai,
    gemini_response_to_openai_responses,
    gemini_sse_event_to_openai_deltas,
    make_chunk,
    openai_error_payload,
    openai_request_to_gemini,
    resolve_model_id,
    responses_request_to_chat_payload,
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


def _error_from_exc(exc: Exception, request: Request | None = None) -> JSONResponse:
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
        # 必须使用 split("\n") 而非 splitlines()，避免 U+2028/U+2029/U+0085 等 Unicode 换行符把合法 JSON 拆断丢字。
        for line in block.split("\n"):
            line = line.rstrip("\r").strip()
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


_EMPTY_RECOVERY_ROUNDS = 2
_SSE_KEEPALIVE_INTERVAL_SECONDS = 1.0
_NONSTREAM_KEEPALIVE_INTERVAL_SECONDS = 10.0


async def _execute_openai_nonstream_response(
    *,
    request: Request,
    model_id: str,
    requested_model: str,
    message_count: int,
    producer: Callable[[], Awaitable[Any]],
    build_body: Callable[[Any], Awaitable[dict[str, Any]]],
    replay_cfg: dict[str, Any],
    replay_channel: str,
    gemini_req: GeminiGenerateContentRequest,
    replay_extra: dict[str, Any],
    on_miss: Callable[[], None],
    error_source: str = "openai_keepalive",
) -> Response:
    """执行 OpenAI 非流式生成；超过 10s 未完成时激活 HTTP 换行保活流，避免客户端/反代提前超时。"""
    from aistudio_api.application.api_service_gemini import (
        _close_generation_task,
        _RequestStreamingResponse,
    )
    from aistudio_api.application.cache_replay import (
        build_replay_key,
        complete_replay_hub,
        is_client_disconnected,
        record_replay_hit_activity,
    )
    from aistudio_api.infrastructure.utils.attempt_context import (
        sync_attempt_account_from_task,
    )
    from aistudio_api.infrastructure.utils.error_log import record_error

    keepalive_interval = max(0.01, float(_NONSTREAM_KEEPALIVE_INTERVAL_SECONDS))

    if replay_cfg["enabled"]:
        try:
            replay_key = build_replay_key(
                channel=replay_channel,
                model_id=model_id,
                gemini_req=gemini_req,
                extra=replay_extra,
                request=request,
            )
            replay_entry, replay_hit = complete_replay_hub.attach_or_start(
                key=replay_key,
                model_id=model_id,
                producer=producer,
                ttl_seconds=int(replay_cfg["ttl_seconds"]),
                max_entries=int(replay_cfg["max_entries"]),
                on_miss=on_miss,
            )
        except HTTPException as exc:
            resp_err = _error_from_exc(exc, request)
            if exc.headers:
                for hk, hv in exc.headers.items():
                    resp_err.headers[hk] = hv
            return resp_err
        except Exception as exc:
            return _error_from_exc(exc, request)

        replay_header_val = "hit" if replay_hit else "miss"
        replay_headers = {"X-Cache-Replay": replay_header_val}
        wait_task = asyncio.create_task(
            complete_replay_hub.await_for_client(
                replay_entry, request=request, auto_mark_delivered=False
            )
        )
        try:
            resp = await asyncio.wait_for(
                asyncio.shield(wait_task), timeout=keepalive_interval
            )
            if await is_client_disconnected(request):
                raise asyncio.CancelledError("client disconnected before replay return")
            body = await build_body(resp)
            if await is_client_disconnected(request):
                raise asyncio.CancelledError("client disconnected before replay return")
            complete_replay_hub.mark_delivered(replay_entry)
            if replay_hit:
                record_replay_hit_activity(
                    model=model_id,
                    mode="非流式",
                    stream=False,
                    protocol="openai",
                    message_count=message_count,
                    usage_meta=replay_entry.usage_meta,
                )
            return JSONResponse(content=body, headers=replay_headers)
        except asyncio.CancelledError:
            await _close_generation_task(wait_task)  # type: ignore[arg-type]
            with CancelScope(shield=True):
                disconnected = await is_client_disconnected(request)
            if disconnected:
                return Response(status_code=499)
            raise
        except TimeoutError as exc:
            if wait_task.done():
                sync_attempt_account_from_task(replay_entry.bg_task)
                return _error_from_exc(exc, request)
            logger.info(
                "Cache Replay OpenAI 非流式等待超过 %.0fs，激活 HTTP 换行保活流: path=%s, model=%s",
                keepalive_interval,
                request.url.path,
                requested_model,
            )

            async def _replay_keepalive_stream() -> AsyncGenerator[bytes, None]:
                try:
                    yield b"\n"
                    while not wait_task.done():
                        try:
                            await asyncio.wait_for(
                                asyncio.shield(wait_task), timeout=keepalive_interval
                            )
                            break
                        except TimeoutError:
                            if await is_client_disconnected(request):
                                return
                            yield b"\n"
                    resp = await wait_task
                    if await is_client_disconnected(request):
                        return
                    body = await build_body(resp)
                    if await is_client_disconnected(request):
                        return
                    yield json.dumps(body, ensure_ascii=False).encode("utf-8")
                    complete_replay_hub.mark_delivered(replay_entry)
                    if replay_hit:
                        record_replay_hit_activity(
                            model=model_id,
                            mode="非流式",
                            stream=False,
                            protocol="openai",
                            message_count=message_count,
                            usage_meta=replay_entry.usage_meta,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    sync_attempt_account_from_task(replay_entry.bg_task)
                    status, err_body = openai_error_payload(exc)
                    err_obj = (
                        err_body.get("error") if isinstance(err_body, dict) else {}
                    )
                    err_dict = err_obj if isinstance(err_obj, dict) else {}
                    err_rec = record_error(
                        path=request.url.path,
                        method=request.method,
                        status=status,
                        message=str(err_dict.get("message") or exc),
                        code=str(err_dict.get("type") or "api_error"),
                        model=requested_model,
                        detail=getattr(exc, "detail", None),
                        exc=exc,
                        upstream_body=str(exc),
                        source=f"{error_source}_replay",
                    )
                    if isinstance(err_body, dict) and isinstance(
                        err_body.get("error"), dict
                    ):
                        err_body["error"]["error_id"] = err_rec["id"]
                    yield json.dumps(err_body, ensure_ascii=False).encode("utf-8")
                finally:
                    await _close_generation_task(wait_task)  # type: ignore[arg-type]

            keepalive_resp = _RequestStreamingResponse(
                _replay_keepalive_stream(),
                media_type="application/json",
                generation_task=wait_task,  # type: ignore[arg-type]
            )
            keepalive_resp.headers["X-Cache-Replay"] = replay_header_val
            return keepalive_resp
        except HTTPException as exc:
            sync_attempt_account_from_task(replay_entry.bg_task)
            resp_err = _error_from_exc(exc, request)
            if exc.headers:
                for hk, hv in exc.headers.items():
                    resp_err.headers[hk] = hv
            return resp_err
        except Exception as exc:
            sync_attempt_account_from_task(replay_entry.bg_task)
            return _error_from_exc(exc, request)

    from aistudio_api.infrastructure.utils.attempt_context import create_tracked_task

    async def _produce_body() -> dict[str, Any]:
        resp = await producer()
        return await build_body(resp)

    work_task: asyncio.Task[dict[str, Any]] = create_tracked_task(_produce_body())
    try:
        body = await asyncio.wait_for(
            asyncio.shield(work_task), timeout=keepalive_interval
        )
        return JSONResponse(content=body)
    except asyncio.CancelledError:
        await _close_generation_task(work_task)  # type: ignore[arg-type]
        with CancelScope(shield=True):
            disconnected = await is_client_disconnected(request)
        if disconnected:
            return Response(status_code=499)
        raise
    except TimeoutError as exc:
        if work_task.done():
            sync_attempt_account_from_task(work_task)
            return _error_from_exc(exc, request)
        logger.info(
            "OpenAI 非流式请求耗时超过 %.0fs，激活 HTTP 换行保活流: path=%s, model=%s",
            keepalive_interval,
            request.url.path,
            requested_model,
        )

        async def _nonstream_keepalive_stream() -> AsyncGenerator[bytes, None]:
            try:
                yield b"\n"
                while not work_task.done():
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(work_task), timeout=keepalive_interval
                        )
                        break
                    except TimeoutError:
                        if await is_client_disconnected(request):
                            return
                        yield b"\n"
                body = await work_task
                yield json.dumps(body, ensure_ascii=False).encode("utf-8")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                sync_attempt_account_from_task(work_task)
                status, err_body = openai_error_payload(exc)
                err_obj = err_body.get("error") if isinstance(err_body, dict) else {}
                err_dict = err_obj if isinstance(err_obj, dict) else {}
                err_rec = record_error(
                    path=request.url.path,
                    method=request.method,
                    status=status,
                    message=str(err_dict.get("message") or exc),
                    code=str(err_dict.get("type") or "api_error"),
                    model=requested_model,
                    detail=getattr(exc, "detail", None),
                    exc=exc,
                    upstream_body=str(exc),
                    source=error_source,
                )
                if isinstance(err_body, dict) and isinstance(
                    err_body.get("error"), dict
                ):
                    err_body["error"]["error_id"] = err_rec["id"]
                yield json.dumps(err_body, ensure_ascii=False).encode("utf-8")
            finally:
                await _close_generation_task(work_task)  # type: ignore[arg-type]

        return _RequestStreamingResponse(
            _nonstream_keepalive_stream(),
            media_type="application/json",
            generation_task=work_task,  # type: ignore[arg-type]
        )
    except HTTPException as exc:
        sync_attempt_account_from_task(work_task)
        resp_err = _error_from_exc(exc, request)
        if exc.headers:
            for hk, hv in exc.headers.items():
                resp_err.headers[hk] = hv
        return resp_err
    except Exception as exc:
        sync_attempt_account_from_task(work_task)
        return _error_from_exc(exc, request)


def _format_stream_failure_notice(
    exc: Exception,
    body: dict[str, Any],
    *,
    has_prefix: bool = False,
) -> str:
    err = body.get("error") if isinstance(body, dict) else {}
    msg = (
        str(err.get("message") or exc or "上游响应异常").strip()
        if isinstance(err, dict)
        else str(exc)
    )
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
        role_sent = False
        last_usage: dict[str, Any] | None = None
        recovered_usage: dict[str, Any] | None = None
        visible_chunks = 0
        reasoning_chunks = 0
        tool_call_index = 0
        saw_tool_calls = False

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
            nonlocal \
                role_sent, \
                visible_chunks, \
                reasoning_chunks, \
                tool_call_index, \
                saw_tool_calls
            if not delta:
                return
            out_delta = dict(delta)
            raw_tcs = out_delta.get("tool_calls")
            if isinstance(raw_tcs, list) and raw_tcs:
                reindexed_tcs: list[dict[str, Any]] = []
                for tc in raw_tcs:
                    if isinstance(tc, dict):
                        reindexed_tcs.append({**tc, "index": tool_call_index})
                        tool_call_index += 1
                if reindexed_tcs:
                    out_delta["tool_calls"] = reindexed_tcs
                    saw_tool_calls = True
            if out_delta.get("content") or out_delta.get("tool_calls"):
                visible_chunks += 1
            if out_delta.get("reasoning_content"):
                reasoning_chunks += 1
            if not role_sent:
                out_delta = {"role": "assistant", **out_delta}
                role_sent = True
            yield (
                "data: "
                + json.dumps(
                    make_chunk(
                        chunk_id=chunk_id,
                        created=created,
                        model=requested_model,
                        delta=out_delta,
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
                    from aistudio_api.application.cache_replay import (
                        is_client_disconnected,
                    )

                    if request is not None and await is_client_disconnected(request):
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
                    # 保留上游真实 HTTP 状态码（429 / 503 / 404 / 401 / 403 / 400 等），不再全部抹平为 500。
                    raw_code = err.get("code")
                    err_status_code = (
                        int(raw_code)
                        if isinstance(raw_code, int) and 400 <= raw_code <= 599
                        else 500
                    )
                    stream_failure = HTTPException(
                        status_code=err_status_code,
                        detail={
                            "message": str(err.get("message") or "upstream error"),
                            "type": str(err.get("status") or "upstream_error"),
                        },
                    )
                    break

                usage = event.get("usageMetadata")
                if isinstance(usage, dict):
                    last_usage = usage

                delta, fr = gemini_sse_event_to_openai_deltas(event)
                if fr:
                    finish_reason = fr
                if delta:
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

        has_emitted_any = visible_chunks > 0 or reasoning_chunks > 0

        if stream_failure is not None and has_emitted_any:
            from aistudio_api.infrastructure.utils.error_log import record_error

            logger.warning("OpenAI 流式转发异常: %s", stream_failure)
            status = openai_error_payload(stream_failure)[0]
            _err = record_error(
                path=path,
                method="POST",
                status=status,
                message=str(stream_failure),
                code="timeout_error"
                if isinstance(stream_failure, TimeoutError)
                else "stream_error",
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

        # 上游 0 正文且 0 思考（安全拦截 / 空候选 / 首包即错误）时，先改用非流式重试拿真实内容；
        # 仅思考流（reasoning_chunks > 0）不视为完全空流；且遇到计入额度的 503 高负载、401/403/429
        # 或超时错误时严禁再做非流式补偿，防止重复扣额度或无意义放大失败。
        _failure_text = str(stream_failure) if stream_failure is not None else ""
        _non_recoverable_failure = stream_failure is not None and (
            isinstance(stream_failure, TimeoutError)
            or (
                isinstance(stream_failure, HTTPException)
                and stream_failure.status_code in (400, 401, 403, 404, 429, 503)
            )
            or "计入账号额度" in _failure_text
            or "experiencing high demand" in _failure_text.lower()
            or "model is overloaded" in _failure_text.lower()
            or "rate limit exceeded" in _failure_text.lower()
            or "daily quota" in _failure_text.lower()
            or "login redirect" in _failure_text.lower()
            or "expired sessions" in _failure_text.lower()
            or "region_not_supported" in _failure_text.lower()
        )
        if (
            not has_emitted_any
            and recover_empty is not None
            and not _non_recoverable_failure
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
                has_rec_tools = isinstance(tool_calls, list) and bool(tool_calls)
                if has_rec_tools:
                    delta["tool_calls"] = tool_calls
                if delta:
                    async for chunk in emit(delta):
                        yield chunk
                    has_emitted_any = True
                usage_payload = recovered.get("usage")
                if isinstance(usage_payload, dict):
                    recovered_usage = usage_payload
                finish_reason = "tool_calls" if has_rec_tools else "stop"

        if not has_emitted_any and stream_failure is not None:
            # 补偿也没救回来（或超时中断）：同时输出可读提示与标准 error 帧，确保酒馆等客户端立刻停止等待并显示提醒。
            from aistudio_api.infrastructure.utils.error_log import record_error

            logger.warning("OpenAI 流式转发异常(补偿失败): %s", stream_failure)
            status = openai_error_payload(stream_failure)[0]
            _err = record_error(
                path=path,
                method="POST",
                status=status,
                message=str(stream_failure),
                code="timeout_error"
                if isinstance(stream_failure, TimeoutError)
                else "stream_error",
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

        if not has_emitted_any:
            # 兜底：宁可给一句可读提示，也不要让客户端收到「流结束但零内容」。
            logger.warning(
                "上游多次空响应，返回兜底提示文本: model=%s", requested_model
            )
            async for chunk in emit({"content": EMPTY_FALLBACK_TEXT}):
                yield chunk

        final_finish = finish_reason or "stop"
        if saw_tool_calls and final_finish == "stop":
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
    on_miss: Callable[[], None] | None = None,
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
        flags_replay_extra,
        is_client_disconnected,
        record_replay_hit_activity,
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
            extra=flags_replay_extra(flags),
            request=request,
        )
        replay_entry, replay_hit = complete_replay_hub.attach_or_start(
            key=replay_key,
            model_id=model_id,
            producer=lambda: generate_complete(model_id, gemini_req, client, flags),
            ttl_seconds=int(replay_cfg["ttl_seconds"]),
            max_entries=int(replay_cfg["max_entries"]),
            on_miss=on_miss,
        )
        gen_task = replay_entry.bg_task
    else:
        from aistudio_api.infrastructure.utils.attempt_context import create_tracked_task

        gen_task = create_tracked_task(
            generate_complete(model_id, gemini_req, client, flags)
        )

    async def event_stream() -> AsyncGenerator[str, None]:
        role_sent = False
        if replay_entry is not None:
            replay_entry.waiters += 1
        try:
            while not gen_task.done():
                await asyncio.wait({gen_task}, timeout=_SSE_KEEPALIVE_INTERVAL_SECONDS)
                if not gen_task.done():
                    if request is not None and await is_client_disconnected(request):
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
            if (
                replay_entry is not None
                and request is not None
                and await is_client_disconnected(request)
            ):
                return
            try:
                resp = gen_task.result() if replay_entry is not None else await gen_task
                content = gemini_response_to_openai(
                    resp, requested_model=requested_model
                )
            except Exception as exc:
                from aistudio_api.infrastructure.utils.attempt_context import (
                    sync_attempt_account_from_task,
                )
                from aistudio_api.infrastructure.utils.error_log import record_error

                sync_attempt_account_from_task(gen_task)
                status, body = openai_error_payload(exc)
                err = body.get("error") if isinstance(body, dict) else {}
                err_dict = err if isinstance(err, dict) else {}
                _err = record_error(
                    path=request.url.path
                    if request is not None
                    else "/v1/chat/completions",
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
            has_content = (
                bool(raw_content) if isinstance(raw_content, (str, list)) else False
            )
            has_reasoning = isinstance(reasoning, str) and bool(reasoning)
            if not has_content and not tool_calls and not has_reasoning:
                # 假流式同样是「一次非流式取全量」，空内容会让客户端判定整轮失败。
                logger.warning(
                    "假流式上游空响应，返回兜底提示: model=%s", requested_model
                )
                raw_content = EMPTY_FALLBACK_TEXT
                finish_reason = "stop"
            delay = sleep_seconds_for_chunk(flags)
            # 当间隔为 0（默认假流式）或包含 base64 媒体数据时一次性推出，避免切碎图片/音频载荷
            text = ""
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
                    {**call, "index": index} for index, call in enumerate(tool_calls)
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
                        or {
                            "prompt_tokens": 0,
                            "completion_tokens": 0,
                            "total_tokens": 0,
                        },
                    }
                )
            yield "data: [DONE]\n\n"
            if replay_entry is not None:
                complete_replay_hub.mark_delivered(replay_entry)
                if replay_hit:
                    record_replay_hit_activity(
                        model=model_id,
                        mode="假流式",
                        stream=True,
                        protocol="openai",
                        message_count=len(gemini_req.contents),
                        usage_meta=replay_entry.usage_meta,
                    )
        finally:
            if replay_entry is not None:
                replay_entry.waiters = max(0, replay_entry.waiters - 1)
            else:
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
    activity_log.set_request_context(
        protocol="openai",
        path=request.url.path,
        method=request.method,
        client_ip=getattr(request.state, "activity_client_ip", None)
        or activity_log.extract_client_ip(request),
        api_key_label=getattr(request.state, "api_key_label", None),
        requested_model=requested_model,
        received_at=getattr(request.state, "activity_received_at", None),
    )
    flags = resolve_flags(model_id=requested_model, payload=payload)
    stream = bool(payload.get("stream"))
    include_usage = _wants_usage(payload)

    try:
        raw_model_hint = (flags.model_hint or requested_model or "").strip()
        lower_raw_model = raw_model_hint.lower()
        if "decision" in lower_raw_model:
            return _error_response(
                400,
                f"模型 {raw_model_hint} 为决策评估模型，不支持 /v1/chat/completions；请改用原生端点 POST /v1beta/decisions",
                request=request,
            )
        if "embedding" in lower_raw_model:
            return _error_response(
                400,
                f"模型 {raw_model_hint} 为嵌入模型，不支持 /v1/chat/completions 对话接口；当前上游 MakerSuite 网关仅支持 GenerateContent / CountTokens / CreateDecision",
                request=request,
            )
        model_id = resolve_model_id(raw_model_hint)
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
        from aistudio_api.application.enhancements import apply_flags_to_request

        # 先注入模型后缀对应的思考强度、画幅画质等参数，再参与缓存回放指纹计算，防止不同后缀撞键
        gemini_req = apply_flags_to_request(gemini_req, flags, model_id=model_id)  # type: ignore[assignment]
    except ValueError as exc:
        return _error_response(400, str(exc), request=request)
    except Exception as exc:
        return _error_from_exc(exc, request)

    from aistudio_api.application.api_key_policy import enforce_api_key_policy
    from aistudio_api.application.api_service_gemini import resolve_model_path
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cache_replay_settings,
    )

    replay_cfg = get_configured_cache_replay_settings()

    try:
        policy_model_id = await resolve_model_path(model_id, client)
        if replay_cfg["enabled"]:
            enforce_api_key_policy(
                request,
                policy_model_id,
                consume=False,
                record_rpm=False,
                check_limits=False,
            )
        else:
            enforce_api_key_policy(request, policy_model_id, consume=True)
    except HTTPException as exc:
        resp_err = _error_from_exc(exc, request)
        if exc.headers:
            for hk, hv in exc.headers.items():
                resp_err.headers[hk] = hv
        return resp_err

    def _consume_key_on_miss() -> None:
        enforce_api_key_policy(request, policy_model_id, consume=True)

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
        from aistudio_api.application.cache_replay import is_client_disconnected

        recovery_rounds = _effective_empty_recovery_rounds()
        for round_index in range(recovery_rounds):
            if await is_client_disconnected(request):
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
            if has_text or (isinstance(tool_calls, list) and tool_calls):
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
    if (
        stream
        and not flags.force_stream
        and (
            flags.fake_stream
            or (flags.anti_truncation and flags.explicit_anti_truncation)
        )
    ):
        try:
            return await _fake_stream_response(
                client=client,
                gemini_req=gemini_req,
                model_id=model_id,
                requested_model=requested_model,
                flags=flags,
                include_usage=include_usage,
                request=request,
                on_miss=_consume_key_on_miss if replay_cfg["enabled"] else None,
            )
        except HTTPException as exc:
            resp_err = _error_from_exc(exc, request)
            if exc.headers:
                for hk, hv in exc.headers.items():
                    resp_err.headers[hk] = hv
            return resp_err

    from aistudio_api.application.cache_replay import (
        build_replay_key,
        flags_replay_extra,
        stream_replay_hub,
    )

    if stream:
        replay_headers: dict[str, str] | None = None
        try:
            if replay_cfg["enabled"]:
                replay_key = build_replay_key(
                    channel="openai_stream",
                    model_id=model_id,
                    gemini_req=gemini_req,
                    extra=flags_replay_extra(flags),
                    request=request,
                )
                gemini_response, replay_hit = await stream_replay_hub.attach_or_start(
                    key=replay_key,
                    model_id=model_id,
                    upstream_factory=lambda: handle_gemini_generate_content(
                        model_id,
                        gemini_req,
                        client,
                        stream=True,
                        flags=flags,
                        record_error_log=False,
                    ),
                    ttl_seconds=int(replay_cfg["ttl_seconds"]),
                    max_entries=int(replay_cfg["max_entries"]),
                    on_miss=_consume_key_on_miss,
                    record_hit_activity=True,
                    activity_mode="真流式",
                    activity_protocol="openai",
                    message_count=len(gemini_req.contents),
                )
                replay_headers = {"X-Cache-Replay": "hit" if replay_hit else "miss"}
            else:
                gemini_response = await handle_gemini_generate_content(
                    model_id,
                    gemini_req,
                    client,
                    stream=True,
                    flags=flags,
                    record_error_log=False,
                )
        except HTTPException as exc:
            resp_err = _error_from_exc(exc, request)
            if exc.headers:
                for hk, hv in exc.headers.items():
                    resp_err.headers[hk] = hv
            return resp_err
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

    async def _build_chat_body(resp: Any) -> dict[str, Any]:
        content = gemini_response_to_openai(resp, requested_model=requested_model)
        choice = content["choices"][0]
        message = choice["message"]
        text = message.get("content")
        tool_calls = message.get("tool_calls")
        reasoning_text = message.get("reasoning_content")
        if (
            not (isinstance(text, (str, list)) and bool(text))
            and not tool_calls
            and not (isinstance(reasoning_text, str) and bool(reasoning_text))
        ):
            recovered = await _recover_empty()
            if recovered:
                has_rec_tools = bool(recovered.get("tool_calls"))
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
                                    if has_rec_tools
                                    else {}
                                ),
                            },
                            "finish_reason": "tool_calls" if has_rec_tools else "stop",
                        }
                    ],
                    "usage": recovered.get("usage") or content.get("usage"),
                }
            else:
                logger.warning(
                    "上游非流式空响应，返回兜底提示: model=%s", requested_model
                )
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
        return content

    return await _execute_openai_nonstream_response(
        request=request,
        model_id=model_id,
        requested_model=requested_model,
        message_count=len(gemini_req.contents),
        producer=lambda: generate_complete(model_id, gemini_req, client, flags),
        build_body=_build_chat_body,
        replay_cfg=replay_cfg,
        replay_channel="openai_complete",
        gemini_req=gemini_req,
        replay_extra=flags_replay_extra(flags),
        on_miss=_consume_key_on_miss,
        error_source="openai_chat_keepalive",
    )


def _responses_sse(event_type: str, payload: dict[str, Any]) -> str:
    return (
        f"event: {event_type}\n"
        "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
    )


def _build_responses_stream_response(
    *,
    gemini_response: StreamingResponse,
    requested_model: str,
    instructions: str | None = None,
    path: str = "/v1/responses",
    request: Request | None = None,
    extra_headers: dict[str, str] | None = None,
) -> StreamingResponse:
    """把上游 Gemini 真流式 SSE 实时翻译成 OpenAI Responses API SSE 事件流（零攒包延迟）。"""
    response_id = f"resp_{uuid.uuid4().hex[:24]}"
    created_at = int(time.time())
    msg_item_id = f"msg_{uuid.uuid4().hex[:24]}"
    reasoning_item_id = f"rs_{uuid.uuid4().hex[:24]}"

    async def event_stream() -> AsyncGenerator[str, None]:
        seq = 0

        def _emit(event_type: str, data: dict[str, Any]) -> str:
            nonlocal seq
            payload = {"type": event_type, "sequence_number": seq, **data}
            seq += 1
            return _responses_sse(event_type, payload)

        initial_resp = build_openai_response_object(
            response_id=response_id,
            created_at=created_at,
            model=requested_model,
            status="in_progress",
            output_items=[],
            output_text="",
            usage=None,
            instructions=instructions,
        )
        yield _emit("response.created", {"response": initial_resp})
        yield _emit("response.in_progress", {"response": initial_resp})

        output_items: list[dict[str, Any]] = []
        reasoning_opened = False
        reasoning_closed = False
        reasoning_output_index = -1
        reasoning_chunks: list[str] = []

        msg_opened = False
        msg_closed = False
        msg_output_index = -1
        text_chunks: list[str] = []

        last_usage: dict[str, Any] | None = None
        stream_failure: Exception | None = None
        client_disconnected = False

        def _close_reasoning() -> list[str]:
            nonlocal reasoning_closed
            if not reasoning_opened or reasoning_closed:
                return []
            reasoning_closed = True
            full_r = "".join(reasoning_chunks)
            part = {"type": "summary_text", "text": full_r}
            item = {
                "id": reasoning_item_id,
                "type": "reasoning",
                "status": "completed",
                "summary": [part],
            }
            output_items[reasoning_output_index] = item
            return [
                _emit(
                    "response.reasoning_summary_text.done",
                    {
                        "item_id": reasoning_item_id,
                        "output_index": reasoning_output_index,
                        "summary_index": 0,
                        "text": full_r,
                    },
                ),
                _emit(
                    "response.reasoning_summary_part.done",
                    {
                        "item_id": reasoning_item_id,
                        "output_index": reasoning_output_index,
                        "summary_index": 0,
                        "part": part,
                    },
                ),
                _emit(
                    "response.output_item.done",
                    {"output_index": reasoning_output_index, "item": item},
                ),
            ]

        def _close_message() -> list[str]:
            nonlocal msg_opened, msg_closed, msg_output_index, msg_item_id, text_chunks
            if not msg_opened or msg_closed:
                return []
            closed_id = msg_item_id
            closed_idx = msg_output_index
            full_t = "".join(text_chunks)
            part = {"type": "output_text", "text": full_t, "annotations": []}
            item = {
                "id": closed_id,
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [part],
            }
            output_items[closed_idx] = item
            # 关闭当前消息后重置状态：若工具调用之后又有新文字，将自动新开一条 message 而不是写入已关闭消息
            msg_opened = False
            msg_closed = False
            msg_output_index = -1
            text_chunks = []
            msg_item_id = f"msg_{uuid.uuid4().hex[:24]}"
            return [
                _emit(
                    "response.output_text.done",
                    {
                        "item_id": closed_id,
                        "output_index": closed_idx,
                        "content_index": 0,
                        "text": full_t,
                    },
                ),
                _emit(
                    "response.content_part.done",
                    {
                        "item_id": closed_id,
                        "output_index": closed_idx,
                        "content_index": 0,
                        "part": part,
                    },
                ),
                _emit(
                    "response.output_item.done",
                    {"output_index": closed_idx, "item": item},
                ),
            ]

        final_finish_reason: str | None = None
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
                    from aistudio_api.application.cache_replay import (
                        is_client_disconnected,
                    )

                    if request is not None and await is_client_disconnected(request):
                        client_disconnected = True
                        break
                    yield ": keepalive\n\n"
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
                    raw_code = err.get("code")
                    err_status_code = (
                        int(raw_code)
                        if isinstance(raw_code, int) and 400 <= raw_code <= 599
                        else 500
                    )
                    stream_failure = HTTPException(
                        status_code=err_status_code,
                        detail={
                            "message": str(err.get("message") or "upstream error"),
                            "type": str(err.get("status") or "upstream_error"),
                        },
                    )
                    break

                usage = event.get("usageMetadata")
                if isinstance(usage, dict):
                    last_usage = usage

                delta, _fr = gemini_sse_event_to_openai_deltas(event)
                if _fr:
                    final_finish_reason = _fr
                if not delta:
                    continue

                r_delta = delta.get("reasoning_content")
                if isinstance(r_delta, str) and r_delta:
                    if not reasoning_opened:
                        reasoning_opened = True
                        reasoning_output_index = len(output_items)
                        r_item = {
                            "id": reasoning_item_id,
                            "type": "reasoning",
                            "status": "in_progress",
                            "summary": [],
                        }
                        output_items.append(r_item)
                        yield _emit(
                            "response.output_item.added",
                            {"output_index": reasoning_output_index, "item": r_item},
                        )
                        yield _emit(
                            "response.reasoning_summary_part.added",
                            {
                                "item_id": reasoning_item_id,
                                "output_index": reasoning_output_index,
                                "summary_index": 0,
                                "part": {"type": "summary_text", "text": ""},
                            },
                        )
                    reasoning_chunks.append(r_delta)
                    yield _emit(
                        "response.reasoning_summary_text.delta",
                        {
                            "item_id": reasoning_item_id,
                            "output_index": reasoning_output_index,
                            "summary_index": 0,
                            "delta": r_delta,
                        },
                    )

                c_delta = delta.get("content")
                if isinstance(c_delta, str) and c_delta:
                    for ev in _close_reasoning():
                        yield ev
                    if not msg_opened:
                        msg_opened = True
                        msg_output_index = len(output_items)
                        m_item = {
                            "id": msg_item_id,
                            "type": "message",
                            "status": "in_progress",
                            "role": "assistant",
                            "content": [],
                        }
                        output_items.append(m_item)
                        yield _emit(
                            "response.output_item.added",
                            {"output_index": msg_output_index, "item": m_item},
                        )
                        yield _emit(
                            "response.content_part.added",
                            {
                                "item_id": msg_item_id,
                                "output_index": msg_output_index,
                                "content_index": 0,
                                "part": {
                                    "type": "output_text",
                                    "text": "",
                                    "annotations": [],
                                },
                            },
                        )
                    text_chunks.append(c_delta)
                    yield _emit(
                        "response.output_text.delta",
                        {
                            "item_id": msg_item_id,
                            "output_index": msg_output_index,
                            "content_index": 0,
                            "delta": c_delta,
                        },
                    )

                t_calls = delta.get("tool_calls")
                if isinstance(t_calls, list) and t_calls:
                    for ev in _close_reasoning():
                        yield ev
                    for ev in _close_message():
                        yield ev
                    for tc in t_calls:
                        if not isinstance(tc, dict):
                            continue
                        fn = (
                            tc.get("function")
                            if isinstance(tc.get("function"), dict)
                            else {}
                        )
                        fn_name = str(fn.get("name") or "")
                        if not fn_name:
                            continue
                        call_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:16]}")
                        fc_item_id = f"fc_{uuid.uuid4().hex[:24]}"
                        args_str = str(fn.get("arguments") or "{}")
                        fc_idx = len(output_items)
                        fc_in_progress = {
                            "id": fc_item_id,
                            "type": "function_call",
                            "status": "in_progress",
                            "call_id": call_id,
                            "name": fn_name,
                            "arguments": "",
                        }
                        output_items.append(fc_in_progress)
                        yield _emit(
                            "response.output_item.added",
                            {"output_index": fc_idx, "item": fc_in_progress},
                        )
                        if args_str:
                            yield _emit(
                                "response.function_call_arguments.delta",
                                {
                                    "item_id": fc_item_id,
                                    "output_index": fc_idx,
                                    "delta": args_str,
                                },
                            )
                        yield _emit(
                            "response.function_call_arguments.done",
                            {
                                "item_id": fc_item_id,
                                "output_index": fc_idx,
                                "arguments": args_str,
                            },
                        )
                        fc_done = {
                            **fc_in_progress,
                            "status": "completed",
                            "arguments": args_str,
                        }
                        output_items[fc_idx] = fc_done
                        yield _emit(
                            "response.output_item.done",
                            {"output_index": fc_idx, "item": fc_done},
                        )
        except Exception as exc:
            stream_failure = exc
        finally:
            with CancelScope(shield=True):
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

        for ev in _close_reasoning():
            yield ev
        for ev in _close_message():
            yield ev

        def _collect_all_output_text() -> str:
            parts: list[str] = []
            for it in output_items:
                if not isinstance(it, dict) or it.get("type") != "message":
                    continue
                for cpart in it.get("content") or []:
                    if isinstance(cpart, dict) and isinstance(cpart.get("text"), str):
                        parts.append(cpart["text"])
            if msg_opened and text_chunks:
                parts.append("".join(text_chunks))
            return "".join(parts)

        if stream_failure is not None:
            from aistudio_api.infrastructure.utils.error_log import record_error

            status, body = openai_error_payload(stream_failure)
            err_dict = body.get("error") if isinstance(body, dict) else {}
            if not isinstance(err_dict, dict):
                err_dict = {"message": str(stream_failure), "code": "stream_error"}
            _err = record_error(
                path=path,
                method="POST",
                status=status,
                message=str(err_dict.get("message") or stream_failure),
                code=str(err_dict.get("type") or "stream_error"),
                model=requested_model,
                exc=stream_failure,
                source="openai_responses_stream",
            )
            err_payload = {
                "code": str(err_dict.get("code") or "stream_error"),
                "message": str(err_dict.get("message") or stream_failure),
                "error_id": _err["id"],
            }
            failed_resp = build_openai_response_object(
                response_id=response_id,
                created_at=created_at,
                model=requested_model,
                status="failed",
                output_items=output_items,
                output_text=_collect_all_output_text(),
                usage=last_usage,
                instructions=instructions,
                error=err_payload,
            )
            yield _emit("response.failed", {"response": failed_resp})
            yield _emit("error", {"error": err_payload})
            return

        if not output_items:
            logger.warning(
                "Responses 真流式上游空响应，返回兜底提示: model=%s", requested_model
            )
            fallback_msg_id = f"msg_{uuid.uuid4().hex[:24]}"
            fallback_idx = len(output_items)
            fallback_in_progress = {
                "id": fallback_msg_id,
                "type": "message",
                "status": "in_progress",
                "role": "assistant",
                "content": [],
            }
            output_items.append(fallback_in_progress)
            yield _emit(
                "response.output_item.added",
                {"output_index": fallback_idx, "item": fallback_in_progress},
            )
            yield _emit(
                "response.content_part.added",
                {
                    "item_id": fallback_msg_id,
                    "output_index": fallback_idx,
                    "content_index": 0,
                    "part": {
                        "type": "output_text",
                        "text": "",
                        "annotations": [],
                    },
                },
            )
            yield _emit(
                "response.output_text.delta",
                {
                    "item_id": fallback_msg_id,
                    "output_index": fallback_idx,
                    "content_index": 0,
                    "delta": EMPTY_FALLBACK_TEXT,
                },
            )
            yield _emit(
                "response.output_text.done",
                {
                    "item_id": fallback_msg_id,
                    "output_index": fallback_idx,
                    "content_index": 0,
                    "text": EMPTY_FALLBACK_TEXT,
                },
            )
            fallback_part = {
                "type": "output_text",
                "text": EMPTY_FALLBACK_TEXT,
                "annotations": [],
            }
            yield _emit(
                "response.content_part.done",
                {
                    "item_id": fallback_msg_id,
                    "output_index": fallback_idx,
                    "content_index": 0,
                    "part": fallback_part,
                },
            )
            fallback_done = {
                "id": fallback_msg_id,
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [fallback_part],
            }
            output_items[fallback_idx] = fallback_done
            yield _emit(
                "response.output_item.done",
                {"output_index": fallback_idx, "item": fallback_done},
            )

        is_truncated = final_finish_reason == "length"
        final_resp = build_openai_response_object(
            response_id=response_id,
            created_at=created_at,
            model=requested_model,
            status="incomplete" if is_truncated else "completed",
            incomplete_details={"reason": "max_output_tokens"}
            if is_truncated
            else None,
            output_items=output_items,
            output_text=_collect_all_output_text(),
            usage=last_usage or {},
            instructions=instructions,
        )
        yield _emit(
            "response.incomplete" if is_truncated else "response.completed",
            {"response": final_resp},
        )

    headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }
    if extra_headers:
        headers.update(extra_headers)
    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers=headers,
    )


async def _fake_responses_stream_response(
    *,
    client: AIStudioClient,
    gemini_req: GeminiGenerateContentRequest,
    model_id: str,
    requested_model: str,
    flags: EnhancementFlags,
    instructions: str | None = None,
    request: Request | None = None,
    on_miss: Callable[[], None] | None = None,
) -> StreamingResponse:
    """假流式 / 抗截断变体在 /v1/responses 下的完整结果切片推送（支持断连缓存回放）。"""
    from aistudio_api.application.api_service_gemini import (
        _close_generation_task,
        _RequestStreamingResponse,
        generate_complete,
    )
    from aistudio_api.application.cache_replay import (
        ReplayCompleteEntry,
        build_replay_key,
        complete_replay_hub,
        flags_replay_extra,
        is_client_disconnected,
        record_replay_hit_activity,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cache_replay_settings,
    )

    response_id = f"resp_{uuid.uuid4().hex[:24]}"
    created_at = int(time.time())
    replay_cfg = get_configured_cache_replay_settings()
    replay_entry: ReplayCompleteEntry[Any] | None = None
    replay_hit = False
    if replay_cfg["enabled"]:
        replay_key = build_replay_key(
            channel="openai_responses_fake_stream",
            model_id=model_id,
            gemini_req=gemini_req,
            extra={**flags_replay_extra(flags), "instructions": instructions},
            request=request,
        )
        replay_entry, replay_hit = complete_replay_hub.attach_or_start(
            key=replay_key,
            model_id=model_id,
            producer=lambda: generate_complete(model_id, gemini_req, client, flags),
            ttl_seconds=int(replay_cfg["ttl_seconds"]),
            max_entries=int(replay_cfg["max_entries"]),
            on_miss=on_miss,
        )
        gen_task = replay_entry.bg_task
    else:
        from aistudio_api.infrastructure.utils.attempt_context import create_tracked_task

        gen_task = create_tracked_task(
            generate_complete(model_id, gemini_req, client, flags)
        )

    async def event_stream() -> AsyncGenerator[str, None]:
        seq = 0

        def _emit(event_type: str, data: dict[str, Any]) -> str:
            nonlocal seq
            payload = {"type": event_type, "sequence_number": seq, **data}
            seq += 1
            return _responses_sse(event_type, payload)

        initial_resp = build_openai_response_object(
            response_id=response_id,
            created_at=created_at,
            model=requested_model,
            status="in_progress",
            output_items=[],
            output_text="",
            usage=None,
            instructions=instructions,
        )
        yield _emit("response.created", {"response": initial_resp})
        yield _emit("response.in_progress", {"response": initial_resp})

        if replay_entry is not None:
            replay_entry.waiters += 1
        try:
            while not gen_task.done():
                await asyncio.wait({gen_task}, timeout=_SSE_KEEPALIVE_INTERVAL_SECONDS)
                if not gen_task.done():
                    if request is not None and await is_client_disconnected(request):
                        return
                    yield ": keepalive\n\n"
            if (
                replay_entry is not None
                and request is not None
                and await is_client_disconnected(request)
            ):
                return
            resp = gen_task.result() if replay_entry is not None else await gen_task
            final_obj = gemini_response_to_openai_responses(
                resp,
                requested_model=requested_model,
                instructions=instructions,
                response_id=response_id,
            )
            delay = sleep_seconds_for_chunk(flags)
            for out_idx, item in enumerate(final_obj.get("output") or []):
                itype = item.get("type")
                iid = str(item.get("id") or f"item_{uuid.uuid4().hex[:16]}")
                if itype == "reasoning":
                    summary_text = ""
                    summary_list = item.get("summary")
                    if isinstance(summary_list, list) and summary_list:
                        summary_text = str(summary_list[0].get("text") or "")
                    yield _emit(
                        "response.output_item.added",
                        {
                            "output_index": out_idx,
                            "item": {
                                "id": iid,
                                "type": "reasoning",
                                "status": "in_progress",
                                "summary": [],
                            },
                        },
                    )
                    yield _emit(
                        "response.reasoning_summary_part.added",
                        {
                            "item_id": iid,
                            "output_index": out_idx,
                            "summary_index": 0,
                            "part": {"type": "summary_text", "text": ""},
                        },
                    )
                    for piece in split_text_for_stream(summary_text, flags.chunk_chars):
                        yield _emit(
                            "response.reasoning_summary_text.delta",
                            {
                                "item_id": iid,
                                "output_index": out_idx,
                                "summary_index": 0,
                                "delta": piece,
                            },
                        )
                        if delay > 0:
                            await asyncio.sleep(delay)
                    yield _emit(
                        "response.reasoning_summary_text.done",
                        {
                            "item_id": iid,
                            "output_index": out_idx,
                            "summary_index": 0,
                            "text": summary_text,
                        },
                    )
                    yield _emit(
                        "response.reasoning_summary_part.done",
                        {
                            "item_id": iid,
                            "output_index": out_idx,
                            "summary_index": 0,
                            "part": {"type": "summary_text", "text": summary_text},
                        },
                    )
                    yield _emit(
                        "response.output_item.done",
                        {"output_index": out_idx, "item": item},
                    )
                elif itype == "message":
                    text_out = ""
                    content_list = item.get("content")
                    if isinstance(content_list, list) and content_list:
                        text_out = str(content_list[0].get("text") or "")
                    yield _emit(
                        "response.output_item.added",
                        {
                            "output_index": out_idx,
                            "item": {
                                "id": iid,
                                "type": "message",
                                "status": "in_progress",
                                "role": "assistant",
                                "content": [],
                            },
                        },
                    )
                    yield _emit(
                        "response.content_part.added",
                        {
                            "item_id": iid,
                            "output_index": out_idx,
                            "content_index": 0,
                            "part": {
                                "type": "output_text",
                                "text": "",
                                "annotations": [],
                            },
                        },
                    )
                    for piece in split_text_for_stream(text_out, flags.chunk_chars):
                        yield _emit(
                            "response.output_text.delta",
                            {
                                "item_id": iid,
                                "output_index": out_idx,
                                "content_index": 0,
                                "delta": piece,
                            },
                        )
                        if delay > 0:
                            await asyncio.sleep(delay)
                    yield _emit(
                        "response.output_text.done",
                        {
                            "item_id": iid,
                            "output_index": out_idx,
                            "content_index": 0,
                            "text": text_out,
                        },
                    )
                    yield _emit(
                        "response.content_part.done",
                        {
                            "item_id": iid,
                            "output_index": out_idx,
                            "content_index": 0,
                            "part": {
                                "type": "output_text",
                                "text": text_out,
                                "annotations": [],
                            },
                        },
                    )
                    yield _emit(
                        "response.output_item.done",
                        {"output_index": out_idx, "item": item},
                    )
                elif itype == "function_call":
                    args_str = str(item.get("arguments") or "{}")
                    yield _emit(
                        "response.output_item.added",
                        {
                            "output_index": out_idx,
                            "item": {
                                **item,
                                "status": "in_progress",
                                "arguments": "",
                            },
                        },
                    )
                    if args_str:
                        yield _emit(
                            "response.function_call_arguments.delta",
                            {
                                "item_id": iid,
                                "output_index": out_idx,
                                "delta": args_str,
                            },
                        )
                    yield _emit(
                        "response.function_call_arguments.done",
                        {
                            "item_id": iid,
                            "output_index": out_idx,
                            "arguments": args_str,
                        },
                    )
                    yield _emit(
                        "response.output_item.done",
                        {"output_index": out_idx, "item": item},
                    )
            yield _emit(
                "response.incomplete"
                if final_obj.get("status") == "incomplete"
                else "response.completed",
                {"response": final_obj},
            )
            if replay_entry is not None:
                complete_replay_hub.mark_delivered(replay_entry)
                if replay_hit:
                    record_replay_hit_activity(
                        model=model_id,
                        mode="假流式",
                        stream=True,
                        protocol="openai",
                        message_count=len(gemini_req.contents),
                        usage_meta=replay_entry.usage_meta,
                    )
        except Exception as exc:
            from aistudio_api.infrastructure.utils.attempt_context import (
                sync_attempt_account_from_task,
            )
            from aistudio_api.infrastructure.utils.error_log import record_error

            sync_attempt_account_from_task(gen_task)
            status, body = openai_error_payload(exc)
            err_dict = body.get("error") if isinstance(body, dict) else {}
            if not isinstance(err_dict, dict):
                err_dict = {"message": str(exc), "code": str(status)}
            _err = record_error(
                path=request.url.path if request is not None else "/v1/responses",
                method=request.method if request is not None else "POST",
                status=status,
                message=str(err_dict.get("message") or exc),
                code=str(err_dict.get("type") or "fake_stream_error"),
                model=requested_model,
                exc=exc,
                upstream_body=str(exc),
                source="openai_responses_fake_stream",
            )
            err_payload = {
                "code": str(err_dict.get("code") or status),
                "message": str(err_dict.get("message") or exc),
                "error_id": _err["id"],
            }
            failed_resp = build_openai_response_object(
                response_id=response_id,
                created_at=created_at,
                model=requested_model,
                status="failed",
                output_items=[],
                output_text="",
                usage=None,
                instructions=instructions,
                error=err_payload,
            )
            yield _emit("response.failed", {"response": failed_resp})
            yield _emit("error", {"error": err_payload})
        finally:
            if replay_entry is not None:
                replay_entry.waiters = max(0, replay_entry.waiters - 1)
            else:
                await _close_generation_task(gen_task)

    try:
        streaming_resp = _RequestStreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            generation_task=None if replay_entry is not None else gen_task,
        )
        if replay_entry is not None:
            streaming_resp.headers["X-Cache-Replay"] = "hit" if replay_hit else "miss"
        return streaming_resp
    except Exception:
        if replay_entry is None:
            await _close_generation_task(gen_task)
        raise


@router.post("/v1/responses/", include_in_schema=False)
@router.post("/v1/responses")
async def openai_responses(
    request: Request,
    client: AIStudioClient = Depends(get_client),
):
    """OpenAI Responses API（``POST /v1/responses``）：适配 Kilo / Codex / 新版 @ai-sdk/openai。

    独立路由，不影响 ``/v1/chat/completions`` 与 ``/v1beta`` 热路径；默认走真流式透传，零额外攒包延迟。
    """
    from aistudio_api.application.api_key_policy import enforce_api_key_policy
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
    activity_log.set_request_context(
        protocol="openai",
        path=request.url.path,
        method=request.method,
        client_ip=getattr(request.state, "activity_client_ip", None)
        or activity_log.extract_client_ip(request),
        api_key_label=getattr(request.state, "api_key_label", None),
        requested_model=requested_model,
        received_at=getattr(request.state, "activity_received_at", None),
    )
    flags = resolve_flags(model_id=requested_model, payload=payload)
    stream = bool(payload.get("stream"))
    instructions = (
        payload.get("instructions")
        if isinstance(payload.get("instructions"), str)
        else None
    )

    try:
        raw_model_hint = (flags.model_hint or requested_model or "").strip()
        lower_raw_model = raw_model_hint.lower()
        if "decision" in lower_raw_model:
            return _error_response(
                400,
                f"模型 {raw_model_hint} 为决策评估模型，不支持 /v1/responses；请改用原生端点 POST /v1beta/decisions",
                request=request,
            )
        if "embedding" in lower_raw_model:
            return _error_response(
                400,
                f"模型 {raw_model_hint} 为嵌入模型，不支持 /v1/responses 对话接口；当前上游 MakerSuite 网关仅支持 GenerateContent / CountTokens / CreateDecision",
                request=request,
            )
        model_id = resolve_model_id(raw_model_hint)
        chat_payload = responses_request_to_chat_payload(payload)
        gemini_req = openai_request_to_gemini(chat_payload, model_id)
        from aistudio_api.application.enhancements import apply_flags_to_request

        gemini_req = apply_flags_to_request(gemini_req, flags, model_id=model_id)  # type: ignore[assignment]
    except Exception as exc:
        return _error_from_exc(exc, request)

    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cache_replay_settings,
    )

    replay_cfg = get_configured_cache_replay_settings()
    try:
        from aistudio_api.application.api_service_gemini import resolve_model_path

        policy_model_id = await resolve_model_path(model_id, client)
        if replay_cfg["enabled"]:
            enforce_api_key_policy(
                request,
                policy_model_id,
                consume=False,
                record_rpm=False,
                check_limits=False,
            )
        else:
            enforce_api_key_policy(request, policy_model_id, consume=True)
    except HTTPException as exc:
        resp_err = _error_from_exc(exc, request)
        if exc.headers:
            for hk, hv in exc.headers.items():
                resp_err.headers[hk] = hv
        return resp_err

    def _consume_key_on_miss() -> None:
        enforce_api_key_policy(request, policy_model_id, consume=True)

    logger.info(
        "OpenAI Responses 请求: model=%s -> %s, stream=%s, fake_stream=%s, anti_trunc=%s, contents=%d",
        requested_model,
        model_id,
        stream,
        flags.fake_stream,
        bool(flags.anti_truncation and flags.explicit_anti_truncation),
        len(gemini_req.contents),
    )

    if (
        stream
        and not flags.force_stream
        and (
            flags.fake_stream
            or (flags.anti_truncation and flags.explicit_anti_truncation)
        )
    ):
        try:
            return await _fake_responses_stream_response(
                client=client,
                gemini_req=gemini_req,
                model_id=model_id,
                requested_model=requested_model,
                flags=flags,
                instructions=instructions,
                request=request,
                on_miss=_consume_key_on_miss if replay_cfg["enabled"] else None,
            )
        except HTTPException as exc:
            resp_err = _error_from_exc(exc, request)
            if exc.headers:
                for hk, hv in exc.headers.items():
                    resp_err.headers[hk] = hv
            return resp_err

    from aistudio_api.application.cache_replay import (
        build_replay_key,
        flags_replay_extra,
        stream_replay_hub,
    )

    if stream:
        replay_headers: dict[str, str] | None = None
        try:
            if replay_cfg["enabled"]:
                replay_key = build_replay_key(
                    channel="openai_responses_stream",
                    model_id=model_id,
                    gemini_req=gemini_req,
                    extra={**flags_replay_extra(flags), "instructions": instructions},
                    request=request,
                )
                gemini_response, replay_hit = await stream_replay_hub.attach_or_start(
                    key=replay_key,
                    model_id=model_id,
                    upstream_factory=lambda: handle_gemini_generate_content(
                        model_id,
                        gemini_req,
                        client,
                        stream=True,
                        flags=flags,
                        record_error_log=False,
                    ),
                    ttl_seconds=int(replay_cfg["ttl_seconds"]),
                    max_entries=int(replay_cfg["max_entries"]),
                    on_miss=_consume_key_on_miss,
                    record_hit_activity=True,
                    activity_mode="真流式",
                    activity_protocol="openai",
                    message_count=len(gemini_req.contents),
                )
                replay_headers = {"X-Cache-Replay": "hit" if replay_hit else "miss"}
            else:
                gemini_response = await handle_gemini_generate_content(
                    model_id,
                    gemini_req,
                    client,
                    stream=True,
                    flags=flags,
                    record_error_log=False,
                )
        except HTTPException as exc:
            resp_err = _error_from_exc(exc, request)
            if exc.headers:
                for hk, hv in exc.headers.items():
                    resp_err.headers[hk] = hv
            return resp_err
        except Exception as exc:
            return _error_from_exc(exc, request)
        return _build_responses_stream_response(
            gemini_response=gemini_response,
            requested_model=requested_model,
            instructions=instructions,
            path=request.url.path,
            request=request,
            extra_headers=replay_headers,
        )

    async def _build_responses_body(resp: Any) -> dict[str, Any]:
        return gemini_response_to_openai_responses(
            resp,
            requested_model=requested_model,
            instructions=instructions,
        )

    return await _execute_openai_nonstream_response(
        request=request,
        model_id=model_id,
        requested_model=requested_model,
        message_count=len(gemini_req.contents),
        producer=lambda: generate_complete(model_id, gemini_req, client, flags),
        build_body=_build_responses_body,
        replay_cfg=replay_cfg,
        replay_channel="openai_responses_complete",
        gemini_req=gemini_req,
        replay_extra={**flags_replay_extra(flags), "instructions": instructions},
        on_miss=_consume_key_on_miss,
        error_source="openai_responses_keepalive",
    )


@router.post("/v1/completions")
async def legacy_completions(
    request: Request,
    client: AIStudioClient = Depends(get_client),
):
    """OpenAI legacy /v1/completions：prompt 直接包装成单轮对话。"""
    from aistudio_api.infrastructure.utils import activity_log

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
    activity_log.set_request_context(
        protocol="openai",
        path=request.url.path,
        method=request.method,
        client_ip=getattr(request.state, "activity_client_ip", None)
        or activity_log.extract_client_ip(request),
        api_key_label=getattr(request.state, "api_key_label", None),
        requested_model=requested_model,
        received_at=getattr(request.state, "activity_received_at", None),
    )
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
    stream = bool(payload.get("stream"))
    include_usage = _wants_usage(payload)
    legacy_replay_headers: dict[str, str] | None = None
    try:
        from aistudio_api.application.api_key_policy import enforce_api_key_policy
        from aistudio_api.application.api_service_gemini import (
            generate_complete,
            handle_gemini_generate_content,
            resolve_model_path,
        )
        from aistudio_api.application.cache_replay import (
            build_replay_key,
            flags_replay_extra,
            stream_replay_hub,
        )
        from aistudio_api.application.enhancements import apply_flags_to_request
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_cache_replay_settings,
        )

        replay_cfg = get_configured_cache_replay_settings()
        policy_model_id = await resolve_model_path(model_id, client)
        if replay_cfg["enabled"]:
            enforce_api_key_policy(
                request,
                policy_model_id,
                consume=False,
                record_rpm=False,
                check_limits=False,
            )
        else:
            enforce_api_key_policy(request, policy_model_id, consume=True)
        gemini_req = openai_request_to_gemini(chat_payload, model_id)
        gemini_req = apply_flags_to_request(gemini_req, flags, model_id=model_id)  # type: ignore[assignment]

        def _consume_key_on_miss() -> None:
            enforce_api_key_policy(request, policy_model_id, consume=True)

        if stream:
            if replay_cfg["enabled"]:
                replay_key = build_replay_key(
                    channel="openai_completions_stream",
                    model_id=model_id,
                    gemini_req=gemini_req,
                    extra=flags_replay_extra(flags),
                    request=request,
                )
                gemini_response, replay_hit = await stream_replay_hub.attach_or_start(
                    key=replay_key,
                    model_id=model_id,
                    upstream_factory=lambda: handle_gemini_generate_content(
                        model_id,
                        gemini_req,
                        client,
                        stream=True,
                        flags=flags,
                        record_error_log=False,
                    ),
                    ttl_seconds=int(replay_cfg["ttl_seconds"]),
                    max_entries=int(replay_cfg["max_entries"]),
                    on_miss=_consume_key_on_miss,
                    record_hit_activity=True,
                    activity_mode="真流式",
                    activity_protocol="openai",
                    message_count=len(gemini_req.contents),
                )
                legacy_replay_headers = {
                    "X-Cache-Replay": "hit" if replay_hit else "miss"
                }
            else:
                gemini_response = await handle_gemini_generate_content(
                    model_id,
                    gemini_req,
                    client,
                    stream=True,
                    flags=flags,
                    record_error_log=False,
                )
        else:

            async def _build_legacy_body(resp: Any) -> dict[str, Any]:
                chat = gemini_response_to_openai(resp, requested_model=requested_model)
                choice = chat["choices"][0]
                message = choice["message"]
                text = (
                    message.get("content")
                    if isinstance(message.get("content"), str)
                    else ""
                )
                return {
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

            return await _execute_openai_nonstream_response(
                request=request,
                model_id=model_id,
                requested_model=requested_model,
                message_count=len(gemini_req.contents),
                producer=lambda: generate_complete(model_id, gemini_req, client, flags),
                build_body=_build_legacy_body,
                replay_cfg=replay_cfg,
                replay_channel="openai_completions_complete",
                gemini_req=gemini_req,
                replay_extra=flags_replay_extra(flags),
                on_miss=_consume_key_on_miss,
                error_source="openai_completions_keepalive",
            )
    except asyncio.CancelledError:
        from aistudio_api.application.cache_replay import is_client_disconnected

        if await is_client_disconnected(request):
            return Response(status_code=499)
        raise
    except HTTPException as exc:
        resp_err = _error_from_exc(exc, request)
        if exc.headers:
            for hk, hv in exc.headers.items():
                resp_err.headers[hk] = hv
        return resp_err
    except Exception as exc:
        return _error_from_exc(exc, request)

    if stream:
        cmpl_id = f"cmpl-{uuid.uuid4().hex}"
        created = int(time.time())

        async def _legacy_stream() -> AsyncGenerator[str, None]:
            finish_reason: str | None = None
            last_usage: dict[str, Any] | None = None
            client_disconnected = False
            sse_iter = _sse_json(gemini_response)
            pending_next: asyncio.Task[dict[str, Any]] | None = None

            def _legacy_keepalive_sse() -> str:
                return _sse(
                    {
                        "id": cmpl_id,
                        "object": "text_completion",
                        "created": created,
                        "model": requested_model,
                        "choices": [
                            {
                                "text": "",
                                "index": 0,
                                "logprobs": None,
                                "finish_reason": None,
                            }
                        ],
                    }
                )

            try:
                while True:
                    if pending_next is None:
                        pending_next = asyncio.create_task(sse_iter.__anext__())
                    done, _ = await asyncio.wait(
                        {pending_next}, timeout=_SSE_KEEPALIVE_INTERVAL_SECONDS
                    )
                    if not done:
                        from aistudio_api.application.cache_replay import (
                            is_client_disconnected,
                        )

                        if await is_client_disconnected(request):
                            client_disconnected = True
                            break
                        yield _legacy_keepalive_sse()
                        continue
                    task = pending_next
                    pending_next = None
                    try:
                        event = task.result()
                    except StopAsyncIteration:
                        break
                    if "error" in event:
                        from aistudio_api.infrastructure.utils.error_log import (
                            record_error,
                        )

                        err = (
                            event.get("error")
                            if isinstance(event.get("error"), dict)
                            else {}
                        )
                        raw_code = err.get("code")
                        code_val = (
                            int(raw_code)
                            if isinstance(raw_code, int) and 400 <= raw_code <= 599
                            else 500
                        )
                        err_exc = HTTPException(
                            status_code=code_val,
                            detail={
                                "message": str(err.get("message") or "upstream error"),
                                "type": str(err.get("status") or "upstream_error"),
                            },
                        )
                        err_status, body = openai_error_payload(err_exc)
                        _err = record_error(
                            path=request.url.path,
                            method=request.method,
                            status=err_status,
                            message=str(err.get("message") or "upstream error"),
                            code=str(err.get("status") or "stream_error"),
                            model=requested_model,
                            exc=err_exc,
                            source="openai_completions_stream",
                        )
                        if isinstance(body, dict) and isinstance(
                            body.get("error"), dict
                        ):
                            body["error"]["error_id"] = _err["id"]
                        yield _sse(body)
                        yield "data: [DONE]\n\n"
                        return
                    usage = event.get("usageMetadata")
                    if isinstance(usage, dict):
                        last_usage = usage
                    delta, fr = gemini_sse_event_to_openai_deltas(event)
                    if fr:
                        finish_reason = fr
                    text_piece = delta.get("content")
                    if isinstance(text_piece, str) and text_piece:
                        yield _sse(
                            {
                                "id": cmpl_id,
                                "object": "text_completion",
                                "created": created,
                                "model": requested_model,
                                "choices": [
                                    {
                                        "text": text_piece,
                                        "index": 0,
                                        "logprobs": None,
                                        "finish_reason": None,
                                    }
                                ],
                            }
                        )
                if client_disconnected:
                    return
                final_payload: dict[str, Any] = {
                    "id": cmpl_id,
                    "object": "text_completion",
                    "created": created,
                    "model": requested_model,
                    "choices": [
                        {
                            "text": "",
                            "index": 0,
                            "logprobs": None,
                            "finish_reason": finish_reason or "stop",
                        }
                    ],
                }
                if include_usage and last_usage is not None:
                    from aistudio_api.application.openai_compat import _usage_to_openai

                    final_payload["usage"] = _usage_to_openai(last_usage)
                yield _sse(final_payload)
                yield "data: [DONE]\n\n"
            finally:
                with CancelScope(shield=True):
                    if pending_next is not None:
                        if not pending_next.done():
                            pending_next.cancel()
                        await asyncio.gather(pending_next, return_exceptions=True)
                    await sse_iter.aclose()
                    body_iter = getattr(gemini_response, "body_iterator", None)
                    if body_iter is not None and hasattr(body_iter, "aclose"):
                        await body_iter.aclose()

        legacy_stream_headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        if legacy_replay_headers:
            legacy_stream_headers.update(legacy_replay_headers)
        return StreamingResponse(
            _legacy_stream(),
            media_type="text/event-stream",
            headers=legacy_stream_headers,
        )

    return _error_response(500, "非流式补全路由状态异常", request=request)


@router.post("/v1/images/generations")
async def images_generations(
    request: Request,
    client: AIStudioClient = Depends(get_client),
):
    """OpenAI 图片生成：复用 Gemini 原生图片模型，返回 b64_json。"""
    from aistudio_api.application.api_service_gemini import (
        generate_complete,
        resolve_model_path,
    )
    from aistudio_api.infrastructure.utils import activity_log

    activity_log.set_protocol("openai")

    try:
        payload: Any = await request.json()
    except Exception:
        return _error_response(400, "请求体必须是合法 JSON", request=request)
    if not isinstance(payload, dict):
        return _error_response(400, "请求体必须是 JSON 对象", request=request)

    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return _error_response(400, "prompt 不能为空", request=request)

    raw_n = payload.get("n")
    if raw_n is not None:
        parsed_n: int | None = None
        if isinstance(raw_n, bool):
            parsed_n = None
        elif isinstance(raw_n, int):
            parsed_n = raw_n
        elif isinstance(raw_n, float):
            if math.isfinite(raw_n) and raw_n.is_integer():
                parsed_n = int(raw_n)
        elif isinstance(raw_n, str):
            n_txt = raw_n.strip()
            if re.fullmatch(r"\d{1,5}", n_txt):
                parsed_n = int(n_txt)
        if parsed_n is None or parsed_n < 1:
            return _error_response(
                400,
                "参数 n 必须是正整数（当前仅支持 n=1）",
                request=request,
            )
        if parsed_n > 1:
            return _error_response(
                400,
                f"当前图片生成接口一次仅支持生成 1 张图片（收到 n={parsed_n}），请将 n 设为 1 或分多次调用",
                request=request,
            )

    requested_model = str(payload.get("model") or DEFAULT_IMAGE_MODEL)
    activity_log.set_request_context(
        protocol="openai",
        path=request.url.path,
        method=request.method,
        client_ip=getattr(request.state, "activity_client_ip", None)
        or activity_log.extract_client_ip(request),
        api_key_label=getattr(request.state, "api_key_label", None),
        requested_model=requested_model,
        received_at=getattr(request.state, "activity_received_at", None),
    )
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
        IMAGE_ASPECT_RATIOS_STANDARD,
        apply_flags_to_request,
        get_image_model_capabilities,
        normalize_image_aspect_ratio,
        normalize_image_size,
    )

    img_cfg: dict[str, Any] = {}
    raw_ratio = payload.get("aspect_ratio") or payload.get("aspectRatio")
    raw_size = payload.get("image_size") or payload.get("imageSize")
    norm_ratio = normalize_image_aspect_ratio(raw_ratio)
    norm_size = normalize_image_size(raw_size)

    # OpenAI 标准 size 参数（如 "1024x1024"、"1792x1024"、"2048x2048"、"auto"）：
    # 映射到模型支持的最接近宽高比，长边 >= 2048 时自动升级画质档位（显式 aspect_ratio / image_size 优先）
    raw_openai_size = payload.get("size")
    if raw_openai_size is not None:
        if not isinstance(raw_openai_size, str) or not raw_openai_size.strip():
            return _error_response(
                400,
                "无效的 size 参数，请使用 WxH 格式（如 1024x1024、1792x1024、2048x2048）或 auto",
                request=request,
            )
        size_text = raw_openai_size.strip()
        size_lower = size_text.lower()
        if size_lower not in ("auto", "default"):
            direct_res = normalize_image_size(size_text)
            direct_ratio = normalize_image_aspect_ratio(size_text)
            if direct_res is not None and direct_res != "auto":
                if norm_size is None:
                    norm_size = direct_res
            elif direct_ratio is not None and direct_ratio != "auto":
                if norm_ratio is None:
                    norm_ratio = direct_ratio
            else:
                m_dim = re.fullmatch(r"(\d{1,5})\s*[x×]\s*(\d{1,5})", size_lower)
                if not m_dim:
                    return _error_response(
                        400,
                        f"无效的 size 参数: {size_text}，请使用 WxH 格式（如 1024x1024、1792x1024，宽高不超过 5 位数字）或 auto",
                        request=request,
                    )
                width, height = int(m_dim.group(1)), int(m_dim.group(2))
                if width <= 0 or height <= 0:
                    return _error_response(
                        400,
                        f"size 的宽高必须大于 0: {size_text}",
                        request=request,
                    )
                caps = get_image_model_capabilities(model_id)
                supported_ratios = [
                    str(r)
                    for r in (caps.get("aspect_ratios") or IMAGE_ASPECT_RATIOS_STANDARD)
                    if ":" in str(r)
                ]
                if norm_ratio is None and supported_ratios:
                    target_log = math.log(width / height)
                    best_ratio = supported_ratios[0]
                    best_dist = float("inf")
                    for cand in supported_ratios:
                        rw_s, rh_s = cand.split(":", 1)
                        cand_log = math.log(int(rw_s) / int(rh_s))
                        dist = abs(target_log - cand_log)
                        if dist < best_dist:
                            best_dist = dist
                            best_ratio = cand
                    norm_ratio = best_ratio
                if norm_size is None:
                    supported_res = [str(r) for r in (caps.get("resolutions") or [])]
                    max_dim = max(width, height)
                    if max_dim >= 3840:
                        if "4K" in supported_res:
                            norm_size = "4K"
                        elif "2K" in supported_res:
                            norm_size = "2K"
                    elif max_dim >= 2048 and "2K" in supported_res:
                        norm_size = "2K"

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

        policy_model_id = await resolve_model_path(model_id, client)
        enforce_api_key_policy(request, policy_model_id)
        resp = await generate_complete(model_id, gemini_req, client, flags)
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
            if getattr(part, "thought", False):
                continue
            if part.inlineData is not None and part.inlineData.data:
                data.append(
                    {"b64_json": part.inlineData.data, "revised_prompt": prompt}
                )
    if not data:
        text_parts = [
            part.text
            for candidate in resp.candidates
            for part in candidate.content.parts
            if part.text and not getattr(part, "thought", False)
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
    from aistudio_api.application.api_key_policy import filter_model_items_for_request
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    client = getattr(runtime_state, "client", None)
    session = client.session if client is not None else None
    clean = model_id.removeprefix("models/")
    info = await model_discovery.get_model_by_id(clean, session=session)
    if info is None or not filter_model_items_for_request(request, [dict(info)]):
        return _error_response(
            404, f"模型不存在: {clean}", "not_found_error", request=request
        )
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
