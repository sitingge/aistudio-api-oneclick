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


def test_list_models_parses_thinking_levels_and_excludes_live_off_code() -> None:
    """ListModels item[71] 精准解码 minimal(4)/low(1)/medium(2)/high(3)/xhigh(5)，绝不把 Live 的 6(off) 误判为 xhigh。"""
    from aistudio_api.infrastructure.gateway.model_discovery import (
        ModelDiscoveryService,
    )

    def _row(mid: str, caps: list[int], default_lvl: int | None, levels: list[int]) -> list[object]:
        r: list[object] = [None] * 85
        r[0] = f"models/{mid}"
        r[3] = mid
        r[7] = ["generateContent"]
        r[64] = caps
        if default_lvl is not None or levels:
            t_cfg: list[object] = [None] * 7
            t_cfg[5] = default_lvl
            t_cfg[6] = levels
            r[71] = t_cfg
        return r

    raw_rows = [
        _row("gemini-4-neon", [1, 25, 52], 3, [1, 2, 3, 5]),
        _row("gemini-helium", [1, 25, 52], 3, [4, 1, 2, 3, 5]),
        _row("gemini-4-carbon", [1, 25, 52], 2, [1, 2, 3]),
        _row("gemini-3.6-flash", [1, 25, 52], 2, [4, 1, 2, 3]),
        _row("gemini-3.8-flash", [1, 25, 52], 2, [1, 2, 3]),
        _row("gemma-4-31b-it", [1, 25, 52], 3, [4, 3]),
        _row("gemini-live-1", [25, 26, 52], 4, [6, 4, 1, 2, 3]),
        _row("gemini-omni-1.2-flash", [1, 20, 25], None, []),
        _row("gemini-3.8-flash-tts", [37], None, []),
    ]

    svc = ModelDiscoveryService()
    parsed = svc._parse_raw_models([raw_rows])
    by_id = {m["id"]: m for m in parsed}

    assert by_id["gemini-4-neon"]["supportedThinkingLevels"] == ["low", "medium", "high", "xhigh"]
    assert by_id["gemini-4-neon"]["defaultThinkingLevelName"] == "high"
    assert by_id["gemini-helium"]["supportedThinkingLevels"] == ["minimal", "low", "medium", "high", "xhigh"]
    assert by_id["gemini-4-carbon"]["supportedThinkingLevels"] == ["low", "medium", "high"]
    assert "xhigh" not in by_id["gemini-4-carbon"]["supportedThinkingLevels"]
    assert by_id["gemini-3.6-flash"]["supportedThinkingLevels"] == ["minimal", "low", "medium", "high"]
    assert by_id["gemini-3.8-flash"]["supportedThinkingLevels"] == ["low", "medium", "high"]
    assert by_id["gemma-4-31b-it"]["supportedThinkingLevels"] == ["minimal", "high"]
    # Live 模型的 6 是关闭/off，绝不能映射成 xhigh
    assert by_id["gemini-live-1"]["supportedThinkingLevels"] == ["minimal", "low", "medium", "high"]
    assert "xhigh" not in by_id["gemini-live-1"]["supportedThinkingLevels"]
    # 明确无 capability 52 的模型不暴露任何思考档位
    assert by_id["gemini-omni-1.2-flash"]["supportedThinkingLevels"] == []
    assert by_id["gemini-3.8-flash-tts"]["supportedThinkingLevels"] == []


def test_minimal_suffix_parses_and_encodes_wire_level_4() -> None:
    """-minimal 后缀可正确解析并在支持模型上编码为 wire level 4，同时 Gemini 4 仍禁止 minimal。"""
    f_min = resolve_flags(model_id="gemini-3.6-flash-流式-minimal")
    assert f_min.model_hint == "gemini-3.6-flash"
    assert f_min.force_stream is True
    assert f_min.forced_thinking_level == "MINIMAL"

    req = openai_request_to_gemini(
        {
            "model": "gemini-3.6-flash-流式-minimal",
            "messages": [{"role": "user", "content": "hi"}],
        },
        "gemini-3.6-flash",
    )
    overridden = apply_flags_to_request(req, f_min)
    norm = normalize_gemini_request(overridden, "gemini-3.6-flash")
    assert norm.generation_config_overrides is not None
    assert norm.generation_config_overrides["thinking_config"] == [1, None, None, 4]

    # gemini-helium 支持 minimal
    norm_he = normalize_gemini_request(overridden, "gemini-helium")
    assert norm_he.generation_config_overrides is not None
    assert norm_he.generation_config_overrides["thinking_config"] == [1, None, None, 4]

    # gemini-4-neon 不支持 minimal
    with pytest.raises(ValueError, match="minimal"):
        normalize_gemini_request(overridden, "gemini-4-neon")


@pytest.mark.asyncio
async def test_per_model_thinking_pull_filters_unsupported_and_zero_extra_upstream_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按上游 ListModels 元数据精准过滤思考档位拉取，且刷新模型额度/缓存接口零额外上游请求。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        update_configured_model_catalog,
    )

    monkeypatch.setattr(settings, "api_keys", frozenset())
    monkeypatch.setattr(settings, "web_password", None)

    fake_models = [
        {
            "id": "gemini-4-neon",
            "displayName": "Gemini 4 Neon",
            "capabilityCodes": [1, 25, 52],
            "defaultThinkingLevel": 3,
            "defaultThinkingLevelName": "high",
            "thinkingLevels": [1, 2, 3, 5],
            "supportedThinkingLevels": ["low", "medium", "high", "xhigh"],
            "thinkingLevelMetadataKnown": True,
        },
        {
            "id": "gemini-3.6-flash",
            "displayName": "Gemini 3.6 Flash",
            "capabilityCodes": [1, 25, 52],
            "defaultThinkingLevel": 2,
            "defaultThinkingLevelName": "medium",
            "thinkingLevels": [4, 1, 2, 3],
            "supportedThinkingLevels": ["minimal", "low", "medium", "high"],
            "thinkingLevelMetadataKnown": True,
        },
        {
            "id": "gemini-4-carbon",
            "displayName": "Gemini 4 Carbon",
            "capabilityCodes": [1, 25, 52],
            "defaultThinkingLevel": 2,
            "defaultThinkingLevelName": "medium",
            "thinkingLevels": [1, 2, 3],
            "supportedThinkingLevels": ["low", "medium", "high"],
            "thinkingLevelMetadataKnown": True,
        },
        {
            "id": "gemma-4-31b-it",
            "displayName": "Gemma 4 31B IT",
            "capabilityCodes": [1, 25, 52],
            "defaultThinkingLevel": 3,
            "defaultThinkingLevelName": "high",
            "thinkingLevels": [4, 3],
            "supportedThinkingLevels": ["minimal", "high"],
            "thinkingLevelMetadataKnown": True,
        },
        {
            "id": "gemini-omni-1.2-flash",
            "displayName": "Gemini Omni 1.2 Flash",
            "capabilityCodes": [1, 20, 25],
            "defaultThinkingLevel": None,
            "defaultThinkingLevelName": None,
            "thinkingLevels": [],
            "supportedThinkingLevels": [],
            "thinkingLevelMetadataKnown": True,
        },
    ]
    monkeypatch.setattr(model_discovery, "_cached_models", fake_models)
    monkeypatch.setattr(model_discovery, "_last_fetched_at", 1e12)
    monkeypatch.setattr(model_discovery, "_is_fallback", False)

    fetch_spy = AsyncMock(side_effect=AssertionError("不应触发任何额外上游 ListModels 请求"))
    monkeypatch.setattr(model_discovery, "_fetch_via_http", fetch_spy)

    try:
        async with _build_client() as client:
            # 1. 写入包含合法与非法档位的配置：minimal 应保留，不支持的 xhigh/minimal/low 应在拉取时自动过滤
            put_res = await client.put(
                "/pool/model-catalog",
                json={
                    "enabled_thinking_variants": {
                        "gemini-4-neon": {"流式": ["minimal", "xhigh"]},
                        "gemini-3.6-flash": {"流式": ["minimal", "xhigh"]},
                        "gemini-4-carbon": {"流式": ["high", "xhigh"]},
                        "gemma-4-31b-it": {"流式": ["minimal", "low", "high"]},
                        "gemini-omni-1.2-flash": {"流式": ["low", "high"]},
                    }
                },
            )
            assert put_res.status_code == 200
            saved = put_res.json()["model_catalog"]["enabled_thinking_variants"]
            assert "minimal" in saved["gemini-3.6-flash"]["流式"]

            v1_ids = [x["id"] for x in (await client.get("/v1/models")).json()["data"]]
            # 支持的档位暴露
            assert "gemini-4-neon-流式-xhigh" in v1_ids
            assert "gemini-3.6-flash-流式-minimal" in v1_ids
            assert "gemini-4-carbon-流式-high" in v1_ids
            assert "gemma-4-31b-it-流式-minimal" in v1_ids
            assert "gemma-4-31b-it-流式-high" in v1_ids
            # 不支持的档位绝不暴露
            assert "gemini-4-neon-流式-minimal" not in v1_ids
            assert "gemini-3.6-flash-流式-xhigh" not in v1_ids
            assert "gemini-4-carbon-流式-xhigh" not in v1_ids
            assert "gemma-4-31b-it-流式-low" not in v1_ids
            assert "gemini-omni-1.2-flash-流式-low" not in v1_ids

            # 2. /pool/model-quotas 与 /pool/models/live?refresh=false 均返回精确思考档位且零上游请求
            quotas = (await client.get("/pool/model-quotas?chat_only=false")).json()
            q_by_id = {m["id"]: m for m in quotas["models"]}
            assert q_by_id["gemini-4-neon"]["thinking_levels"] == ["low", "medium", "high", "xhigh"]
            assert q_by_id["gemini-4-neon"]["default_thinking_level"] == "high"
            assert q_by_id["gemini-3.6-flash"]["thinking_levels"] == ["minimal", "low", "medium", "high"]
            assert q_by_id["gemini-4-carbon"]["thinking_levels"] == ["low", "medium", "high"]
            assert q_by_id["gemma-4-31b-it"]["thinking_levels"] == ["minimal", "high"]
            assert q_by_id["gemini-omni-1.2-flash"]["thinking_levels"] == []

            live_cached = (await client.post("/pool/models/live?probe=false&refresh=false")).json()
            assert live_cached["source"] == "cache"
            l_by_id = {m["id"]: m for m in live_cached["models"]}
            assert l_by_id["gemini-3.6-flash"]["thinking_levels"] == ["minimal", "low", "medium", "high"]
            assert fetch_spy.call_count == 0

            # 3. 运行期被动观察到上游 400 拒绝某档位后，/v1/models 自动剔除该档位（仍零探活请求）
            model_discovery.record_unsupported_thinking_level("gemini-4-neon", "xhigh")
            v1_after_reject = [x["id"] for x in (await client.get("/v1/models")).json()["data"]]
            assert "gemini-4-neon-流式-xhigh" not in v1_after_reject
            assert fetch_spy.call_count == 0
    finally:
        model_discovery.clear_rejected_thinking_levels()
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


@pytest.mark.asyncio
async def test_minimal_rejected_by_upstream_passively_learns_and_adjusts_to_low(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非 Gemini 4 模型若上游 400 拒绝 MINIMAL，被动记录不支持并自动调整到 LOW 重试成功。"""
    mock_client = _mock_ready_client(monkeypatch)
    seen_levels: list[object] = []

    async def fake_prepare(*, model, contents, generation_config_overrides=None, **kwargs):
        seen_levels.append((generation_config_overrides or {}).get("thinking_config"))
        return PreparedRequest(
            url="https://example.test/rpc",
            headers={},
            body="[]",
            ctx=SessionContext(cookies={"SID": "synthetic_sid"}),
        )

    calls = 0

    async def fake_generate(*, model, prepared):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RequestError(
                400,
                "HTTP 400: Thinking level MINIMAL is not supported for this model.",
            )
        return ModelOutput(candidates=[Candidate(text="recovered")])

    mock_client.prepare_request = fake_prepare
    mock_client.generate_content = fake_generate

    flags = resolve_flags(model_id="gemini-3.8-flash-流式-minimal")
    req = openai_request_to_gemini(
        {
            "model": "gemini-3.8-flash-流式-minimal",
            "messages": [{"role": "user", "content": "hi"}],
        },
        "gemini-3.8-flash",
    )
    resp = await gemini.generate_complete("gemini-3.8-flash", req, mock_client, flags)
    assert resp.candidates[0].content.parts[0].text == "recovered"
    assert seen_levels == [[1, None, None, 4], [1, None, None, 1]]
    assert "minimal" in model_discovery.get_rejected_thinking_levels("gemini-3.8-flash")


def test_image_models_and_position_aware_six_thinking_levels() -> None:
    """绘图模型支持上游声明的思考档位变体，且 ListModels 中 6 的位置语义（前导 off vs 末尾 xhigh）精准区分。"""
    from aistudio_api.infrastructure.gateway.model_discovery import (
        decode_list_models_thinking_levels,
    )

    assert decode_list_models_thinking_levels([6, 4, 1, 2, 3]) == [
        "minimal",
        "low",
        "medium",
        "high",
    ]
    assert decode_list_models_thinking_levels([1, 2, 3, 6]) == [
        "low",
        "medium",
        "high",
        "xhigh",
    ]

    models = [
        {
            "id": "gemini-nano-banana-3",
            "displayName": "Nano Banana 3",
            "supportedThinkingLevels": ["minimal", "medium", "high"],
            "defaultThinkingLevelName": "medium",
            "thinkingLevelMetadataKnown": True,
        },
        {
            "id": "gemini-3.1-flash-image",
            "displayName": "Nano Banana 2",
            "supportedThinkingLevels": ["minimal", "high"],
            "defaultThinkingLevelName": "minimal",
            "thinkingLevelMetadataKnown": True,
        },
        {
            "id": "gemini-3-pro-image",
            "displayName": "Nano Banana Pro",
            "supportedThinkingLevels": [],
            "thinkingLevelMetadataKnown": True,
        },
    ]
    variants = build_model_variants(
        models,
        prefix_models=False,
        chat_only=False,
        catalog_policy={
            "enabled_image_variants": {"gemini-nano-banana-3": {"流式": ["16:9-2K"]}},
            "enabled_thinking_variants": {
                "gemini-nano-banana-3": {"流式": ["minimal", "low", "medium", "high", "xhigh"]},
                "gemini-3.1-flash-image": {"流式": ["minimal", "medium", "high"]},
                "gemini-3-pro-image": {"流式": ["minimal", "high"]},
            },
        },
    )
    ids = [str(v["id"]) for v in variants]
    assert "gemini-nano-banana-3-流式-16:9-2k" in ids
    assert "gemini-nano-banana-3-流式-minimal" in ids
    assert "gemini-nano-banana-3-流式-medium" in ids
    assert "gemini-nano-banana-3-流式-high" in ids
    assert "gemini-nano-banana-3-流式-low" not in ids
    assert "gemini-nano-banana-3-流式-xhigh" not in ids
    assert "gemini-3.1-flash-image-流式-minimal" in ids
    assert "gemini-3.1-flash-image-流式-high" in ids
    assert "gemini-3.1-flash-image-流式-medium" not in ids
    assert "gemini-3-pro-image-流式-minimal" not in ids
    assert "gemini-3-pro-image-流式-high" not in ids

    flags_combo = resolve_flags(model_id="gemini-nano-banana-3-流式-16:9-2k-high")
    assert flags_combo.model_hint == "gemini-nano-banana-3"
    assert flags_combo.forced_thinking_level == "HIGH"
    assert flags_combo.image_aspect_ratio == "16:9"
    assert flags_combo.image_size == "2K"
    req_img = openai_request_to_gemini(
        {
            "model": "gemini-nano-banana-3-流式-16:9-2k-high",
            "messages": [{"role": "user", "content": "draw a cat"}],
        },
        "gemini-nano-banana-3",
    )
    overridden_img = apply_flags_to_request(req_img, flags_combo, model_id="gemini-nano-banana-3")
    norm_img = normalize_gemini_request(overridden_img, "gemini-nano-banana-3")
    assert norm_img.generation_config_overrides is not None
    assert norm_img.generation_config_overrides["thinking_config"] == [1, None, None, 3]


def test_gemini_4_carbon_auto_uses_upstream_default_and_respects_explicit_override() -> None:
    """gemini-4-carbon（4c）不传思考档位时保持上游默认（不强制注入 HIGH），显式传 low/high 或后缀时按指定生效。"""
    req_auto = openai_request_to_gemini(
        {
            "model": "gemini-4-carbon-流式",
            "messages": [{"role": "user", "content": "hi"}],
        },
        "gemini-4-carbon",
    )
    norm_auto = normalize_gemini_request(req_auto, "gemini-4-carbon")
    overrides_auto = norm_auto.generation_config_overrides or {}
    assert "thinking_config" not in overrides_auto

    req_low = openai_request_to_gemini(
        {
            "model": "gemini-4-carbon-流式",
            "reasoning_effort": "low",
            "messages": [{"role": "user", "content": "hi"}],
        },
        "gemini-4-carbon",
    )
    norm_low = normalize_gemini_request(req_low, "gemini-4-carbon")
    assert norm_low.generation_config_overrides is not None
    assert norm_low.generation_config_overrides["thinking_config"] == [1, None, None, 1]

    flags_high = resolve_flags(model_id="gemini-4-carbon-high")
    req_high = apply_flags_to_request(
        openai_request_to_gemini(
            {
                "model": "gemini-4-carbon-high",
                "messages": [{"role": "user", "content": "hi"}],
            },
            "gemini-4-carbon",
        ),
        flags_high,
        model_id="gemini-4-carbon",
    )
    norm_high = normalize_gemini_request(req_high, "gemini-4-carbon")
    assert norm_high.generation_config_overrides is not None
    assert norm_high.generation_config_overrides["thinking_config"] == [1, None, None, 3]

    levels, def_lvl, _ = model_discovery.get_supported_thinking_levels(
        "gemini-4-carbon",
        model_info={
            "id": "gemini-4-carbon",
            "defaultThinkingLevel": 2,
            "defaultThinkingLevelName": "medium",
            "supportedThinkingLevels": ["low", "medium", "high"],
            "thinkingLevelMetadataKnown": True,
        },
    )
    assert levels == ["low", "medium", "high"]
    assert def_lvl == "medium"



