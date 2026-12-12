"""回归测试：max_output_tokens 不兼容清理/400 自动重试 与 前端静态资源防旧缓存响应头。"""

from __future__ import annotations

import pytest

from aistudio_api.api.schemas import (
    GeminiContent,
    GeminiGenerateContentRequest,
    GeminiGenerationConfig,
    GeminiPart,
)
from aistudio_api.application.api_service_gemini import (
    _drop_max_output_tokens_if_unsupported,
)
from aistudio_api.application.chat_service import normalize_gemini_request
from aistudio_api.domain.errors import RequestError


def _make_req(max_tokens: int | None = 4096) -> GeminiGenerateContentRequest:
    cfg = GeminiGenerationConfig(maxOutputTokens=max_tokens) if max_tokens is not None else None
    return GeminiGenerateContentRequest(
        contents=[GeminiContent(role="user", parts=[GeminiPart(text="hello")])],
        generationConfig=cfg,
    )


@pytest.mark.parametrize(
    "model_name",
    [
        "gemini-3-pro-image",
        "gemini-3.1-flash-image",
        "gemini-2.5-flash-image",
        "veo-3.0-generate-preview",
        "lyria-2",
        "gemini-2.5-flash-tts",
    ],
)
def test_media_models_strip_max_output_tokens_proactively(model_name: str) -> None:
    normalized = normalize_gemini_request(_make_req(4096), model_name)
    assert normalized.max_tokens is None
    if normalized.generation_config_overrides is not None:
        assert normalized.generation_config_overrides.get("max_tokens") is None


def test_chat_model_preserves_max_output_tokens() -> None:
    normalized = normalize_gemini_request(_make_req(4096), "gemini-3.8-flash")
    assert normalized.max_tokens == 4096
    assert normalized.generation_config_overrides is not None
    assert normalized.generation_config_overrides.get("max_tokens") == 4096


def test_drop_max_output_tokens_on_400_and_prevent_loop() -> None:
    req = _make_req(8192)
    err = RequestError("HTTP 400: max_output_tokens is not supported for this model.")

    retried = _drop_max_output_tokens_if_unsupported(req, err)
    assert retried is not None
    assert retried.generationConfig is not None
    assert retried.generationConfig.maxOutputTokens is None

    # 第二次已无 maxOutputTokens，不能无限重试
    assert _drop_max_output_tokens_if_unsupported(retried, err) is None

    # 无关 400 错误不触发
    other_err = RequestError("HTTP 400: Invalid argument.")
    assert _drop_max_output_tokens_if_unsupported(req, other_err) is None


@pytest.mark.asyncio
async def test_static_assets_return_no_cache_revalidate_header() -> None:
    from aistudio_api.api.app import _RevalidatingStaticFiles, static_dir

    assets_dir = static_dir / "assets"
    js_files = sorted(assets_dir.glob("index-*.js"))
    assert js_files, "expected content-hashed index-*.js in static/assets"

    handler = _RevalidatingStaticFiles(directory=str(assets_dir))
    scope = {
        "type": "http",
        "method": "GET",
        "path": f"/{js_files[0].name}",
        "headers": [],
    }
    resp = await handler.get_response(js_files[0].name, scope)
    assert resp.status_code == 200
    cc = (resp.headers.get("cache-control") or "").lower()
    assert "no-cache" in cc
    assert "must-revalidate" in cc


def test_dump_excludes_polling_and_extension_wait_paths() -> None:
    from aistudio_api.api.app import _is_dump_excluded_path

    # 25s 扩展长轮询、面板轮询与静态资源必须排除，避免 dumps/ 堆积垃圾文件
    for excluded in (
        "/pool/extension/wait",
        "/pool/extension/sync",
        "/pool/overview",
        "/pool/activity",
        "/pool/logs",
        "/pool/quota-reset",
        "/api/accounts",
        "/health",
        "/auth/check",
        "/assets/index.js",
        "/favicon.ico",
        "/",
        "/accounts",
    ):
        assert _is_dump_excluded_path(excluded) is True, excluded

    # 真实模型 API 请求仍正常转储
    for included in (
        "/v1/chat/completions",
        "/v1/models",
        "/v1beta/models/gemini-4-neon:streamGenerateContent",
        "/v1beta/models/gemini-3.8-flash:generateContent",
        "/v1beta/decisions",
    ):
        assert _is_dump_excluded_path(included) is False, included
