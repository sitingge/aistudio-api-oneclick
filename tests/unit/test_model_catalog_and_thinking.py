"""Unit tests for model categories, client catalog switches, and forced thinking variants."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from aistudio_api.api.app import app
from aistudio_api.api.dependencies import get_client
from aistudio_api.api.response_models import (
    GeminiCandidateResponse,
    GeminiContentResponse,
    GeminiGenerateContentResponse,
    GeminiPartResponse,
)
from aistudio_api.application import api_service_gemini as gemini
from aistudio_api.application.chat_service import normalize_gemini_request
from aistudio_api.application.enhancements import (
    apply_flags_to_request,
    classify_model_category,
    resolve_flags,
)
from aistudio_api.application.openai_compat import openai_request_to_gemini
from aistudio_api.config import settings
from aistudio_api.domain.errors import RequestError
from aistudio_api.domain.models import Candidate, ModelOutput
from aistudio_api.infrastructure.gateway.client import AIStudioClient, PreparedRequest
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.gateway.session import SessionContext


def _build_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


def _mock_ready_client(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setattr(gemini, "ensure_active_account", AsyncMock())
    monkeypatch.setattr(gemini.runtime_state, "account_service", None)
    monkeypatch.setattr(gemini.runtime_state, "rotator", None)
    client = MagicMock(spec=AIStudioClient)
    client.prepare_request = AsyncMock(
        return_value=PreparedRequest(
            url="https://example.test/rpc",
            headers={},
            body="[]",
            ctx=SessionContext(cookies={"SID": "synthetic_sid"}),
        )
    )
    return client


def test_classify_model_category_covers_all_model_families() -> None:
    assert classify_model_category("gemini-4-neon") == "gemini4"
    assert classify_model_category("gemini-4-hydrogen") == "gemini4"
    assert classify_model_category("gemini-3.8-flash") == "chat_flash"
    assert classify_model_category("gemini-3.1-pro-preview") == "chat_pro"
    assert classify_model_category("gemma-4-31b-it") == "gemma"
    assert classify_model_category("gemini-nano-banana-2.1") == "image"
    assert classify_model_category("gemini-3.8-flash-tts") == "tts"
    assert classify_model_category("lyria-3.5") == "audio_video"
    assert classify_model_category("gemini-3.8-live") == "live_realtime"
    assert classify_model_category("deep-research-preview-04-2026") == "research_agent"


def test_forced_thinking_and_non_stream_suffixes_parse_and_override() -> None:
    f_stream = resolve_flags(model_id="gemini-3.8-flash-流式")
    assert f_stream.model_hint == "gemini-3.8-flash"
    assert f_stream.force_stream is True
    assert f_stream.forced_thinking_level is None

    f_low = resolve_flags(model_id="gemini-3.8-flash-流式-low")
    assert f_low.model_hint == "gemini-3.8-flash"
    assert f_low.force_stream is True
    assert f_low.forced_thinking_level == "LOW"

    f_non_stream = resolve_flags(model_id="gemini-3.8-flash-非流式")
    assert f_non_stream.model_hint == "gemini-3.8-flash"
    assert f_non_stream.fake_stream is True
    assert f_non_stream.forced_thinking_level is None

    f_high = resolve_flags(model_id="gemini-3.8-flash-非流式-high")
    assert f_high.model_hint == "gemini-3.8-flash"
    assert f_high.fake_stream is True
    assert f_high.forced_thinking_level == "HIGH"

    f_xhigh = resolve_flags(model_id="gemini-4-neon-流式-xhigh")
    assert f_xhigh.model_hint == "gemini-4-neon"
    assert f_xhigh.force_stream is True
    assert f_xhigh.forced_thinking_level == "XHIGH"

    f_legacy_xhigh = resolve_flags(model_id="gemini-4-neon-流式-extra high")
    assert f_legacy_xhigh.model_hint == "gemini-4-neon"
    assert f_legacy_xhigh.force_stream is True
    assert f_legacy_xhigh.forced_thinking_level == "XHIGH"

    # 强制思考强度必须覆盖客户端原传的 reasoning_effort
    gemini_req = openai_request_to_gemini(
        {
            "model": "gemini-3.8-flash-非流式-high",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "low",
        },
        "gemini-3.8-flash",
    )
    overridden = apply_flags_to_request(gemini_req, f_high)
    normalized = normalize_gemini_request(overridden, "gemini-3.8-flash")
    assert normalized.generation_config_overrides is not None
    assert normalized.generation_config_overrides["thinking_config"] == [
        1,
        None,
        None,
        3,
    ]


@pytest.mark.asyncio
async def test_extra_high_downgrades_to_high_when_upstream_rejects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_client = _mock_ready_client(monkeypatch)
    seen_levels: list[object] = []

    async def fake_prepare(*, model, contents, generation_config_overrides=None, **kwargs):
        tc = (generation_config_overrides or {}).get("thinking_config")
        seen_levels.append(tc)
        return PreparedRequest(
            url="https://example.test/rpc",
            headers={},
            body="[]",
            ctx=SessionContext(cookies={"SID": "synthetic_sid"}),
        )

    call_count = 0

    async def fake_generate_content(*, model, prepared):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RequestError(
                400,
                "HTTP 400: Thinking level XHIGH is not supported for this model. Please retry with other thinking level.",
            )
        return ModelOutput(candidates=[Candidate(text="ok")])

    mock_client.prepare_request = fake_prepare
    mock_client.generate_content = fake_generate_content

    flags = resolve_flags(model_id="gemini-4-neon-流式-xhigh")
    req = openai_request_to_gemini(
        {
            "model": "gemini-4-neon-流式-xhigh",
            "messages": [{"role": "user", "content": "hi"}],
        },
        "gemini-4-neon",
    )
    resp = await gemini.generate_complete("gemini-4-neon", req, mock_client, flags)
    assert resp.candidates[0].content.parts[0].text == "ok"
    assert seen_levels == [[1, None, None, 6], [1, None, None, 3]]


@pytest.mark.asyncio
async def test_model_catalog_switches_hide_pull_only_while_direct_calls_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "api_keys", frozenset())
    monkeypatch.setattr(settings, "web_password", None)
    fake_models = [
        {"id": "gemini-4-neon", "displayName": "Gemini 4 Neon"},
        {"id": "gemini-3.8-flash", "displayName": "Gemini 3.8 Flash"},
        {"id": "gemini-3.6-flash", "displayName": "Gemini 3.6 Flash"},
        {"id": "gemini-3.8-flash-tts", "displayName": "Gemini 3.8 Flash TTS"},
    ]
    monkeypatch.setattr(model_discovery, "_cached_models", fake_models)
    monkeypatch.setattr(model_discovery, "_last_fetched_at", 1e12)
    monkeypatch.setattr(model_discovery, "_is_fallback", False)

    mock_client = _mock_ready_client(monkeypatch)
    captured_models: list[str] = []
    captured_thinking: list[object] = []

    async def fake_generate_complete(model_path, req, client, flags):
        captured_models.append(model_path)
        overridden = apply_flags_to_request(req, flags)
        tc = getattr(getattr(overridden, "generationConfig", None), "thinkingConfig", None)
        captured_thinking.append(tc)
        return GeminiGenerateContentResponse(
            candidates=[
                GeminiCandidateResponse(
                    content=GeminiContentResponse(
                        role="model", parts=[GeminiPartResponse(text="ok")]
                    ),
                    finishReason="STOP",
                )
            ]
        )

    monkeypatch.setattr(gemini, "generate_complete", fake_generate_complete)
    app.dependency_overrides[get_client] = lambda: mock_client
    try:
        async with _build_client() as client:
            # 1. 默认状态：三个标准变体开启，强制思考强度全关
            default_v1 = [x["id"] for x in (await client.get("/v1/models")).json()["data"]]
            assert "gemini-3.8-flash-流式" in default_v1
            assert "gemini-3.8-flash-流式-low" not in default_v1

            # 2. 更新后台开关：关 tts 分类、关 gemini-3.6-flash、关 3.8-flash 的抗截断、
            #    开启 3.8-flash-流式-low 与 4n-假流式-high
            put_res = await client.put(
                "/pool/model-catalog",
                json={
                    "disabled_categories": ["tts"],
                    "disabled_models": ["gemini-3.6-flash"],
                    "disabled_variants": {"gemini-3.8-flash": ["抗截断"]},
                    "enabled_thinking_variants": {
                        "gemini-3.8-flash": {"流式": ["low"]},
                        "gemini-4-neon": {"假流式": ["high"]},
                    },
                },
            )
            assert put_res.status_code == 200

            v1_ids = [x["id"] for x in (await client.get("/v1/models")).json()["data"]]
            assert "gemini-3.8-flash-tts-流式" not in v1_ids
            assert "gemini-3.6-flash-流式" not in v1_ids
            assert "gemini-3.8-flash-抗截断" not in v1_ids
            assert "gemini-3.8-flash-流式" in v1_ids
            assert "gemini-3.8-flash-流式-low" in v1_ids
            assert "gemini-4-neon-假流式-high" in v1_ids

            v1beta_names = [
                x["name"] for x in (await client.get("/v1beta/models")).json()["models"]
            ]
            assert "models/gemini-3.8-flash-流式-low" in v1beta_names
            assert "models/gemini-3.6-flash-流式" not in v1beta_names

            # 3. 模型额度总览包含分类、4n 标记与开关状态
            quotas = (await client.get("/pool/model-quotas?chat_only=false")).json()
            assert quotas["categories"]
            neon_card = next(m for m in quotas["models"] if m["id"] == "gemini-4-neon")
            assert neon_card["is_4n"] is True
            assert neon_card["category"] == "gemini4"
            assert neon_card["catalog"]["thinking_enabled"]["假流式"] == ["high"]

            # 4. 已隐藏的模型与隐藏的强制思考强度变体，直接写名字依然可调用！
            for direct_model in (
                "gemini-3.6-flash-流式",
                "gemini-3.8-flash-抗截断",
                "gemini-3.8-flash-非流式-medium",
            ):
                r = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": direct_model,
                        "messages": [{"role": "user", "content": "hi"}],
                        "stream": False,
                    },
                )
                assert r.status_code == 200

            assert captured_models == [
                "gemini-3.6-flash",
                "gemini-3.8-flash",
                "gemini-3.8-flash",
            ]
            assert captured_thinking[-1] == {
                "thinkingLevel": "MEDIUM",
                "includeThoughts": True,
            }
    finally:
        from aistudio_api.infrastructure.gateway.model_defaults import (
            update_configured_model_catalog,
        )

        update_configured_model_catalog(
            {
                "disabled_categories": [],
                "disabled_models": [],
                "disabled_variants": {},
                "enabled_thinking_variants": {},
                "image_defaults": {},
                "enabled_image_variants": {},
            }
        )
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_image_models_capabilities_defaults_suffix_overrides_and_pull_switches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aistudio_api.application.enhancements import get_image_model_capabilities
    from aistudio_api.infrastructure.gateway.model_defaults import (
        update_configured_model_catalog,
    )

    # 1. 不同图片模型支持不同的画质与宽高比集合
    pro_caps = get_image_model_capabilities("gemini-3-pro-image")
    assert pro_caps["resolutions"] == ["1K", "2K", "4K"]
    assert "1:1" in pro_caps["aspect_ratios"] and "1:4" not in pro_caps["aspect_ratios"]

    flash2_caps = get_image_model_capabilities("gemini-3.1-flash-image")
    assert flash2_caps["resolutions"] == ["512", "1K", "2K", "4K"]
    assert "1:4" in flash2_caps["aspect_ratios"] and "8:1" in flash2_caps["aspect_ratios"]

    legacy_caps = get_image_model_capabilities("gemini-2.5-flash-image")
    assert legacy_caps["resolutions"] == []

    monkeypatch.setattr(settings, "api_keys", frozenset())
    monkeypatch.setattr(settings, "web_password", None)
    fake_models = [
        {"id": "gemini-3-pro-image", "displayName": "Nano Banana Pro"},
        {"id": "gemini-3.1-flash-image", "displayName": "Nano Banana 2"},
        {"id": "veo-3.1-generate-preview", "displayName": "Veo 3.1"},
        {"id": "gemini-omni-1.1-flash", "displayName": "Gemini Omni 1.1 Flash"},
        {"id": "gemini-3.8-flash", "displayName": "Gemini 3.8 Flash"},
    ]
    monkeypatch.setattr(model_discovery, "_cached_models", fake_models)
    monkeypatch.setattr(model_discovery, "_last_fetched_at", 1e12)
    monkeypatch.setattr(model_discovery, "_is_fallback", False)

    mock_client = _mock_ready_client(monkeypatch)
    captured_output_resolutions: list[object] = []

    async def fake_generate_complete(model_path, req, client, flags):
        applied = apply_flags_to_request(req, flags, model_id=model_path)
        normalized = normalize_gemini_request(applied, model_path)
        out_res = (normalized.generation_config_overrides or {}).get("output_resolution")
        captured_output_resolutions.append((model_path, out_res))
        return GeminiGenerateContentResponse(
            candidates=[
                GeminiCandidateResponse(
                    content=GeminiContentResponse(
                        role="model", parts=[GeminiPartResponse(text="ok")]
                    ),
                    finishReason="STOP",
                )
            ]
        )

    monkeypatch.setattr(gemini, "generate_complete", fake_generate_complete)
    app.dependency_overrides[get_client] = lambda: mock_client
    try:
        async with _build_client() as client:
            # 2. 图片、视频等不支持抗截断的模型不暴露 -抗截断 变体
            base_v1 = [x["id"] for x in (await client.get("/v1/models")).json()["data"]]
            assert "gemini-3-pro-image-流式" in base_v1
            assert "gemini-3-pro-image-假流式" in base_v1
            assert "gemini-3-pro-image-抗截断" not in base_v1
            assert "veo-3.1-generate-preview-抗截断" not in base_v1
            assert "gemini-omni-1.1-flash-抗截断" not in base_v1
            assert "gemini-3.8-flash-抗截断" in base_v1

            # 3. 后台设置默认宽高比 1:1 + 画质 1K，并打开 1:1-1k 与 auto-1k 客户端拉取
            put_res = await client.put(
                "/pool/model-catalog",
                json={
                    "image_defaults": {
                        "gemini-3-pro-image": {
                            "aspect_ratio": "1:1",
                            "image_size": "1K",
                        }
                    },
                    "enabled_image_variants": {
                        "gemini-3-pro-image": {"流式": ["1:1-1k", "auto-1k"]}
                    },
                },
            )
            assert put_res.status_code == 200

            v1_ids = [x["id"] for x in (await client.get("/v1/models")).json()["data"]]
            assert "gemini-3-pro-image-流式-1:1-1k" in v1_ids
            assert "gemini-3-pro-image-流式-auto-1k" in v1_ids
            assert "gemini-3-pro-image-流式-16:9-2k" not in v1_ids

            v1beta_names = [
                x["name"] for x in (await client.get("/v1beta/models")).json()["models"]
            ]
            assert "models/gemini-3-pro-image-流式-1:1-1k" in v1beta_names
            assert "models/gemini-3-pro-image-流式-auto-1k" in v1beta_names

            # 4. 直接调用默认变体 / 显式画幅画质后缀 / 未开启拉取的后缀均可生效
            for model_name in (
                "gemini-3-pro-image-流式",
                "gemini-3-pro-image-流式-1:1-1k",
                "gemini-3-pro-image-流式-auto-1k",
                "gemini-3-pro-image-流式-16:9-2k",
                "gemini-3.1-flash-image-流式-9:16-512",
            ):
                r = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": model_name,
                        "messages": [{"role": "user", "content": "draw"}],
                        "stream": False,
                    },
                )
                assert r.status_code == 200

            assert captured_output_resolutions == [
                ("gemini-3-pro-image", ["1:1", "1K"]),
                ("gemini-3-pro-image", ["1:1", "1K"]),
                ("gemini-3-pro-image", [None, "1K"]),
                ("gemini-3-pro-image", ["16:9", "2K"]),
                ("gemini-3.1-flash-image", ["9:16", "512"]),
            ]

            # 5. 控制台额度卡片包含图片模型元信息与当前默认配置
            quotas = (await client.get("/pool/model-quotas?chat_only=false")).json()
            pro_card = next(m for m in quotas["models"] if m["id"] == "gemini-3-pro-image")
            assert pro_card["is_image"] is True
            assert pro_card["supports_anti_truncation"] is False
            assert pro_card["variants"] == [
                "gemini-3-pro-image-流式",
                "gemini-3-pro-image-假流式",
            ]
            assert pro_card["catalog"]["image_default"] == {
                "aspect_ratio": "1:1",
                "image_size": "1K",
            }
            assert pro_card["catalog"]["image_variants_enabled"]["流式"] == [
                "1:1-1k",
                "auto-1k",
            ]
    finally:
        update_configured_model_catalog(
            {
                "disabled_categories": [],
                "disabled_models": [],
                "disabled_variants": {},
                "enabled_thinking_variants": {},
                "image_defaults": {},
                "enabled_image_variants": {},
            }
        )
        app.dependency_overrides.clear()
