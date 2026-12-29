"""Models and metadata routes."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Request

from aistudio_api.api.dependencies import get_runtime_state
from aistudio_api.api.response_models import (
    GeminiModelListResponse,
    GeminiModelResponse,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("routes.models")

if TYPE_CHECKING:
    from aistudio_api.api.state import RuntimeState
# 模型列表对客户端必须可读：很多客户端在填 Key 之前就会先探测 /models 与 /v1beta/models
public_router = APIRouter()
router = public_router


def _resolve_model_limits(
    model_data: Mapping[str, object], clean_id: str
) -> tuple[int, int]:
    from aistudio_api.application.enhancements import is_image_model_name
    from aistudio_api.infrastructure.gateway.model_defaults import (
        resolve_model_token_limits,
    )

    default_in, default_out = resolve_model_token_limits(clean_id)
    raw_in = model_data.get("inputTokenLimit")
    raw_out = model_data.get("outputTokenLimit")
    input_tokens = (
        int(raw_in)
        if isinstance(raw_in, (int, float))
        and not isinstance(raw_in, bool)
        and int(raw_in) > 0
        else default_in
    )
    if (
        is_image_model_name(clean_id)
        and "nano-banana-2.1" not in clean_id.lower()
        and input_tokens > default_in
    ):
        input_tokens = default_in
    output_tokens = (
        int(raw_out)
        if isinstance(raw_out, (int, float))
        and not isinstance(raw_out, bool)
        and int(raw_out) > 0
        else default_out
    )
    return input_tokens, output_tokens


def _to_gemini_model(model_data: Mapping[str, object]) -> GeminiModelResponse:
    raw_id = str(model_data.get("id") or model_data.get("name") or "")
    clean_id = raw_id.removeprefix("models/")
    name = f"models/{clean_id}"
    version = str(model_data.get("version") or "001")
    display_name = str(model_data.get("displayName") or clean_id)
    description = str(model_data.get("description") or f"Google {display_name} model")
    input_tokens, output_tokens = _resolve_model_limits(model_data, clean_id)
    raw_methods = model_data.get("supportedGenerationMethods")
    methods = (
        [str(x) for x in raw_methods]
        if isinstance(raw_methods, list) and raw_methods
        else [
            "generateContent",
            "countTokens",
            "createCachedContent",
        ]
    )
    raw_temp = model_data.get("temperature")
    temperature = (
        float(raw_temp)
        if isinstance(raw_temp, (int, float)) and not isinstance(raw_temp, bool)
        else 1.0
    )
    raw_top_p = model_data.get("topP")
    top_p = (
        float(raw_top_p)
        if isinstance(raw_top_p, (int, float)) and not isinstance(raw_top_p, bool)
        else 0.95
    )
    raw_top_k = model_data.get("topK")
    top_k = (
        int(raw_top_k)
        if isinstance(raw_top_k, (int, float)) and not isinstance(raw_top_k, bool)
        else 64
    )
    return GeminiModelResponse(
        name=name,
        version=version,
        displayName=display_name,
        description=description,
        inputTokenLimit=input_tokens,
        outputTokenLimit=output_tokens,
        supportedGenerationMethods=methods,
        temperature=temperature,
        topP=top_p,
        topK=top_k,
    )


def _model_list_options(*, full: bool = False) -> dict[str, object]:
    """模型列表展开参数（默认按 config.yaml enhancements.model_list 与 model_catalog 读取）。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_enhancements,
        get_configured_model_catalog,
    )

    catalog_policy = get_configured_model_catalog()
    if full:
        return {
            "include_base": False,
            "chat_only": False,
            "max_entries": 0,
            "catalog_policy": catalog_policy,
        }

    raw = get_configured_enhancements().get("model_list")
    opts = raw if isinstance(raw, dict) else {}
    try:
        max_entries = int(str(opts.get("max_entries", 0)))
    except (TypeError, ValueError):
        max_entries = 0
    return {
        "include_base": bool(opts.get("include_base", False)),
        "chat_only": bool(opts.get("chat_only", False)),
        "max_entries": max(0, max_entries),
        "catalog_policy": catalog_policy,
    }


@router.get(
    "/v1beta/models/", response_model=GeminiModelListResponse, include_in_schema=False
)
@router.get("/v1beta/models", response_model=GeminiModelListResponse)
async def list_models(
    request: Request,
    runtime_state: RuntimeState = Depends(get_runtime_state),
    full: bool = False,
) -> GeminiModelListResponse:
    session = runtime_state.client.session if runtime_state.client else None
    from aistudio_api.application.api_key_policy import filter_model_items_for_request
    from aistudio_api.application.enhancements import build_model_variants
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    discovered = await model_discovery.get_models(session=session)
    # 每个对话模型暴露「流式 / 假流式 / 抗截断」三个变体
    expanded = build_model_variants(
        discovered,
        prefix_models=True,
        **_model_list_options(full=full),  # type: ignore[arg-type]
    )
    expanded = filter_model_items_for_request(request, expanded)
    models = [_to_gemini_model(item) for item in expanded]
    logger.debug("返回模型列表: count=%d, full=%s", len(models), full)
    return GeminiModelListResponse(models=models)


@router.get("/models/", include_in_schema=False)
@router.get("/models")
async def list_models_compat(
    request: Request,
    runtime_state: RuntimeState = Depends(get_runtime_state),
    full: bool = False,
) -> dict[str, object]:
    """把 ``/models``（少写 /v1 的客户端）也接住。

    同时返回 OpenAI 与 Gemini 两种结构，任何客户端都能解析：
    ``{"object":"list","data":[{id,...}], "models":[{name,...}]}``
    """
    session = runtime_state.client.session if runtime_state.client else None
    from aistudio_api.application.api_key_policy import filter_model_items_for_request
    from aistudio_api.application.enhancements import build_model_variants
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    discovered = await model_discovery.get_models(session=session)
    expanded = build_model_variants(
        discovered,
        prefix_models=False,
        **_model_list_options(full=full),  # type: ignore[arg-type]
    )
    expanded = filter_model_items_for_request(request, expanded)
    gemini = [
        _to_gemini_model({**item, "name": f"models/{item['id']}"}).model_dump(
            mode="json", exclude_none=True
        )
        for item in expanded
        if item.get("id")
    ]
    current = int(time.time())
    openai_entries = []
    for item in expanded:
        raw_item_id = str(item.get("id") or "").removeprefix("models/")
        if not raw_item_id:
            continue
        in_lim, out_lim = _resolve_model_limits(item, raw_item_id)
        openai_entries.append(
            {
                "id": raw_item_id,
                "object": "model",
                "created": current,
                "owned_by": "google-aistudio",
                "context_length": in_lim,
                "max_output_tokens": out_lim,
            }
        )
    logger.debug("返回兼容模型列表: count=%d", len(openai_entries))
    return {"object": "list", "data": openai_entries, "models": gemini}


@router.get("/models/{model_id:path}")
async def get_model_compat(
    model_id: str,
    request: Request,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """``/models/{id}`` 兼容形态（OpenAI 字段 + Gemini 字段并存）。"""
    session = runtime_state.client.session if runtime_state.client else None
    from aistudio_api.application.api_key_policy import filter_model_items_for_request
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    clean = model_id.removeprefix("models/")
    info = await model_discovery.get_model_by_id(clean, session=session)
    if info is None or not filter_model_items_for_request(request, [dict(info)]):
        raise HTTPException(status_code=404, detail=f"模型不存在: {clean}")
    gemini_model = _to_gemini_model(info).model_dump(mode="json", exclude_none=True)
    in_lim, out_lim = _resolve_model_limits(info, clean)
    return {
        "id": clean,
        "object": "model",
        "created": int(time.time()),
        "owned_by": "google-aistudio",
        "context_length": in_lim,
        "max_output_tokens": out_lim,
        "name": gemini_model.get("name"),
        "displayName": gemini_model.get("displayName"),
        "description": gemini_model.get("description"),
        "inputTokenLimit": gemini_model.get("inputTokenLimit"),
        "outputTokenLimit": gemini_model.get("outputTokenLimit"),
    }


@router.get("/v1beta/models/{model_id:path}", response_model=GeminiModelResponse)
async def get_model(
    model_id: str,
    request: Request,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> GeminiModelResponse:
    session = runtime_state.client.session if runtime_state.client else None
    from aistudio_api.application.api_key_policy import filter_model_items_for_request
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    model_info = await model_discovery.get_model_by_id(model_id, session=session)
    if model_info is not None and filter_model_items_for_request(
        request, [dict(model_info)]
    ):
        logger.debug("返回模型详情: model=%s", model_id)
        return _to_gemini_model(model_info)
    logger.warning("模型不存在或当前 API Key 无权访问: model=%s", model_id)
    raise HTTPException(status_code=404, detail="Model not found")
