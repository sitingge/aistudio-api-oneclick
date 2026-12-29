"""Unit tests for Gemini array-items schema sanitization and OpenAI Responses API (/v1/responses)."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.responses import StreamingResponse

from aistudio_api.api.app import app
from aistudio_api.api.response_models import (
    GeminiCandidateResponse,
    GeminiContentResponse,
    GeminiFunctionCallPayload,
    GeminiGenerateContentResponse,
    GeminiPartResponse,
    GeminiUsageMetadata,
)
from aistudio_api.api.state import runtime_state
from aistudio_api.application.chat_service import (
    encode_function_declaration_to_wire,
    encode_schema_to_wire,
)
from aistudio_api.application.openai_compat import (
    openai_request_to_gemini,
    responses_request_to_chat_payload,
    sanitize_json_schema_for_gemini,
)
from aistudio_api.config import settings
from aistudio_api.infrastructure.gateway.wire_spec import SchemaIndex


def _build_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


def test_sanitize_json_schema_and_wire_codec_fill_missing_array_items() -> None:
    """Zod/OpenAI 转出的 array 缺失 items（如 tasks / answers / 嵌套属性 / prefixItems）自动补齐，且不修改原字典。"""
    raw_params: dict[str, Any] = {
        "type": "object",
        "properties": {
            "tasks": {"type": "array", "description": "待办列表"},
            "answers": {"type": ["array", "null"]},
            "tuple_field": {
                "type": "array",
                "prefixItems": [{"type": "integer"}, {"type": "string"}],
            },
            "nested": {
                "anyOf": [
                    {"type": "array"},
                    {"type": "object", "properties": {"tags": {"type": "array"}}},
                ]
            },
        },
        "required": ["tasks"],
    }
    snapshot = json.dumps(raw_params, sort_keys=True)

    cleaned = sanitize_json_schema_for_gemini(raw_params)
    # 原对象保持不变
    assert json.dumps(raw_params, sort_keys=True) == snapshot
    assert cleaned["properties"]["tasks"]["items"] == {"type": "string"}
    assert cleaned["properties"]["answers"]["items"] == {"type": "string"}
    assert cleaned["properties"]["tuple_field"]["items"] == {"type": "integer"}
    assert cleaned["properties"]["nested"]["anyOf"][0]["items"] == {"type": "string"}
    assert cleaned["properties"]["nested"]["anyOf"][1]["properties"]["tags"][
        "items"
    ] == {"type": "string"}

    # 直接走 Gemini 原生 wire 编码（即使绕过 openai_compat）也会补齐 SchemaIndex.ITEMS
    raw_wire = encode_schema_to_wire({"type": "array"})
    assert raw_wire[0] == 5  # ARRAY
    assert len(raw_wire) > SchemaIndex.ITEMS
    assert raw_wire[SchemaIndex.ITEMS] == [1]  # STRING

    decl_wire = encode_function_declaration_to_wire(
        {"name": "submit_tasks", "parameters": raw_params}
    )
    assert decl_wire[0] == "submit_tasks"
    assert isinstance(decl_wire[2], list)


def test_responses_request_to_chat_payload_handles_tools_and_function_outputs() -> None:
    """Responses API 扁平 tools、instructions、function_call / function_call_output 与 text.format 正确转换。"""
    payload = {
        "model": "gemini-3.8-flash",
        "instructions": "你是代码助手",
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "列出任务"}],
            },
            {
                "type": "function_call",
                "call_id": "call_abc",
                "name": "save_tasks",
                "arguments": '{"tasks":["a","b"]}',
            },
            {
                "type": "function_call_output",
                "call_id": "call_abc",
                "output": '{"ok":true}',
            },
        ],
        "tools": [
            {
                "type": "function",
                "name": "save_tasks",
                "description": "保存任务",
                "parameters": {
                    "type": "object",
                    "properties": {"tasks": {"type": "array"}},
                },
            }
        ],
        "tool_choice": {"type": "function", "name": "save_tasks"},
        "max_output_tokens": 512,
        "text": {
            "format": {
                "type": "json_schema",
                "name": "result",
                "schema": {
                    "type": "object",
                    "properties": {"answers": {"type": "array"}},
                },
            }
        },
    }

    chat_payload = responses_request_to_chat_payload(payload)
    gemini_req = openai_request_to_gemini(chat_payload, "gemini-3.8-flash")
    assert gemini_req.systemInstruction is not None
    assert gemini_req.tools and gemini_req.tools[0].functionDeclarations
    decl = gemini_req.tools[0].functionDeclarations[0]
    assert decl["name"] == "save_tasks"
    assert decl["parameters"]["properties"]["tasks"]["items"] == {"type": "string"}
    assert gemini_req.toolConfig == {
        "functionCallingConfig": {
            "mode": "ANY",
            "allowedFunctionNames": ["save_tasks"],
        }
    }
    assert gemini_req.generationConfig is not None
    assert gemini_req.generationConfig.maxOutputTokens == 512
    assert gemini_req.generationConfig.responseSchema["properties"]["answers"][
        "items"
    ] == {  # type: ignore[index]
        "type": "string"
    }


@pytest.mark.asyncio
async def test_v1_responses_non_streaming_text_and_tool_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /v1/responses 非流式正确返回标准 Responses 对象（正文、思考、工具调用与 usage）。"""
    monkeypatch.setattr(settings, "api_keys", frozenset())
    monkeypatch.setattr(runtime_state, "client", MagicMock())
    captured: dict[str, Any] = {}

    async def fake_generate_complete(model_id, gemini_req, client, flags):
        del client, flags
        captured["model_id"] = model_id
        captured["gemini_req"] = gemini_req
        return GeminiGenerateContentResponse(
            candidates=[
                GeminiCandidateResponse(
                    content=GeminiContentResponse(
                        role="model",
                        parts=[
                            GeminiPartResponse(text="先分析需求", thought=True),
                            GeminiPartResponse(text="你好，已完成！"),
                            GeminiPartResponse(
                                functionCall=GeminiFunctionCallPayload(
                                    id="call_1",
                                    name="save_tasks",
                                    args={"tasks": ["step1"]},
                                )
                            ),
                        ],
                    ),
                    finishReason="STOP",
                )
            ],
            usageMetadata=GeminiUsageMetadata(
                promptTokenCount=12,
                candidatesTokenCount=8,
                thoughtsTokenCount=3,
                totalTokenCount=20,
            ),
        )

    monkeypatch.setattr(
        "aistudio_api.application.api_service_gemini.generate_complete",
        fake_generate_complete,
    )

    async with _build_client() as client:
        resp = await client.post(
            "/v1/responses",
            json={
                "model": "gemini-3.8-flash",
                "instructions": "保持简短",
                "input": "你好",
                "tools": [
                    {
                        "type": "function",
                        "name": "save_tasks",
                        "parameters": {
                            "type": "object",
                            "properties": {"tasks": {"type": "array"}},
                        },
                    }
                ],
            },
        )
        assert resp.status_code == 200
        body = resp.json()

    assert body["object"] == "response"
    assert body["id"].startswith("resp_")
    assert body["status"] == "completed"
    assert body["output_text"] == "你好，已完成！"
    assert body["usage"]["input_tokens"] == 12
    assert body["usage"]["output_tokens"] == 8
    assert body["usage"]["output_tokens_details"]["reasoning_tokens"] == 3
    types_in_order = [item["type"] for item in body["output"]]
    assert types_in_order == ["reasoning", "message", "function_call"]
    fc_item = body["output"][2]
    assert fc_item["name"] == "save_tasks"
    assert json.loads(fc_item["arguments"]) == {"tasks": ["step1"]}
    assert captured["gemini_req"].tools[0].functionDeclarations[0]["parameters"][
        "properties"
    ]["tasks"]["items"] == {"type": "string"}


@pytest.mark.asyncio
async def test_v1_responses_true_streaming_sse_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /v1/responses stream=true 实时透传思考、正文增量与工具调用，输出规范 Responses SSE 生命周期。"""
    monkeypatch.setattr(settings, "api_keys", frozenset())
    monkeypatch.setattr(runtime_state, "client", MagicMock())

    async def fake_stream_gen():
        chunks = [
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [{"text": "思考中...", "thought": True}],
                        }
                    }
                ]
            },
            {
                "candidates": [
                    {"content": {"role": "model", "parts": [{"text": "第一段"}]}}
                ]
            },
            {
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": "第二段"}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 5,
                    "candidatesTokenCount": 6,
                    "totalTokenCount": 11,
                },
            },
        ]
        for ch in chunks:
            yield f"data: {json.dumps(ch, ensure_ascii=False)}\n\n"

    async def fake_handle_stream(
        model_id, gemini_req, client, *, stream=True, flags=None, **_kwargs
    ):
        del model_id, gemini_req, client, stream, flags
        return StreamingResponse(fake_stream_gen(), media_type="text/event-stream")

    monkeypatch.setattr(
        "aistudio_api.application.api_service_gemini.handle_gemini_generate_content",
        fake_handle_stream,
    )

    async with _build_client() as client:
        resp = await client.post(
            "/v1/responses",
            json={
                "model": "gemini-3.8-flash-流式",
                "input": "测试流式",
                "stream": True,
            },
        )
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")
        raw_text = resp.text

    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        ev_name = ""
        ev_data: dict[str, Any] = {}
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                ev_data = json.loads(line[5:].strip())
        if ev_name:
            events.append((ev_name, ev_data))

    event_names = [e[0] for e in events]
    assert event_names[0] == "response.created"
    assert event_names[1] == "response.in_progress"
    assert "response.reasoning_summary_text.delta" in event_names
    assert event_names.count("response.output_text.delta") == 2
    assert event_names[-1] == "response.completed"

    seqs = [e[1]["sequence_number"] for e in events]
    assert seqs == list(range(len(events)))

    completed_resp = events[-1][1]["response"]
    assert completed_resp["status"] == "completed"
    assert completed_resp["output_text"] == "第一段第二段"
    assert completed_resp["usage"]["total_tokens"] == 11


@pytest.mark.asyncio
async def test_v1_responses_enforces_api_key_policy_without_switching_account(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /v1/responses 入口必须接入单 API Key 限速与模型权限控制，429 带 X-RateLimit-Scope: api_key。"""
    import yaml

    from aistudio_api.application.api_key_policy import api_key_usage_store
    from aistudio_api.infrastructure.gateway import model_defaults

    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "api_keys": [
                    {
                        "name": "kilo-key",
                        "key": "sk-kilo-test",
                        "allowed_models": ["gemini-3.8-flash"],
                        "rpm_limit": 1,
                    }
                ]
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg))
    monkeypatch.setattr(settings, "api_keys", frozenset())
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(runtime_state, "client", MagicMock())
    model_defaults.invalidate_config_cache()
    api_key_usage_store.clear_memory()

    async def fake_generate_complete(model_id, gemini_req, client, flags):
        del model_id, gemini_req, client, flags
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

    monkeypatch.setattr(
        "aistudio_api.application.api_service_gemini.generate_complete",
        fake_generate_complete,
    )

    headers = {"Authorization": "Bearer sk-kilo-test"}
    async with _build_client() as client:
        r_forbid = await client.post(
            "/v1/responses",
            headers=headers,
            json={"model": "gemini-4-argon", "input": "hi"},
        )
        assert r_forbid.status_code == 403

        r_ok = await client.post(
            "/v1/responses",
            headers=headers,
            json={"model": "gemini-3.8-flash", "input": "hi"},
        )
        assert r_ok.status_code == 200

        r_429 = await client.post(
            "/v1/responses",
            headers=headers,
            json={"model": "gemini-3.8-flash", "input": "hi again"},
        )
        assert r_429.status_code == 429
        assert r_429.headers.get("X-RateLimit-Scope") == "api_key"
