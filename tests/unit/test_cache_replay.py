"""断连后台续收与一次性缓存回放（cache_replay）单元测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.responses import StreamingResponse

from aistudio_api.api.app import app
from aistudio_api.api.dependencies import get_client, require_api_key, require_web_auth
from aistudio_api.api.response_models import (
    GeminiCandidateResponse,
    GeminiContentResponse,
    GeminiGenerateContentResponse,
    GeminiPartResponse,
)
from aistudio_api.api.schemas import GeminiGenerateContentRequest
from aistudio_api.application.cache_replay import (
    CompleteReplayHub,
    StreamReplayHub,
    build_replay_key,
    complete_replay_hub,
    stream_replay_hub,
)
from aistudio_api.infrastructure.gateway.model_defaults import (
    get_configured_cache_replay_settings,
    invalidate_config_cache,
    validate_config_sections,
)


def _http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


def _sample_gemini_response(
    text: str = "这是后台续收完成的完整回复",
) -> GeminiGenerateContentResponse:
    return GeminiGenerateContentResponse(
        candidates=[
            GeminiCandidateResponse(
                content=GeminiContentResponse(
                    role="model", parts=[GeminiPartResponse(text=text)]
                ),
                finishReason="STOP",
                index=0,
            )
        ],
        modelVersion="gemini-3-flash",
    )


def _sample_gemini_req(text: str = "你好") -> GeminiGenerateContentRequest:
    return GeminiGenerateContentRequest(
        contents=[{"role": "user", "parts": [{"text": text}]}],
    )


@pytest.fixture(autouse=True)
def _clean_replay_hubs():
    stream_replay_hub.clear_all()
    complete_replay_hub.clear_all()
    yield
    stream_replay_hub.clear_all()
    complete_replay_hub.clear_all()


def test_cache_replay_default_and_validation() -> None:
    cfg = get_configured_cache_replay_settings()
    assert cfg["enabled"] is False
    assert cfg["ttl_seconds"] == 600
    assert cfg["max_entries"] == 20

    # 合法配置通过校验
    validate_config_sections(
        {
            "enhancements": {
                "cache_replay": {
                    "enabled": True,
                    "ttl_seconds": 300,
                    "max_entries": 15,
                }
            }
        }
    )

    # 非法值被拦截
    with pytest.raises(ValueError, match=r"cache_replay\.enabled"):
        validate_config_sections({"enhancements": {"cache_replay": {"enabled": "yes"}}})
    with pytest.raises(ValueError, match=r"cache_replay\.ttl_seconds"):
        validate_config_sections({"enhancements": {"cache_replay": {"ttl_seconds": 5}}})
    with pytest.raises(ValueError, match=r"cache_replay\.max_entries"):
        validate_config_sections({"enhancements": {"cache_replay": {"max_entries": 0}}})


@pytest.mark.asyncio
async def test_pool_enhancements_api_toggles_cache_replay_and_clears_when_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "enhancements:\n  auto_retry:\n    enabled: false\n", encoding="utf-8"
    )

    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.model_defaults._resolve_config_path",
        lambda _p=None: cfg_file,
    )
    monkeypatch.setattr(
        "aistudio_api.api.routes_system._resolve_config_path",
        lambda _p=None: cfg_file,
    )
    invalidate_config_cache()

    app.dependency_overrides[require_web_auth] = lambda: None
    try:
        async with _http_client() as client:
            res = await client.put(
                "/pool/enhancements",
                json={
                    "cache_replay": {
                        "enabled": True,
                        "ttl_seconds": 180,
                        "max_entries": 12,
                    }
                },
            )
            assert res.status_code == 200
            body = res.json()
            assert body["ok"] is True
            assert body["enhancements"]["cache_replay"] == {
                "enabled": True,
                "ttl_seconds": 180,
                "max_entries": 12,
            }
            assert get_configured_cache_replay_settings() == {
                "enabled": True,
                "ttl_seconds": 180,
                "max_entries": 12,
            }

            # 塞入一条已完成缓存，关闭开关后应被清理
            async def _factory() -> StreamingResponse:
                async def _gen():
                    yield 'data: {"candidates":[{"content":{"parts":[{"text":"ok"}]}}]}\n\n'

                return StreamingResponse(_gen(), media_type="text/event-stream")

            resp, _ = await stream_replay_hub.attach_or_start(
                key="seed_key", model_id="gemini-3-flash", upstream_factory=_factory
            )
            await resp.body_iterator.aclose()
            await asyncio.sleep(0.05)
            assert stream_replay_hub.stats()["ready"] == 1

            res_off = await client.put(
                "/pool/enhancements",
                json={"cache_replay": {"enabled": False}},
            )
            assert res_off.status_code == 200
            assert res_off.json()["cache_replay_stats"]["ready"] == 0
    finally:
        app.dependency_overrides.pop(require_web_auth, None)
        invalidate_config_cache()


@pytest.mark.asyncio
async def test_stream_replay_disconnect_continues_in_background_and_consumes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "aistudio_api.application.cache_replay.is_cache_replay_enabled", lambda: True
    )
    hub = StreamReplayHub()
    calls = 0
    release_rest = asyncio.Event()

    async def upstream_factory() -> StreamingResponse:
        nonlocal calls
        calls += 1
        call_no = calls

        async def _gen():
            yield f'data: {{"candidates":[{{"content":{{"parts":[{{"text":"part1-{call_no}"}}]}}}}]}}\n\n'
            await release_rest.wait()
            yield f'data: {{"candidates":[{{"content":{{"parts":[{{"text":"part2-{call_no}"}}]}}}}]}}\n\n'
            yield f'data: {{"candidates":[{{"content":{{"parts":[{{"text":"part3-{call_no}"}}]}}}}]}}\n\n'

        return StreamingResponse(_gen(), media_type="text/event-stream")

    key = build_replay_key(
        channel="openai_stream",
        model_id="gemini-3-flash",
        gemini_req=_sample_gemini_req("讲个故事"),
    )

    # 第 1 次：客户端只读了第 1 片就断开（模拟手机切后台）
    resp1, hit1 = await hub.attach_or_start(
        key=key, model_id="gemini-3-flash", upstream_factory=upstream_factory
    )
    assert hit1 is False
    assert resp1.headers["X-Cache-Replay"] == "miss"

    it1 = resp1.body_iterator
    first_chunk = await it1.__anext__()
    assert b"part1-1" in first_chunk
    await it1.aclose()

    # 上游后台继续跑完
    release_rest.set()
    await asyncio.sleep(0.05)
    assert hub.stats() == {"active": 0, "ready": 1}

    # 第 2 次：同请求重连 -> 命中缓存回放，不再次调用上游
    resp2, hit2 = await hub.attach_or_start(
        key=key, model_id="gemini-3-flash", upstream_factory=upstream_factory
    )
    assert hit2 is True
    assert resp2.headers["X-Cache-Replay"] == "hit"
    chunks2 = [c async for c in resp2.body_iterator]
    joined2 = b"".join(chunks2).decode("utf-8")
    assert "part1-1" in joined2 and "part2-1" in joined2 and "part3-1" in joined2
    assert calls == 1
    assert hub.stats() == {"active": 0, "ready": 0}

    # 第 3 次：用户再次发同一请求（酒馆 Swipe 重 Roll）-> 必须重新调用上游，不能复用旧回复
    resp3, hit3 = await hub.attach_or_start(
        key=key, model_id="gemini-3-flash", upstream_factory=upstream_factory
    )
    assert hit3 is False
    assert resp3.headers["X-Cache-Replay"] == "miss"
    chunks3 = [c async for c in resp3.body_iterator]
    joined3 = b"".join(chunks3).decode("utf-8")
    assert "part1-2" in joined3 and "part3-2" in joined3
    assert calls == 2


@pytest.mark.asyncio
async def test_stream_replay_attaches_live_while_background_still_streaming() -> None:
    hub = StreamReplayHub()
    calls = 0
    release_second = asyncio.Event()

    async def upstream_factory() -> StreamingResponse:
        nonlocal calls
        calls += 1

        async def _gen():
            yield 'data: {"candidates":[{"content":{"parts":[{"text":"alpha"}]}}]}\n\n'
            await release_second.wait()
            yield 'data: {"candidates":[{"content":{"parts":[{"text":"beta"}]}}]}\n\n'

        return StreamingResponse(_gen(), media_type="text/event-stream")

    key = "live-attach-key"
    resp1, hit1 = await hub.attach_or_start(
        key=key, model_id="gemini-3-flash", upstream_factory=upstream_factory
    )
    assert hit1 is False
    first = await resp1.body_iterator.__anext__()
    assert b"alpha" in first
    await resp1.body_iterator.aclose()

    assert hub.stats() == {"active": 1, "ready": 0}

    # 客户端立即重连，此时后台还没结束，应命中并先回放 alpha 再接实时 beta
    resp2, hit2 = await hub.attach_or_start(
        key=key, model_id="gemini-3-flash", upstream_factory=upstream_factory
    )
    assert hit2 is True
    got: list[bytes] = []

    async def _consume():
        async for chunk in resp2.body_iterator:
            got.append(chunk)

    consumer_task = asyncio.create_task(_consume())
    await asyncio.sleep(0.03)
    assert len(got) == 1 and b"alpha" in got[0]

    release_second.set()
    await consumer_task
    assert len(got) == 2 and b"beta" in got[1]
    assert calls == 1
    assert hub.stats() == {"active": 0, "ready": 0}


@pytest.mark.asyncio
async def test_stream_replay_never_caches_sse_error_frames() -> None:
    hub = StreamReplayHub()
    calls = 0

    async def upstream_factory() -> StreamingResponse:
        nonlocal calls
        calls += 1
        current = calls

        async def _gen():
            if current == 1:
                yield 'data: {"error":{"code":502,"message":"upstream failed"}}\n\n'
            else:
                yield 'data: {"candidates":[{"content":{"parts":[{"text":"ok"}]}}]}\n\n'

        return StreamingResponse(_gen(), media_type="text/event-stream")

    resp1, _ = await hub.attach_or_start(
        key="err-key", model_id="gemini-3-flash", upstream_factory=upstream_factory
    )
    await resp1.body_iterator.aclose()
    await asyncio.sleep(0.05)
    assert hub.stats() == {"active": 0, "ready": 0}

    resp2, hit2 = await hub.attach_or_start(
        key="err-key", model_id="gemini-3-flash", upstream_factory=upstream_factory
    )
    assert hit2 is False
    chunks2 = [c async for c in resp2.body_iterator]
    assert b"ok" in b"".join(chunks2)
    assert calls == 2


@pytest.mark.asyncio
async def test_complete_replay_hub_disconnect_preserves_bg_task_and_replays_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "aistudio_api.application.cache_replay.is_cache_replay_enabled", lambda: True
    )
    hub = CompleteReplayHub()
    calls = 0
    release = asyncio.Event()

    async def producer() -> str:
        nonlocal calls
        calls += 1
        await release.wait()
        return f"answer-{calls}"

    class _FakeDisconnectedRequest:
        async def is_disconnected(self) -> bool:
            return True

    entry1, hit1 = hub.attach_or_start(
        key="complete-key", model_id="gemini-3-flash", producer=producer
    )
    assert hit1 is False

    # 第 1 次客户端断连 -> 退出等待，但后台任务继续跑
    with pytest.raises(asyncio.CancelledError):
        await hub.await_for_client(
            entry1,
            request=_FakeDisconnectedRequest(),  # type: ignore[arg-type]
            poll_interval=0.01,
        )
    assert not entry1.bg_task.cancelled()

    # 后台完成
    release.set()
    await asyncio.sleep(0.03)
    assert hub.stats() == {"active": 0, "ready": 1}

    # 第 2 次重连 -> 直接拿到缓存结果，上游仍只调用 1 次
    entry2, hit2 = hub.attach_or_start(
        key="complete-key", model_id="gemini-3-flash", producer=producer
    )
    assert hit2 is True
    assert await hub.await_for_client(entry2, request=None) == "answer-1"
    assert calls == 1
    assert hub.stats() == {"active": 0, "ready": 0}

    # 第 3 次重 Roll -> 不再命中缓存，重新调用上游
    entry3, hit3 = hub.attach_or_start(
        key="complete-key", model_id="gemini-3-flash", producer=producer
    )
    assert hit3 is False
    assert await hub.await_for_client(entry3, request=None) == "answer-2"
    assert calls == 2


@pytest.mark.asyncio
async def test_openai_and_gemini_routes_respect_cache_replay_toggle() -> None:
    """端到端检查 OpenAI 与 Gemini 路由在开关关闭/开启时的行为。"""
    app.dependency_overrides[require_api_key] = lambda: None
    app.dependency_overrides[get_client] = lambda: object()

    payload = {
        "model": "gemini-3-flash",
        "messages": [{"role": "user", "content": "测试回放"}],
        "stream": False,
    }
    try:
        async with _http_client() as client:
            # 1) 开关关闭（默认）：不附带 X-Cache-Replay 头
            with (
                patch(
                    "aistudio_api.infrastructure.gateway.model_defaults.get_configured_cache_replay_settings",
                    return_value={
                        "enabled": False,
                        "ttl_seconds": 600,
                        "max_entries": 20,
                    },
                ),
                patch(
                    "aistudio_api.application.api_service_gemini.generate_complete",
                    new=AsyncMock(return_value=_sample_gemini_response("off-reply")),
                ),
            ):
                r = await client.post("/v1/chat/completions", json=payload)
                assert r.status_code == 200
                assert "x-cache-replay" not in {k.lower() for k in r.headers}
                assert r.json()["choices"][0]["message"]["content"] == "off-reply"

            # 2) 开关开启：正常完整交付后立即消费，下一次同请求视为重 Roll 正常请求上游
            with (
                patch(
                    "aistudio_api.infrastructure.gateway.model_defaults.get_configured_cache_replay_settings",
                    return_value={
                        "enabled": True,
                        "ttl_seconds": 600,
                        "max_entries": 20,
                    },
                ),
                patch(
                    "aistudio_api.application.api_service_gemini.generate_complete",
                    new=AsyncMock(
                        side_effect=[
                            _sample_gemini_response("first-reply"),
                            _sample_gemini_response("second-reply"),
                        ]
                    ),
                ) as mock_gen,
            ):
                r1 = await client.post("/v1/chat/completions", json=payload)
                assert r1.status_code == 200
                assert r1.headers.get("X-Cache-Replay") == "miss"
                assert r1.json()["choices"][0]["message"]["content"] == "first-reply"

                r2 = await client.post("/v1/chat/completions", json=payload)
                assert r2.status_code == 200
                assert r2.headers.get("X-Cache-Replay") == "miss"
                assert r2.json()["choices"][0]["message"]["content"] == "second-reply"
                assert mock_gen.await_count == 2

            # 3) Gemini 原生非流式路由开关开启时也能带出 X-Cache-Replay 头
            with (
                patch(
                    "aistudio_api.infrastructure.gateway.model_defaults.get_configured_cache_replay_settings",
                    return_value={
                        "enabled": True,
                        "ttl_seconds": 600,
                        "max_entries": 20,
                    },
                ),
                patch(
                    "aistudio_api.api.routes_gemini.handle_gemini_generate_content",
                    new=AsyncMock(return_value=_sample_gemini_response("gemini-ok")),
                ),
            ):
                rg = await client.post(
                    "/v1beta/models/gemini-3-flash:generateContent",
                    json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
                )
                assert rg.status_code == 200
                assert rg.headers.get("X-Cache-Replay") == "miss"
                assert (
                    rg.json()["candidates"][0]["content"]["parts"][0]["text"]
                    == "gemini-ok"
                )
    finally:
        app.dependency_overrides.pop(require_api_key, None)
        app.dependency_overrides.pop(get_client, None)


@pytest.mark.asyncio
async def test_openai_fake_stream_cache_replay_hit_and_one_time_consume() -> None:
    """验证 OpenAI 假流式开关开启时正常交付即消费、二次请求重 Roll 走上游。"""
    app.dependency_overrides[require_api_key] = lambda: None
    app.dependency_overrides[get_client] = lambda: object()

    payload = {
        "model": "gemini-3-flash-假流式",
        "messages": [{"role": "user", "content": "测试假流式回放"}],
        "stream": True,
    }
    try:
        async with _http_client() as client:
            with (
                patch(
                    "aistudio_api.infrastructure.gateway.model_defaults.get_configured_cache_replay_settings",
                    return_value={
                        "enabled": True,
                        "ttl_seconds": 600,
                        "max_entries": 20,
                    },
                ),
                patch(
                    "aistudio_api.application.api_service_gemini.generate_complete",
                    new=AsyncMock(
                        side_effect=[
                            _sample_gemini_response("fake-stream-cached"),
                            _sample_gemini_response("fake-stream-fresh"),
                        ]
                    ),
                ) as mock_gen,
            ):
                r1 = await client.post("/v1/chat/completions", json=payload)
                assert r1.status_code == 200
                assert r1.headers.get("X-Cache-Replay") == "miss"
                assert "fake-stream-cached" in r1.text
                assert "data: [DONE]" in r1.text
                assert complete_replay_hub.stats() == {"active": 0, "ready": 0}

                r2 = await client.post("/v1/chat/completions", json=payload)
                assert r2.status_code == 200
                assert r2.headers.get("X-Cache-Replay") == "miss"
                assert "fake-stream-fresh" in r2.text
                assert mock_gen.await_count == 2
    finally:
        app.dependency_overrides.pop(require_api_key, None)
        app.dependency_overrides.pop(get_client, None)
