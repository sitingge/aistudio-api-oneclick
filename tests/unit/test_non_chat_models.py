"""Unit tests for image, TTS, video, audio, and other non-chat models."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from aistudio_api.api.app import app
from aistudio_api.api.dependencies import get_client
from aistudio_api.api.response_models import (
    GeminiCandidateResponse,
    GeminiContentResponse,
    GeminiGenerateContentResponse,
    GeminiInlineDataResponse,
    GeminiPartResponse,
)
from aistudio_api.api.schemas import (
    GeminiContent,
    GeminiGenerateContentRequest,
    GeminiPart,
)
from aistudio_api.application import api_service_gemini as gemini
from aistudio_api.application.openai_compat import (
    gemini_response_to_openai,
    gemini_sse_event_to_openai_deltas,
    openai_request_to_gemini,
    resolve_model_id,
)
from aistudio_api.domain.models import Candidate, GeneratedImage, ModelOutput
from aistudio_api.infrastructure.gateway.client import AIStudioClient, PreparedRequest
from aistudio_api.infrastructure.gateway.model_defaults import resolve_model_defaults
from aistudio_api.infrastructure.gateway.session import SessionContext


def _build_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


def _mock_stream_client(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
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


def test_model_hints_and_image_defaults_include_nano_banana_and_media_families() -> (
    None
):
    for name in (
        "gemini-3.1-flash-image",
        "gemini-nano-banana-2.1",
        "gemini-3.8-flash-tts",
        "gemini-omni-1.2-flash",
        "lyria-3.5",
        "antigravity-1",
    ):
        assert resolve_model_id(name) == name

    repo_root = Path(__file__).resolve().parents[2]
    assert (
        resolve_model_defaults(
            "gemini-nano-banana-2.1", config_path=repo_root / "config.yaml"
        ).is_image_model
        is True
    )
    assert (
        resolve_model_defaults(
            "gemini-3.1-flash-image", config_path=repo_root / "defaults" / "config.yaml"
        ).is_image_model
        is True
    )

    req = openai_request_to_gemini(
        {
            "model": "gemini-nano-banana-2.1",
            "messages": [{"role": "user", "content": "draw cat"}],
        },
        "gemini-nano-banana-2.1",
    )
    assert req.generationConfig is not None
    assert req.generationConfig.responseModalities == ["TEXT", "IMAGE"]


def test_gemini_response_and_sse_preserve_image_audio_and_video_parts() -> None:
    resp = GeminiGenerateContentResponse(
        candidates=[
            GeminiCandidateResponse(
                content=GeminiContentResponse(
                    role="model",
                    parts=[
                        GeminiPartResponse(text="Here is your output:"),
                        GeminiPartResponse(
                            inlineData=GeminiInlineDataResponse(
                                mimeType="image/png", data="SU1H"
                            )
                        ),
                        GeminiPartResponse(
                            inlineData=GeminiInlineDataResponse(
                                mimeType="audio/wav", data="V0FW"
                            )
                        ),
                        GeminiPartResponse(
                            inlineData=GeminiInlineDataResponse(
                                mimeType="video/mp4", data="TVA0"
                            )
                        ),
                    ],
                ),
                finishReason="STOP",
            )
        ]
    )
    chat = gemini_response_to_openai(resp, requested_model="gemini-3.1-flash-image")
    content = chat["choices"][0]["message"]["content"]
    assert isinstance(content, str)
    assert "Here is your output:" in content
    assert "![image](data:image/png;base64,SU1H)" in content
    assert '<audio controls src="data:audio/wav;base64,V0FW"></audio>' in content
    assert '<video controls src="data:video/mp4;base64,TVA0"></video>' in content

    sse_payload = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {"inlineData": {"mimeType": "image/png", "data": "QUJD"}}
                    ],
                },
                "index": 0,
            }
        ]
    }
    delta, finish_reason = gemini_sse_event_to_openai_deltas(sse_payload)
    assert finish_reason is None
    assert "![image](data:image/png;base64,QUJD)" in str(delta.get("content", ""))


@pytest.mark.asyncio
async def test_openai_chat_completions_returns_image_and_audio_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_client = _mock_stream_client(monkeypatch)
    fake_png_b64 = "QUJDREVGRw=="
    fake_wav_b64 = "V0FWRUFVRElP"

    monkeypatch.setattr(
        gemini,
        "generate_complete",
        AsyncMock(
            return_value=GeminiGenerateContentResponse(
                candidates=[
                    GeminiCandidateResponse(
                        content=GeminiContentResponse(
                            role="model",
                            parts=[
                                GeminiPartResponse(
                                    inlineData=GeminiInlineDataResponse(
                                        mimeType="image/png", data=fake_png_b64
                                    )
                                )
                            ],
                        ),
                        finishReason="STOP",
                    )
                ]
            )
        ),
    )

    async def fake_stream_generate_content(*args, **kwargs):
        raw_png = base64.b64decode(fake_png_b64)
        yield (
            "images",
            [GeneratedImage(mime="image/png", data=raw_png, size=len(raw_png))],
        )
        yield ("finish_reason", "STOP")

    mock_client.stream_generate_content = MagicMock(
        side_effect=fake_stream_generate_content
    )
    app.dependency_overrides[get_client] = lambda: mock_client
    try:
        async with _build_client() as client:
            non_stream = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "gemini-3.1-flash-image",
                    "messages": [{"role": "user", "content": "draw a cat"}],
                    "stream": False,
                },
            )
            assert non_stream.status_code == 200
            non_stream_text = non_stream.json()["choices"][0]["message"]["content"]
            assert f"![image](data:image/png;base64,{fake_png_b64})" in non_stream_text
            assert "上游这次没有返回内容" not in non_stream_text

            fake_stream = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "gemini-3.1-flash-image-假流式",
                    "messages": [{"role": "user", "content": "draw a cat"}],
                    "stream": True,
                },
            )
            assert fake_stream.status_code == 200
            assert f"data:image/png;base64,{fake_png_b64}" in fake_stream.text
            assert "上游这次没有返回内容" not in fake_stream.text

            real_stream = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "gemini-3.1-flash-image-流式",
                    "messages": [{"role": "user", "content": "draw a cat"}],
                    "stream": True,
                },
            )
            assert real_stream.status_code == 200
            assert f"data:image/png;base64,{fake_png_b64}" in real_stream.text
            assert "上游这次没有返回内容" not in real_stream.text

            monkeypatch.setattr(
                gemini,
                "generate_complete",
                AsyncMock(
                    return_value=GeminiGenerateContentResponse(
                        candidates=[
                            GeminiCandidateResponse(
                                content=GeminiContentResponse(
                                    role="model",
                                    parts=[
                                        GeminiPartResponse(
                                            inlineData=GeminiInlineDataResponse(
                                                mimeType="audio/wav", data=fake_wav_b64
                                            )
                                        )
                                    ],
                                ),
                                finishReason="STOP",
                            )
                        ]
                    )
                ),
            )
            tts_resp = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "gemini-3.8-flash-tts",
                    "messages": [{"role": "user", "content": "say hi"}],
                    "stream": False,
                },
            )
            assert tts_resp.status_code == 200
            assert (
                f'<audio controls src="data:audio/wav;base64,{fake_wav_b64}"></audio>'
                in tts_resp.json()["choices"][0]["message"]["content"]
            )
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_openai_images_generations_keeps_nano_banana_and_sets_modalities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_client = _mock_stream_client(monkeypatch)
    captured: dict[str, object] = {}

    async def fake_generate_complete(model_path, req, client):
        captured["model_path"] = model_path
        captured["req"] = req
        return GeminiGenerateContentResponse(
            candidates=[
                GeminiCandidateResponse(
                    content=GeminiContentResponse(
                        role="model",
                        parts=[
                            GeminiPartResponse(
                                inlineData=GeminiInlineDataResponse(
                                    mimeType="image/png", data="UE5H"
                                )
                            )
                        ],
                    ),
                    finishReason="STOP",
                )
            ]
        )

    monkeypatch.setattr(gemini, "_do_generate_content", fake_generate_complete)
    app.dependency_overrides[get_client] = lambda: mock_client
    try:
        async with _build_client() as client:
            resp = await client.post(
                "/v1/images/generations",
                json={"model": "gemini-nano-banana-2.1", "prompt": "a blue banana"},
            )
            assert resp.status_code == 200
            assert resp.json()["data"][0]["b64_json"] == "UE5H"
            assert captured["model_path"] == "gemini-nano-banana-2.1"
            req = captured["req"]
            assert isinstance(req, GeminiGenerateContentRequest)
            assert req.generationConfig is not None
            assert req.generationConfig.responseModalities == ["TEXT", "IMAGE"]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_openai_chat_completions_rejects_decision_and_embedding_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_client = _mock_stream_client(monkeypatch)
    app.dependency_overrides[get_client] = lambda: mock_client
    try:
        async with _build_client() as client:
            dec = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "gemini-decision-1",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert dec.status_code == 400
            assert "/v1beta/decisions" in dec.json()["error"]["message"]

            emb = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "gemini-embedding-001",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert emb.status_code == 400
            assert "嵌入模型" in emb.json()["error"]["message"]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_gemini_streaming_recovery_preserves_inline_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gemini, "_effective_ordinary_max_attempts", lambda: 2)
    mock_client = _mock_stream_client(monkeypatch)

    async def fake_stream_generate_content(*args, **kwargs):
        yield ("finish_reason", "SAFETY")

    mock_client.stream_generate_content = MagicMock(
        side_effect=fake_stream_generate_content
    )
    raw_img = b"RECOVERED"
    mock_client.generate_content = AsyncMock(
        return_value=ModelOutput(
            candidates=[
                Candidate(
                    images=[
                        GeneratedImage(
                            mime="image/png",
                            data=raw_img,
                            size=len(raw_img),
                        )
                    ],
                    finish_reason=1,
                )
            ]
        )
    )

    req = GeminiGenerateContentRequest(
        contents=[GeminiContent(role="user", parts=[GeminiPart(text="draw")])]
    )
    resp = gemini._build_gemini_streaming_response(
        client=mock_client,
        req=req,
        model_path="gemini-3.1-flash-image",
    )
    chunks = [chunk async for chunk in resp.body_iterator]
    joined = "".join(str(c) for c in chunks)
    expected_b64 = base64.b64encode(raw_img).decode("ascii")
    assert expected_b64 in joined
    assert gemini.EMPTY_RESPONSE_FALLBACK_TEXT not in joined
    assert (
        json.loads(chunks[0].removeprefix("data: ").strip())["candidates"][0][
            "content"
        ]["parts"][0]["inlineData"]["mimeType"]
        == "image/png"
    )


@pytest.mark.asyncio
async def test_client_model_endpoints_exclude_base_names_and_keep_three_variants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aistudio_api.config import settings

    monkeypatch.setattr(settings, "api_keys", frozenset())
    async with _build_client() as client:
        v1 = await client.get("/v1/models")
        assert v1.status_code == 200
        v1_ids = [item["id"] for item in v1.json()["data"]]
        assert v1_ids
        assert all(mid.endswith(("-流式", "-假流式", "-抗截断")) for mid in v1_ids)

        v1beta = await client.get("/v1beta/models")
        assert v1beta.status_code == 200
        v1beta_names = [item["name"] for item in v1beta.json()["models"]]
        assert v1beta_names
        assert all(
            name.endswith(("-流式", "-假流式", "-抗截断")) for name in v1beta_names
        )
