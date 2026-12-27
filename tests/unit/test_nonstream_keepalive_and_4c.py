"""gemini-4-carbon 默认思考回退、OpenAI 非流式保活心跳与 Gemini 假流式心跳回归测试。"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

from aistudio_api.api import routes_openai
from aistudio_api.api.app import app
from aistudio_api.api.dependencies import get_client, require_api_key
from aistudio_api.api.response_models import (
    GeminiCandidateResponse,
    GeminiContentResponse,
    GeminiGenerateContentResponse,
    GeminiPartResponse,
)
from aistudio_api.api.schemas import GeminiGenerateContentRequest
from aistudio_api.application import api_service_gemini as svc
from aistudio_api.application.cache_replay import complete_replay_hub, stream_replay_hub
from aistudio_api.application.chat_service import normalize_gemini_request
from aistudio_api.application.enhancements import apply_flags_to_request, resolve_flags
from aistudio_api.application.openai_compat import openai_request_to_gemini
from aistudio_api.infrastructure.gateway import model_discovery
from aistudio_api.infrastructure.gateway.wire_codec import encode_request_body
from aistudio_api.infrastructure.gateway.wire_spec import GenerationConfigIndex
from aistudio_api.infrastructure.utils import error_log


def _http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


def _sample_resp(text: str = "心跳保活测试回复") -> GeminiGenerateContentResponse:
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
        modelVersion="gemini-4-carbon",
    )


@pytest.fixture(autouse=True)
def _clean_state():
    stream_replay_hub.clear_all()
    complete_replay_hub.clear_all()
    error_log.clear_errors()
    yield
    stream_replay_hub.clear_all()
    complete_replay_hub.clear_all()
    error_log.clear_errors()
    app.dependency_overrides.clear()


def test_gemini_4_carbon_wire_payload_omits_thinking_on_auto() -> None:
    """4c auto 模式不向上游注入 thinking_config（gc[16] 为 None），显式指定时正常下发。"""
    req_auto = openai_request_to_gemini(
        {
            "model": "gemini-4-carbon",
            "messages": [{"role": "user", "content": "hello"}],
        },
        "gemini-4-carbon",
    )
    norm_auto = normalize_gemini_request(req_auto, "gemini-4-carbon")
    wire_auto = json.loads(
        encode_request_body(
            model=norm_auto.model,
            contents=norm_auto.contents,
            system_instruction_content=norm_auto.system_instruction,
            generation_config_overrides=norm_auto.generation_config_overrides,
        )
    )
    gc_auto = wire_auto[3]
    thinking_slot = (
        gc_auto[GenerationConfigIndex.THINKING_CONFIG]
        if len(gc_auto) > GenerationConfigIndex.THINKING_CONFIG
        else None
    )
    assert thinking_slot is None

    # 显式后缀 -high 仍下发 HIGH (level=3, mode=1)
    flags_high = resolve_flags(model_id="gemini-4-carbon-high")
    req_high = apply_flags_to_request(
        openai_request_to_gemini(
            {
                "model": "gemini-4-carbon-high",
                "messages": [{"role": "user", "content": "hello"}],
            },
            "gemini-4-carbon",
        ),
        flags_high,
        model_id="gemini-4-carbon",
    )
    norm_high = normalize_gemini_request(req_high, "gemini-4-carbon")
    wire_high = json.loads(
        encode_request_body(
            model=norm_high.model,
            contents=norm_high.contents,
            system_instruction_content=norm_high.system_instruction,
            generation_config_overrides=norm_high.generation_config_overrides,
        )
    )
    gc_high = wire_high[3]
    assert gc_high[GenerationConfigIndex.THINKING_CONFIG] == [1, None, None, 3]

    levels, default_level = model_discovery.infer_thinking_levels_for_model(
        "gemini-4-carbon"
    )
    assert levels == ["low", "medium", "high"]
    assert default_level == "medium"


@pytest.mark.asyncio
async def test_openai_chat_nonstream_fast_and_slow_keepalive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenAI /v1/chat/completions 非流式：快响应返回普通 JSON；慢响应发换行保活再返回合法 JSON。"""
    app.dependency_overrides[require_api_key] = lambda: None
    app.dependency_overrides[get_client] = lambda: object()

    async def _same_model(name: str, _client: object) -> str:
        return name

    monkeypatch.setattr(svc, "resolve_model_path", _same_model)
    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.model_defaults.get_configured_cache_replay_settings",
        lambda: {"enabled": False, "ttl_seconds": 600, "max_entries": 20},
    )
    monkeypatch.setattr(routes_openai, "_NONSTREAM_KEEPALIVE_INTERVAL_SECONDS", 0.03)

    # 1) 快响应：无前导换行
    async def _fast_complete(*_a, **_k):
        return _sample_resp("快速回复")

    monkeypatch.setattr(svc, "generate_complete", _fast_complete)
    async with _http_client() as client:
        r_fast = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gemini-4-carbon",
                "stream": False,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert r_fast.status_code == 200
    assert not r_fast.content.startswith(b"\n")
    assert r_fast.json()["choices"][0]["message"]["content"] == "快速回复"

    # 2) 慢响应：超过保活阈值后发送前导 \n 心跳 + 完整合法 JSON
    async def _slow_complete(*_a, **_k):
        await asyncio.sleep(0.11)
        return _sample_resp("慢速心跳保活回复")

    monkeypatch.setattr(svc, "generate_complete", _slow_complete)
    async with _http_client() as client:
        r_slow = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gemini-4-carbon",
                "stream": False,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert r_slow.status_code == 200
    assert r_slow.content.startswith(b"\n")
    assert r_slow.headers.get("cache-control") == "no-cache"
    assert r_slow.headers.get("x-accel-buffering") == "no"
    assert r_slow.json()["choices"][0]["message"]["content"] == "慢速心跳保活回复"


@pytest.mark.asyncio
async def test_openai_chat_nonstream_slow_error_records_single_error_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenAI 非流式超过保活阈值后失败：返回带 error_id 的错误 JSON 且仅写一条错误日志。"""
    app.dependency_overrides[require_api_key] = lambda: None
    app.dependency_overrides[get_client] = lambda: object()

    async def _same_model(name: str, _client: object) -> str:
        return name

    async def _slow_fail(*_a, **_k):
        await asyncio.sleep(0.08)
        raise HTTPException(502, detail={"message": "upstream reset", "type": "upstream_error"})

    monkeypatch.setattr(svc, "resolve_model_path", _same_model)
    monkeypatch.setattr(svc, "generate_complete", _slow_fail)
    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.model_defaults.get_configured_cache_replay_settings",
        lambda: {"enabled": False, "ttl_seconds": 600, "max_entries": 20},
    )
    monkeypatch.setattr(routes_openai, "_NONSTREAM_KEEPALIVE_INTERVAL_SECONDS", 0.02)

    async with _http_client() as client:
        r = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gemini-4-carbon",
                "stream": False,
                "messages": [{"role": "user", "content": "fail"}],
            },
        )
    assert r.content.startswith(b"\n")
    payload = r.json()
    assert payload["error"]["message"] == "upstream reset"
    assert payload["error"]["error_id"]
    assert len(error_log.list_errors()) == 1


@pytest.mark.asyncio
async def test_openai_chat_nonstream_keepalive_disconnect_cancels_when_replay_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """关闭 Cache Replay 时，慢非流式在心跳阶段客户端断开后应及时取消后台生成任务。"""
    from types import SimpleNamespace

    cancelled = asyncio.Event()
    disconnected = False

    class _FakeRequest:
        method = "POST"
        url = SimpleNamespace(path="/v1/chat/completions")
        headers: dict[str, str] = {}
        state = SimpleNamespace()

        async def is_disconnected(self) -> bool:
            return disconnected

    async def _never_ends():
        try:
            await asyncio.sleep(60)
        finally:
            cancelled.set()

    async def _build_body(resp):
        return {"ok": True, "resp": resp}

    monkeypatch.setattr(routes_openai, "_NONSTREAM_KEEPALIVE_INTERVAL_SECONDS", 0.02)

    gemini_req = GeminiGenerateContentRequest.model_validate(
        {"contents": [{"role": "user", "parts": [{"text": "disconnect cancel test"}]}]}
    )
    resp = await routes_openai._execute_openai_nonstream_response(
        request=_FakeRequest(),  # type: ignore[arg-type]
        model_id="gemini-4-carbon",
        requested_model="gemini-4-carbon",
        message_count=1,
        producer=_never_ends,
        build_body=_build_body,
        replay_cfg={"enabled": False, "ttl_seconds": 600, "max_entries": 20},
        replay_channel="openai_complete",
        gemini_req=gemini_req,
        replay_extra={},
        on_miss=lambda: None,
    )
    it = resp.body_iterator
    first_chunk = await it.__anext__()
    assert first_chunk == b"\n"
    disconnected = True
    await it.aclose()

    await asyncio.wait_for(cancelled.wait(), timeout=2.0)
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_openai_chat_nonstream_keepalive_replay_preserves_cache_on_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """开启 Cache Replay 时，慢非流式在心跳阶段断连后仍续收，二次相同请求命中回放。"""
    from types import SimpleNamespace

    calls = 0
    done_event = asyncio.Event()
    disconnected = False

    class _FakeRequest:
        method = "POST"
        url = SimpleNamespace(path="/v1/chat/completions")
        headers: dict[str, str] = {}
        state = SimpleNamespace()

        async def is_disconnected(self) -> bool:
            return disconnected

    async def _slow_complete():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.08)
        done_event.set()
        return _sample_resp("慢非流式回放命中内容")

    async def _build_body(resp):
        return {"text": resp.candidates[0].content.parts[0].text}

    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.model_defaults.get_configured_cache_replay_settings",
        lambda: {"enabled": True, "ttl_seconds": 600, "max_entries": 20},
    )
    monkeypatch.setattr(routes_openai, "_NONSTREAM_KEEPALIVE_INTERVAL_SECONDS", 0.02)

    gemini_req = GeminiGenerateContentRequest.model_validate(
        {"contents": [{"role": "user", "parts": [{"text": "keepalive replay test"}]}]}
    )
    replay_cfg = {"enabled": True, "ttl_seconds": 600, "max_entries": 20}

    # 第一次请求：在保活心跳阶段模拟客户端断连
    resp1 = await routes_openai._execute_openai_nonstream_response(
        request=_FakeRequest(),  # type: ignore[arg-type]
        model_id="gemini-4-carbon",
        requested_model="gemini-4-carbon",
        message_count=1,
        producer=_slow_complete,
        build_body=_build_body,
        replay_cfg=replay_cfg,
        replay_channel="openai_complete",
        gemini_req=gemini_req,
        replay_extra={},
        on_miss=lambda: None,
    )
    assert resp1.headers.get("X-Cache-Replay") == "miss"
    it1 = resp1.body_iterator
    first_chunk = await it1.__anext__()
    assert first_chunk == b"\n"
    disconnected = True
    await it1.aclose()

    await asyncio.wait_for(done_event.wait(), timeout=2.0)
    await asyncio.sleep(0.02)
    assert calls == 1
    assert complete_replay_hub.stats() == {"active": 0, "ready": 1}

    # 第二次相同请求（在线）：直接命中缓存回放，不再次调上游
    disconnected = False
    resp2 = await routes_openai._execute_openai_nonstream_response(
        request=_FakeRequest(),  # type: ignore[arg-type]
        model_id="gemini-4-carbon",
        requested_model="gemini-4-carbon",
        message_count=1,
        producer=_slow_complete,
        build_body=_build_body,
        replay_cfg=replay_cfg,
        replay_channel="openai_complete",
        gemini_req=gemini_req,
        replay_extra={},
        on_miss=lambda: None,
    )
    assert resp2.headers.get("X-Cache-Replay") == "hit"
    assert json.loads(resp2.body)["text"] == "慢非流式回放命中内容"
    assert calls == 1


@pytest.mark.asyncio
async def test_openai_responses_and_completions_nonstream_keepalive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/v1/responses 与 /v1/completions 非流式慢响应均发送换行保活并返回合法 JSON。"""
    app.dependency_overrides[require_api_key] = lambda: None
    app.dependency_overrides[get_client] = lambda: object()

    async def _same_model(name: str, _client: object) -> str:
        return name

    async def _slow_complete(*_a, **_k):
        await asyncio.sleep(0.08)
        return _sample_resp("多端点保活回复")

    monkeypatch.setattr(svc, "resolve_model_path", _same_model)
    monkeypatch.setattr(svc, "generate_complete", _slow_complete)
    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.model_defaults.get_configured_cache_replay_settings",
        lambda: {"enabled": False, "ttl_seconds": 600, "max_entries": 20},
    )
    monkeypatch.setattr(routes_openai, "_NONSTREAM_KEEPALIVE_INTERVAL_SECONDS", 0.02)

    async with _http_client() as client:
        r_resp = await client.post(
            "/v1/responses",
            json={
                "model": "gemini-4-carbon",
                "stream": False,
                "input": "hello responses",
            },
        )
        r_cmpl = await client.post(
            "/v1/completions",
            json={
                "model": "gemini-4-carbon",
                "stream": False,
                "prompt": "hello completions",
            },
        )

    assert r_resp.status_code == 200
    assert r_resp.content.startswith(b"\n")
    assert r_resp.json()["output_text"] == "多端点保活回复"

    assert r_cmpl.status_code == 200
    assert r_cmpl.content.startswith(b"\n")
    assert r_cmpl.json()["choices"][0]["text"] == "多端点保活回复"


@pytest.mark.asyncio
async def test_gemini_fake_stream_keepalive_interval_and_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gemini 原生假流式默认心跳间隔收紧为 5 秒，等待期间定期发送空文本 SSE 保活帧。"""
    assert svc._GEMINI_FAKE_STREAM_KEEPALIVE_SECONDS == 5.0

    async def _same_model(name: str, _client: object) -> str:
        return name

    async def _slow_complete(*_a, **_k):
        await asyncio.sleep(0.09)
        return _sample_resp("原生假流式正文")

    monkeypatch.setattr(svc, "resolve_model_path", _same_model)
    monkeypatch.setattr(svc, "generate_complete", _slow_complete)
    monkeypatch.setattr(svc, "_GEMINI_FAKE_STREAM_KEEPALIVE_SECONDS", 0.02)

    req = GeminiGenerateContentRequest.model_validate(
        {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
    )
    resp = await svc.handle_gemini_generate_content(
        "gemini-4-carbon-假流式", req, object(), stream=True
    )
    chunks = [chunk async for chunk in resp.body_iterator]
    keepalive_chunks = [
        c for c in chunks if '"text": ""' in c or '"text":""' in c
    ]
    assert len(keepalive_chunks) >= 2
    assert any("原生假流式正文" in c for c in chunks)


@pytest.mark.asyncio
async def test_gemini_replay_keepalive_slow_error_syncs_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gemini /v1beta 非流式 Cache Replay 超过 10s 后失败时，能归因到后台任务绑定的账号并记录错误。"""
    from aistudio_api.infrastructure.utils.attempt_context import (
        clear_attempt_account,
        set_attempt_account,
    )

    app.dependency_overrides[require_api_key] = lambda: None
    app.dependency_overrides[get_client] = lambda: object()

    real_wait_for = asyncio.wait_for

    async def _short_wait_for(awaitable, timeout=None):
        return await real_wait_for(awaitable, timeout=0.02 if timeout == 10.0 else timeout)

    async def _same_model(name: str, _client: object) -> str:
        return name

    async def _slow_fail(*_a, **_k):
        set_attempt_account(
            account_id="acc-replay-01",
            email="replay-err@example.com",
            auth_user=2,
            model="gemini-4-carbon",
        )
        await asyncio.sleep(0.06)
        raise HTTPException(502, detail={"message": "replay upstream drop"})

    monkeypatch.setattr(asyncio, "wait_for", _short_wait_for)
    monkeypatch.setattr("aistudio_api.api.routes_gemini.resolve_model_path", _same_model)
    monkeypatch.setattr(
        "aistudio_api.api.routes_gemini.handle_gemini_generate_content", _slow_fail
    )
    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.model_defaults.get_configured_cache_replay_settings",
        lambda: {"enabled": True, "ttl_seconds": 600, "max_entries": 20},
    )

    clear_attempt_account()
    async with _http_client() as client:
        r = await client.post(
            "/v1beta/models/gemini-4-carbon:generateContent",
            json={"contents": [{"role": "user", "parts": [{"text": "err test"}]}]},
        )
    assert r.content.startswith(b"\n")
    payload = r.json()
    assert payload["error"]["code"] == 502
    assert "replay upstream drop" in payload["error"]["message"]
    errs = error_log.list_errors()
    assert len(errs) == 1
    assert errs[0]["account_email"] == "replay-err@example.com"
    assert errs[0]["account_id"] == "acc-replay-01"
    clear_attempt_account()


@pytest.mark.asyncio
async def test_hide_native_thinking_toggle_api_and_wire_encoding(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """后台「隐藏原生思维链（关闭 mode=1）」开关默认关闭，开启后仅把 gc[16][0] 的 mode=1 关掉且保留思考档位与预算。"""
    from aistudio_api.api.dependencies import require_web_auth
    from aistudio_api.application.cache_replay import flags_replay_extra
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_hide_native_thinking,
        invalidate_config_cache,
        validate_config_sections,
    )

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("enhancements:\n  auto_retry:\n    enabled: false\n", encoding="utf-8")

    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.model_defaults._resolve_config_path",
        lambda _p=None: cfg_file,
    )
    monkeypatch.setattr(
        "aistudio_api.api.routes_system._resolve_config_path",
        lambda _p=None: cfg_file,
    )
    invalidate_config_cache()

    # 1) 默认关闭 + 校验规则
    assert get_configured_hide_native_thinking() is False
    with pytest.raises(ValueError, match="hide_native_thinking"):
        validate_config_sections({"enhancements": {"hide_native_thinking": {"enabled": "yes"}}})
    validate_config_sections({"enhancements": {"hide_native_thinking": {"enabled": True}}})

    app.dependency_overrides[require_web_auth] = lambda: None

    # 2) 默认状态下 -high 发送 [1, None, None, 3]，[1] 保持 [1]，[1, 4096] 保持 [1, 4096]
    flags_high = resolve_flags(model_id="gemini-4-neon-high")
    req_high = apply_flags_to_request(
        openai_request_to_gemini(
            {"model": "gemini-4-neon-high", "messages": [{"role": "user", "content": "hi"}]},
            "gemini-4-neon",
        ),
        flags_high,
        model_id="gemini-4-neon",
    )
    norm_high = normalize_gemini_request(req_high, "gemini-4-neon")
    wire_off = json.loads(
        encode_request_body(
            model=norm_high.model,
            contents=norm_high.contents,
            generation_config_overrides=norm_high.generation_config_overrides,
        )
    )
    assert wire_off[3][GenerationConfigIndex.THINKING_CONFIG] == [1, None, None, 3]
    extra_off = flags_replay_extra(flags_high)
    assert "hide_native_thinking" not in extra_off

    # 3) 通过后台接口 PUT /pool/enhancements 打开开关
    async with _http_client() as client:
        r_get = await client.get("/pool/enhancements")
        assert r_get.status_code == 200
        assert r_get.json()["enhancements"]["hide_native_thinking"] == {"enabled": False}

        r_put = await client.put(
            "/pool/enhancements",
            json={"hide_native_thinking": {"enabled": True}},
        )
        assert r_put.status_code == 200
        assert r_put.json()["enhancements"]["hide_native_thinking"] == {"enabled": True}

    assert get_configured_hide_native_thinking() is True

    # 4) 开启后：-high 变为 [0, None, None, 3]（保留 HIGH 档位，关掉 mode=1）
    wire_on = json.loads(
        encode_request_body(
            model=norm_high.model,
            contents=norm_high.contents,
            generation_config_overrides=norm_high.generation_config_overrides,
        )
    )
    assert wire_on[3][GenerationConfigIndex.THINKING_CONFIG] == [0, None, None, 3]
    assert flags_replay_extra(flags_high).get("hide_native_thinking") is True

    # 5) 预算 [1, 4096] 变为 [0, 4096]；仅 [1] 清空为 None；auto 保持 None
    wire_budget = json.loads(
        encode_request_body(
            model="models/gemini-4-neon",
            prompt="hi",
            generation_config_overrides={"thinking_config": [1, 4096]},
        )
    )
    assert wire_budget[3][GenerationConfigIndex.THINKING_CONFIG] == [0, 4096]

    wire_only_mode = json.loads(
        encode_request_body(
            model="models/gemini-4-neon",
            prompt="hi",
            generation_config_overrides={"thinking_config": [1]},
        )
    )
    gc_only = wire_only_mode[3]
    slot_only = (
        gc_only[GenerationConfigIndex.THINKING_CONFIG]
        if len(gc_only) > GenerationConfigIndex.THINKING_CONFIG
        else None
    )
    assert slot_only is None

    # 6) 再次关闭开关恢复原状
    async with _http_client() as client:
        r_off = await client.put(
            "/pool/enhancements",
            json={"hide_native_thinking": {"enabled": False}},
        )
        assert r_off.status_code == 200
        assert r_off.json()["enhancements"]["hide_native_thinking"] == {"enabled": False}
    assert get_configured_hide_native_thinking() is False
    invalidate_config_cache()
