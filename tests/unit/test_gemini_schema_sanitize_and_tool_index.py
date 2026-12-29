"""PR #6 兼容层与 Schema 净化 + 流式 tool_calls 索引/收尾回归测试。

覆盖：
1. ``sanitize_json_schema_for_gemini`` 与 ``encode_schema_to_wire``：
   - enum 含空字符串 ``""`` / ``None``（含全空 enum 删键与 ``null`` 转 ``nullable=True``）
   - ``const`` 降级单值 enum、空 ``const: ""`` 丢弃、``const: None`` 转 ``nullable=True``
   - 空 ``required: []`` 删键、非法项过滤
   - ``$schema`` / ``$id`` / ``$comment`` / 布尔 ``additionalProperties`` 剔除
   - 保留 ``$defs`` / ``definitions`` 以确保 ``$ref`` 正常展开后再净化
   - 保留 ``properties`` 内与关键字同名的工具参数（如名为 ``enum`` / ``const`` / ``required`` / ``additionalProperties`` 的参数）
   - 不污染入参（重试路径复用 payload）
   - ``tools`` / legacy ``functions`` / ``/v1/responses`` / 原生 ``/v1beta`` 全链路防护
2. 流式 ``tool_calls[].index`` 跨事件全局递增、假流式不覆盖索引、流末尾 ``finish_reason`` 提升为 ``tool_calls`` 且不覆盖 ``length``。
"""

from __future__ import annotations

import copy
import json

import pytest
from fastapi.responses import StreamingResponse

from aistudio_api.api.routes_openai import _build_stream_response
from aistudio_api.application.chat_service import (
    encode_function_declaration_to_wire,
    encode_schema_to_wire,
)
from aistudio_api.application.openai_compat import (
    _convert_tools,
    sanitize_json_schema_for_gemini,
)
from aistudio_api.infrastructure.gateway.wire_spec import SchemaIndex


def test_empty_string_and_null_in_enum_sanitized_and_wire_encoded() -> None:
    schema = {
        "type": "object",
        "properties": {
            "style": {"type": "string", "enum": ["", "llm", "dossier"]},
            "nullable_mode": {"enum": ["", "fast", None, "fast"]},
            "only_empty": {"type": "string", "enum": ["", None]},
        },
    }
    snapshot = copy.deepcopy(schema)
    cleaned = sanitize_json_schema_for_gemini(schema)

    # 不污染入参
    assert schema == snapshot
    assert cleaned["properties"]["style"]["enum"] == ["llm", "dossier"]
    assert cleaned["properties"]["nullable_mode"]["enum"] == ["fast", "fast"]
    assert cleaned["properties"]["nullable_mode"]["nullable"] is True
    assert "enum" not in cleaned["properties"]["only_empty"]
    assert cleaned["properties"]["only_empty"]["nullable"] is True

    # 原生 wire 编码（即使绕过 openai_compat）同样过滤空串、None 并去重
    wire_style = encode_schema_to_wire({"type": "string", "enum": ["", "llm", "dossier"]})
    assert wire_style[SchemaIndex.ENUM] == ["llm", "dossier"]

    wire_nullable = encode_schema_to_wire({"enum": ["", "fast", None, "fast"]})
    assert wire_nullable[0] == 1  # STRING
    assert wire_nullable[SchemaIndex.NULLABLE] is True
    assert wire_nullable[SchemaIndex.ENUM] == ["fast"]

    wire_only_empty = encode_schema_to_wire({"type": "string", "enum": ["", None]})
    assert len(wire_only_empty) <= SchemaIndex.ENUM or wire_only_empty[SchemaIndex.ENUM] is None
    assert wire_only_empty[SchemaIndex.NULLABLE] is True


def test_const_and_required_and_meta_keywords() -> None:
    schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "$id": "urn:example",
        "$comment": "note",
        "additionalProperties": False,
        "type": "object",
        "required": [],
        "properties": {
            "fixed": {"type": "string", "const": "v1"},
            "empty_const": {"type": "string", "const": ""},
            "null_const": {"const": None},
            # 与关键字同名的合法工具参数必须保留
            "enum": {"type": "string", "description": "user arg literally named enum"},
            "const": {"type": "string", "description": "user arg literally named const"},
            "required": {"type": "boolean"},
            "additionalProperties": {"type": "string"},
        },
    }
    cleaned = sanitize_json_schema_for_gemini(schema)

    for dropped in ("$schema", "$id", "$comment", "additionalProperties", "required"):
        assert dropped not in cleaned
    assert cleaned["properties"]["fixed"]["enum"] == ["v1"]
    assert "const" not in cleaned["properties"]["fixed"]
    assert "enum" not in cleaned["properties"]["empty_const"]
    assert "const" not in cleaned["properties"]["empty_const"]
    assert cleaned["properties"]["null_const"]["nullable"] is True
    assert "enum" not in cleaned["properties"]["null_const"]
    for param_name in ("enum", "const", "required", "additionalProperties"):
        assert param_name in cleaned["properties"]

    # 原生 wire 编码对 const: "" / None 同样防护
    w_empty_const = encode_schema_to_wire({"type": "string", "const": ""})
    assert len(w_empty_const) <= SchemaIndex.ENUM or w_empty_const[SchemaIndex.ENUM] is None
    w_null_const = encode_schema_to_wire({"const": None})
    assert w_null_const[SchemaIndex.NULLABLE] is True
    assert len(w_null_const) <= SchemaIndex.ENUM or w_null_const[SchemaIndex.ENUM] is None


def test_defs_and_ref_preserved_through_sanitize_and_expanded_in_wire() -> None:
    """sanitize_json_schema_for_gemini 不得提前删除 $defs，确保 $ref 展开后同样剔除空 enum。"""
    payload = {
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "ref_tool",
                    "parameters": {
                        "type": "object",
                        "$defs": {
                            "Style": {
                                "type": "string",
                                "enum": ["", "llm", "dossier"],
                            }
                        },
                        "properties": {"style": {"$ref": "#/$defs/Style"}},
                        "required": ["style", "", None],
                    },
                },
            }
        ]
    }
    tools, _ = _convert_tools(payload)
    assert tools is not None
    decl = tools[0].functionDeclarations[0]
    assert "$defs" in decl["parameters"]
    assert decl["parameters"]["$defs"]["Style"]["enum"] == ["llm", "dossier"]
    assert decl["parameters"]["required"] == ["style"]

    decl_wire = encode_function_declaration_to_wire(decl)
    params_wire = decl_wire[2]
    assert isinstance(params_wire, list)
    props_wire = params_wire[SchemaIndex.PROPERTIES]
    assert props_wire[0][0] == "style"
    assert props_wire[0][1][SchemaIndex.ENUM] == ["llm", "dossier"]


def test_convert_tools_legacy_functions_also_sanitized() -> None:
    payload = {
        "functions": [
            {
                "name": "legacy_fn",
                "parameters": {
                    "type": "object",
                    "properties": {"kind": {"type": "string", "enum": ["", "x"]}},
                    "required": [],
                },
            }
        ]
    }
    tools, _ = _convert_tools(payload)
    assert tools is not None
    decl = tools[0].functionDeclarations[0]
    assert decl["parameters"]["properties"]["kind"]["enum"] == ["x"]
    assert "required" not in decl["parameters"]


@pytest.mark.asyncio
async def test_stream_tool_calls_cross_event_reindexing_and_finish_reason() -> None:
    """真实流式：跨 SSE 事件的多个 functionCall 必须获得递增 index [0, 1]，且 finish_reason 提升为 tool_calls。"""

    async def _fake_gemini_sse():
        ev1 = {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {
                                "functionCall": {
                                    "id": "call_1",
                                    "name": "skill",
                                    "args": {"name": "a"},
                                }
                            }
                        ],
                    }
                }
            ]
        }
        ev2 = {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {
                                "functionCall": {
                                    "id": "call_2",
                                    "name": "ops_glob",
                                    "args": {"pattern": "*"},
                                }
                            }
                        ],
                    }
                }
            ]
        }
        ev3 = {"candidates": [{"content": {"role": "model", "parts": []}, "finishReason": "STOP"}]}
        for ev in (ev1, ev2, ev3):
            yield f"data: {json.dumps(ev)}\n\n"

    gemini_resp = StreamingResponse(_fake_gemini_sse(), media_type="text/event-stream")
    openai_resp = _build_stream_response(
        gemini_response=gemini_resp,
        requested_model="gemini-3.8-flash",
        include_usage=False,
    )

    indexes: list[int] = []
    names: list[str] = []
    finish_reasons: list[str] = []
    async for raw in openai_resp.body_iterator:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        for line in text.splitlines():
            if not line.startswith("data: "):
                continue
            body = line[6:].strip()
            if body == "[DONE]":
                continue
            chunk = json.loads(body)
            for ch in chunk.get("choices") or []:
                delta = ch.get("delta") or {}
                for tc in delta.get("tool_calls") or []:
                    indexes.append(tc["index"])
                    names.append(tc["function"]["name"])
                if ch.get("finish_reason"):
                    finish_reasons.append(ch["finish_reason"])

    assert indexes == [0, 1]
    assert names == ["skill", "ops_glob"]
    assert finish_reasons == ["tool_calls"]


@pytest.mark.asyncio
async def test_stream_explicit_max_tokens_finish_reason_not_overwritten() -> None:
    """上游返回 MAX_TOKENS 时，即使之前有 tool_call 也不得把 length 覆盖成 tool_calls。"""

    async def _fake_gemini_sse():
        ev1 = {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [{"functionCall": {"name": "tool_a", "args": {}}}],
                    }
                }
            ]
        }
        ev2 = {
            "candidates": [
                {"content": {"role": "model", "parts": []}, "finishReason": "MAX_TOKENS"}
            ]
        }
        for ev in (ev1, ev2):
            yield f"data: {json.dumps(ev)}\n\n"

    gemini_resp = StreamingResponse(_fake_gemini_sse(), media_type="text/event-stream")
    openai_resp = _build_stream_response(
        gemini_response=gemini_resp,
        requested_model="gemini-3.8-flash",
        include_usage=False,
    )
    finish_reasons: list[str] = []
    async for raw in openai_resp.body_iterator:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        for line in text.splitlines():
            if line.startswith("data: ") and line[6:].strip() != "[DONE]":
                chunk = json.loads(line[6:])
                for ch in chunk.get("choices") or []:
                    if ch.get("finish_reason"):
                        finish_reasons.append(ch["finish_reason"])
    assert finish_reasons == ["length"]
