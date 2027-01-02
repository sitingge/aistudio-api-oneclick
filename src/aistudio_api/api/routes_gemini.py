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
        flags_replay_extra,
        is_client_disconnected,
        record_replay_hit_activity,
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
    from aistudio_api.application.enhancements import (
        apply_flags_to_request,
        resolve_flags,
    )

    effective_flags = resolve_flags(model_id=model_path)
    resolved_policy_model = await resolve_model_path(
        effective_flags.model_hint or model_path, client
    )
    replay_cfg = get_configured_cache_replay_settings()
    if replay_cfg["enabled"]:
        import asyncio
        import json

        from anyio import CancelScope

        from aistudio_api.application.api_service_gemini import (
            _close_generation_task,
            _RequestStreamingResponse,
            classify_gemini_error_payload,
        )

        # 命中缓存时仅校验 Key 有效性、禁用态与模型白名单（跳过次数/RPM 上限），
        # 确保用完最后 1 次额度后断线的客户端能取回已扣过次数的缓存回复；未命中调上游时再严格校验并扣减次数
        enforce_api_key_policy(
            request,
            resolved_policy_model,
            consume=False,
            record_rpm=False,
            check_limits=False,
        )
        fingerprint_req = apply_flags_to_request(
            req, effective_flags, model_id=resolved_policy_model
        )
        replay_key = build_replay_key(
            channel="gemini_complete",
            model_id=resolved_policy_model,
            gemini_req=fingerprint_req,
            extra=flags_replay_extra(effective_flags),
            request=request,
        )
        replay_entry, replay_hit = complete_replay_hub.attach_or_start(
            key=replay_key,
            model_id=resolved_policy_model,
            # Cache Replay 必须只缓存可复用的纯 GeminiGenerateContentResponse，
            # 严禁把 10s 超时后生成的一次性 _RequestStreamingResponse 放进缓存供复用。
            producer=lambda: handle_gemini_generate_content(
                model_path, req, client, stream=False, allow_keepalive=False
            ),
            ttl_seconds=int(replay_cfg["ttl_seconds"]),
            max_entries=int(replay_cfg["max_entries"]),
            on_miss=lambda: enforce_api_key_policy(
                request, resolved_policy_model, consume=True
            ),
        )
        replay_header_val = "hit" if replay_hit else "miss"
        wait_task = asyncio.create_task(
            complete_replay_hub.await_for_client(
                replay_entry, request=request, auto_mark_delivered=False
            )
        )
        try:
            result = await asyncio.wait_for(asyncio.shield(wait_task), timeout=10.0)
            if await is_client_disconnected(request):
                raise asyncio.CancelledError("client disconnected before replay return")
            complete_replay_hub.mark_delivered(replay_entry)
            if replay_hit:
                record_replay_hit_activity(
                    model=resolved_policy_model,
                    mode="非流式",
                    stream=False,
                    protocol="gemini",
                    message_count=len(req.contents),
                    usage_meta=replay_entry.usage_meta,
                )
            response.headers["X-Cache-Replay"] = replay_header_val
            return result
        except asyncio.CancelledError:
            await _close_generation_task(wait_task)  # type: ignore[arg-type]
            with CancelScope(shield=True):
                disconnected = await is_client_disconnected(request)
            if disconnected:
                return Response(status_code=499)
            raise
        except TimeoutError as exc:
            if wait_task.done():
                from fastapi import HTTPException

                from aistudio_api.infrastructure.utils.attempt_context import (
                    sync_attempt_account_from_task,
                )

                sync_attempt_account_from_task(replay_entry.bg_task)
                code, msg, status_str = classify_gemini_error_payload(exc)
                raise HTTPException(
                    status_code=code,
                    detail={"message": msg, "type": status_str},
                ) from exc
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
                            if await is_client_disconnected(request):
                                return
                            yield b"\n"
                    res = await wait_task
                    if await is_client_disconnected(request):
                        return
                    yield res.model_dump_json(by_alias=True, exclude_none=True).encode(
                        "utf-8"
                    )
                    complete_replay_hub.mark_delivered(replay_entry)
                    if replay_hit:
                        record_replay_hit_activity(
                            model=resolved_policy_model,
                            mode="非流式",
                            stream=False,
                            protocol="gemini",
                            message_count=len(req.contents),
                            usage_meta=replay_entry.usage_meta,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    from aistudio_api.infrastructure.utils.attempt_context import (
                        sync_attempt_account_from_task,
                    )
                    from aistudio_api.infrastructure.utils.error_log import (
                        record_error,
                    )

                    sync_attempt_account_from_task(replay_entry.bg_task)
                    code, msg, status_str = classify_gemini_error_payload(exc)
                    err_rec = record_error(
                        path=request.url.path,
                        method=request.method,
                        status=code,
                        message=msg,
                        code=status_str,
                        model=resolved_policy_model,
                        detail=getattr(exc, "detail", None),
                        exc=exc,
                        source="gemini_keepalive_replay",
                    )
                    err_payload = {
                        "error": {
                            "code": code,
                            "message": msg,
                            "status": status_str,
                            "error_id": err_rec["id"],
                        }
                    }
                    yield json.dumps(err_payload, ensure_ascii=False).encode("utf-8")
                finally:
                    await _close_generation_task(wait_task)  # type: ignore[arg-type]

            keepalive_resp = _RequestStreamingResponse(
                _replay_keepalive_stream(),
                media_type="application/json",
                generation_task=wait_task,  # type: ignore[arg-type]
            )
            keepalive_resp.headers["X-Cache-Replay"] = replay_header_val
            return keepalive_resp
    enforce_api_key_policy(request, resolved_policy_model, consume=True)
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
        flags_replay_extra,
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
    from aistudio_api.application.enhancements import (
        apply_flags_to_request,
        resolve_flags,
    )

    effective_flags = resolve_flags(model_id=model_path)
    resolved_policy_model = await resolve_model_path(
        effective_flags.model_hint or model_path, client
    )
    replay_cfg = get_configured_cache_replay_settings()
    if replay_cfg["enabled"]:
        enforce_api_key_policy(
            request,
            resolved_policy_model,
            consume=False,
            record_rpm=False,
            check_limits=False,
        )
        fingerprint_req = apply_flags_to_request(
            req, effective_flags, model_id=resolved_policy_model
        )
        is_fake_mode = not effective_flags.force_stream and (
            effective_flags.fake_stream
            or (
                effective_flags.anti_truncation
                and effective_flags.explicit_anti_truncation
            )
        )
        replay_key = build_replay_key(
            channel="gemini_stream",
            model_id=resolved_policy_model,
            gemini_req=fingerprint_req,
            extra={
                **flags_replay_extra(effective_flags),
                "fake_stream": bool(is_fake_mode),
            },
            request=request,
        )
        streaming_resp, _ = await stream_replay_hub.attach_or_start(
            key=replay_key,
            model_id=resolved_policy_model,
            upstream_factory=lambda: handle_gemini_generate_content(
                model_path, req, client, stream=True
            ),
            ttl_seconds=int(replay_cfg["ttl_seconds"]),
            max_entries=int(replay_cfg["max_entries"]),
            on_miss=lambda: enforce_api_key_policy(
                request, resolved_policy_model, consume=True
            ),
            record_hit_activity=True,
            activity_mode="假流式" if is_fake_mode else "真流式",
            activity_protocol="gemini",
            message_count=len(req.contents),
        )
        return streaming_resp
    enforce_api_key_policy(request, resolved_policy_model, consume=True)
    return await handle_gemini_generate_content(model_path, req, client, stream=True)


@router.post(
    "/v1beta/{model_path:path}:countTokens",
    response_model=GeminiCountTokensResponse,
)
async def count_tokens(
    model_path: str,
    req: GeminiCountTokensRequest,
    request: Request,
    client: AIStudioClient = Depends(get_client),
):
    logger.debug("收到 countTokens 请求: model=%s", model_path)
    from aistudio_api.application.api_key_policy import enforce_api_key_policy
    from aistudio_api.application.enhancements import resolve_flags

    flags = resolve_flags(model_id=model_path)
    resolved_policy_model = await resolve_model_path(
        flags.model_hint or model_path, client
    )
    enforce_api_key_policy(request, resolved_policy_model, consume=False)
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
