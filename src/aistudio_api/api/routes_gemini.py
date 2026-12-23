"""Gemini-compatible API routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response

from aistudio_api.api.response_models import (
    GeminiCountTokensResponse,
    GeminiCreateDecisionResponse,
    GeminiGenerateContentResponse,
)
from aistudio_api.application.api_service_gemini import (
    handle_gemini_count_tokens,
    handle_gemini_decisions,
    handle_gemini_generate_content,
    resolve_model_path,
)
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.utils.logger import get_logger

from .dependencies import get_client
from .schemas import (
    GeminiCountTokensRequest,
    GeminiCreateDecisionRequest,
    GeminiGenerateContentRequest,
)

logger = get_logger("routes.gemini")
router = APIRouter()


@router.post(
    "/v1beta/{model_path:path}:generateContent",
    response_model=GeminiGenerateContentResponse,
    response_model_exclude_none=True,
)
async def generate_content(
    model_path: str,
    req: GeminiGenerateContentRequest,
    request: Request,
    response: Response,
    client: AIStudioClient = Depends(get_client),
):
    logger.debug("收到 generateContent 请求: model=%s", model_path)
    from aistudio_api.application.api_key_policy import enforce_api_key_policy
    from aistudio_api.application.cache_replay import (
        build_replay_key,
        complete_replay_hub,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cache_replay_settings,
    )
    from aistudio_api.infrastructure.utils import activity_log

    activity_log.set_request_context(
        protocol="gemini",
        path=request.url.path,
        method=request.method,
        client_ip=getattr(request.state, "activity_client_ip", None)
        or activity_log.extract_client_ip(request),
        api_key_label=getattr(request.state, "api_key_label", None),
        requested_model=model_path,
        received_at=getattr(request.state, "activity_received_at", None),
    )
    from aistudio_api.application.enhancements import resolve_flags

    effective_flags = resolve_flags(model_id=model_path)
    resolved_policy_model = await resolve_model_path(
        effective_flags.model_hint or model_path, client
    )
    enforce_api_key_policy(request, resolved_policy_model)
    replay_cfg = get_configured_cache_replay_settings()
    if replay_cfg["enabled"]:
        import asyncio
        import json

        from aistudio_api.application.api_service_gemini import (
            _RequestStreamingResponse,
            classify_gemini_error_payload,
        )

        replay_key = build_replay_key(
            channel="gemini_complete",
            model_id=model_path,
            gemini_req=req,
            request=request,
        )
        replay_entry, replay_hit = complete_replay_hub.attach_or_start(
            key=replay_key,
            model_id=model_path,
            # Cache Replay 必须只缓存可复用的纯 GeminiGenerateContentResponse，
            # 严禁把 10s 超时后生成的一次性 _RequestStreamingResponse 放进缓存供复用。
            producer=lambda: handle_gemini_generate_content(
                model_path, req, client, stream=False, allow_keepalive=False
            ),
            ttl_seconds=int(replay_cfg["ttl_seconds"]),
            max_entries=int(replay_cfg["max_entries"]),
        )
        replay_header_val = "hit" if replay_hit else "miss"
        wait_task = asyncio.create_task(
            complete_replay_hub.await_for_client(replay_entry, request=request)
        )
        try:
            result = await asyncio.wait_for(asyncio.shield(wait_task), timeout=10.0)
            response.headers["X-Cache-Replay"] = replay_header_val
            return result
        except asyncio.CancelledError:
            if not wait_task.done():
                wait_task.cancel()
            await asyncio.gather(wait_task, return_exceptions=True)
            raise
        except TimeoutError:
            logger.info(
                "Cache Replay 非流式等待超过 10s，激活 HTTP 换行保活流: model=%s",
                model_path,
            )

            async def _replay_keepalive_stream():
                try:
                    yield b"\n"
                    while not wait_task.done():
                        try:
                            await asyncio.wait_for(
                                asyncio.shield(wait_task), timeout=10.0
                            )
                            break
                        except TimeoutError:
                            yield b"\n"
                    res = await wait_task
                    yield res.model_dump_json(
                        by_alias=True, exclude_none=True
                    ).encode("utf-8")
                except Exception as exc:
                    code, msg, status_str = classify_gemini_error_payload(exc)
                    err_payload = {
                        "error": {
                            "code": code,
                            "message": msg,
                            "status": status_str,
                        }
                    }
                    yield json.dumps(err_payload, ensure_ascii=False).encode("utf-8")
                finally:
                    if not wait_task.done():
                        wait_task.cancel()
                    await asyncio.gather(wait_task, return_exceptions=True)

            keepalive_resp = _RequestStreamingResponse(
                _replay_keepalive_stream(),
                media_type="application/json",
            )
            keepalive_resp.headers["X-Cache-Replay"] = replay_header_val
            return keepalive_resp
    return await handle_gemini_generate_content(model_path, req, client, stream=False)


@router.post("/v1beta/{model_path:path}:streamGenerateContent")
async def stream_generate_content(
    model_path: str,
    req: GeminiGenerateContentRequest,
    request: Request,
    client: AIStudioClient = Depends(get_client),
):
    logger.debug("收到 streamGenerateContent 请求: model=%s", model_path)
    from aistudio_api.application.api_key_policy import enforce_api_key_policy
    from aistudio_api.application.cache_replay import (
        build_replay_key,
        stream_replay_hub,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cache_replay_settings,
    )
    from aistudio_api.infrastructure.utils import activity_log

    activity_log.set_request_context(
        protocol="gemini",
        path=request.url.path,
        method=request.method,
        client_ip=getattr(request.state, "activity_client_ip", None)
        or activity_log.extract_client_ip(request),
        api_key_label=getattr(request.state, "api_key_label", None),
        requested_model=model_path,
        received_at=getattr(request.state, "activity_received_at", None),
    )
    from aistudio_api.application.enhancements import resolve_flags

    effective_flags = resolve_flags(model_id=model_path)
    resolved_policy_model = await resolve_model_path(
        effective_flags.model_hint or model_path, client
    )
    enforce_api_key_policy(request, resolved_policy_model)
    replay_cfg = get_configured_cache_replay_settings()
    if replay_cfg["enabled"]:
        replay_key = build_replay_key(
            channel="gemini_stream",
            model_id=model_path,
            gemini_req=req,
            request=request,
        )
        streaming_resp, _ = await stream_replay_hub.attach_or_start(
            key=replay_key,
            model_id=model_path,
            upstream_factory=lambda: handle_gemini_generate_content(
                model_path, req, client, stream=True
            ),
            ttl_seconds=int(replay_cfg["ttl_seconds"]),
            max_entries=int(replay_cfg["max_entries"]),
        )
        return streaming_resp
    return await handle_gemini_generate_content(model_path, req, client, stream=True)


@router.post(
    "/v1beta/{model_path:path}:countTokens",
    response_model=GeminiCountTokensResponse,
)
async def count_tokens(
    model_path: str,
    req: GeminiCountTokensRequest,
    client: AIStudioClient = Depends(get_client),
):
    logger.debug("收到 countTokens 请求: model=%s", model_path)
    return await handle_gemini_count_tokens(model_path, req, client)


@router.post(
    "/v1beta/decisions",
    response_model=GeminiCreateDecisionResponse,
)
async def create_decision(
    req: GeminiCreateDecisionRequest,
    request: Request,
    client: AIStudioClient = Depends(get_client),
):
    logger.debug("收到 decisions 请求: model=%s", req.model)
    from aistudio_api.application.api_key_policy import enforce_api_key_policy

    enforce_api_key_policy(request, req.model or "gemini-decision-1")
    return await handle_gemini_decisions(req, client)
