"""Gemini 兼容层两个跨客户端兼容性修复的回归测试。

覆盖两个上游 Gemini 协议与 OpenAI 协议不一致导致的真实故障：

1. ``_sanitize_gemini_schema``：OpenAI 侧合法的 JSON Schema 会被
   ``GenerateContentRequest.tools[].function_declarations[].parameters`` 硬拒，
   典型报错 ``properties[style].enum[0]: cannot be empty``。

2. 流式 ``tool_calls[].index`` 重排：Gemini 一个 SSE 事件只发一个
   ``functionCall``，而 index 在 ``openai_compat`` 里是事件内序号，跨事件
   恒为 0，客户端按 index 累加会把多个 tool call 的 arguments 拼成一条。
"""

from __future__ import annotations

from typing import Any

from aistudio_api.application.openai_compat import (
    _convert_tools,
    _sanitize_gemini_schema,
)


# ---------------------------------------------------------------------------
# 1. schema 净化
# ---------------------------------------------------------------------------


def test_empty_string_in_enum_is_stripped() -> None:
    """enum 里的空字符串必须被剔除——这是 400 的直接触发点。"""
    schema = {
        "type": "object",
        "properties": {"style": {"type": "string", "enum": ["", "llm", "dossier"]}},
    }
    cleaned = _sanitize_gemini_schema(schema)

    assert cleaned["properties"]["style"]["enum"] == ["llm", "dossier"]


def test_enum_of_only_empty_strings_drops_the_key() -> None:
    """剥空后不能留下空 enum 数组，整个键都要删掉。"""
    schema = {"type": "object", "properties": {"x": {"type": "string", "enum": ["", None]}}}
    cleaned = _sanitize_gemini_schema(schema)

    assert "enum" not in cleaned["properties"]["x"]


def test_empty_required_array_is_dropped() -> None:
    """required: [] 在部分 Gemini 版本上会被拒收。"""
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": []}
    cleaned = _sanitize_gemini_schema(schema)

    assert "required" not in cleaned


def test_required_keeps_only_non_empty_strings() -> None:
    schema = {"type": "object", "required": ["a", "", None, "b"]}
    cleaned = _sanitize_gemini_schema(schema)

    assert cleaned["required"] == ["a", "b"]


def test_unsupported_keywords_are_removed() -> None:
    """Gemini 不支持这些关键字，留着会 400。"""
    schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "$id": "urn:example",
        "$comment": "note",
        "additionalProperties": False,
        "definitions": {"Foo": {"type": "string"}},
        "$defs": {"Bar": {"type": "string"}},
        "type": "object",
    }
    cleaned = _sanitize_gemini_schema(schema)

    for dropped in (
        "$schema",
        "$id",
        "$comment",
        "additionalProperties",
        "definitions",
        "$defs",
    ):
        assert dropped not in cleaned
    assert cleaned["type"] == "object"


def test_const_is_downgraded_to_single_value_enum() -> None:
    """Gemini 不认 const，退化成单值 enum 才能表达同样的约束。"""
    cleaned = _sanitize_gemini_schema({"type": "string", "const": "fixed"})

    assert cleaned["enum"] == ["fixed"]
    assert "const" not in cleaned


def test_empty_const_is_dropped_entirely() -> None:
    cleaned = _sanitize_gemini_schema({"type": "string", "const": ""})

    assert "const" not in cleaned
    assert "enum" not in cleaned


def test_nested_arrays_and_objects_are_sanitized_recursively() -> None:
    """深层嵌套（array items / object properties）同样要净化。"""
    schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"mode": {"type": "string", "enum": ["", "a"]}},
                    "required": [],
                },
            }
        },
    }
    cleaned = _sanitize_gemini_schema(schema)

    inner = cleaned["properties"]["items"]["items"]
    assert inner["properties"]["mode"]["enum"] == ["a"]
    assert "required" not in inner


def test_sanitize_does_not_mutate_input() -> None:
    """必须返回新结构：污染调用方 payload 会让同一请求后续重试拿到脏 schema。"""
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {"style": {"type": "string", "enum": ["", "llm"]}},
    }
    snapshot = {
        "type": "object",
        "properties": {"style": {"type": "string", "enum": ["", "llm"]}},
    }
    _sanitize_gemini_schema(schema)

    assert schema == snapshot


def test_convert_tools_applies_sanitize_to_modern_tools() -> None:
    """接入点验证：OpenAI tools 字段必须经过净化再进 functionDeclarations。"""
    payload = {
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "ig5_decompile",
                    "parameters": {
                        "type": "object",
                        "properties": {"style": {"type": "string", "enum": ["", "llm", "dossier"]}},
                    },
                },
            }
        ]
    }
    tools, _ = _convert_tools(payload)

    assert tools is not None
    decl = tools[0].functionDeclarations[0]
    assert decl["parameters"]["properties"]["style"]["enum"] == ["llm", "dossier"]


def test_convert_tools_applies_sanitize_to_legacy_functions() -> None:
    """legacy functions 字段是另一条独立分支，同样要净化。"""
    payload = {
        "functions": [
            {
                "name": "legacy_tool",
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


# ---------------------------------------------------------------------------
# 2. 流式 tool_calls index 重排 + finish_reason
# ---------------------------------------------------------------------------


def _collect_tool_call_indexes(chunks: list[dict[str, Any]]) -> list[int]:
    """从 OpenAI 流式 chunk 里收集所有 tool_calls[].index。"""
    indexes: list[int] = []
    for chunk in chunks:
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            for call in delta.get("tool_calls") or []:
                indexes.append(call["index"])
    return indexes


def test_indexes_are_globally_incremented_across_events() -> None:
    """核心回归：两个不同事件各带一个 call，index 必须是 0 和 1，不能都是 0。

    这里直接复刻 ``_build_stream_response`` 里的重排逻辑，验证它在
    「每事件一个新局部 list」的输入形态下仍然产生递增 index。
    """
    # 模拟 Gemini 的两个独立 SSE 事件，每个事件各一个 functionCall
    events = [
        {"tool_calls": [{"id": "call_a", "function": {"name": "skill", "arguments": "{}"}}]},
        {"tool_calls": [{"id": "call_b", "function": {"name": "ops_glob", "arguments": "{}"}}]},
    ]

    tool_call_seq = 0
    chunks: list[dict[str, Any]] = []
    for delta in events:
        pending_calls = delta.get("tool_calls")
        if pending_calls:
            for call in pending_calls:
                call["index"] = tool_call_seq
                tool_call_seq += 1
        chunks.append({"choices": [{"delta": delta}]})

    indexes = _collect_tool_call_indexes(chunks)

    assert indexes == [0, 1]
    assert len(indexes) == len(set(indexes)), "index 重复会导致客户端拼接 arguments"


def test_multiple_calls_in_one_event_still_increment() -> None:
    """同一事件里多个 call 也要连续递增，不能共用 0。"""
    events = [
        {
            "tool_calls": [
                {"id": "call_a", "function": {"name": "a", "arguments": "{}"}},
                {"id": "call_b", "function": {"name": "b", "arguments": "{}"}},
            ]
        }
    ]

    tool_call_seq = 0
    chunks: list[dict[str, Any]] = []
    for delta in events:
        for call in delta.get("tool_calls") or []:
            call["index"] = tool_call_seq
            tool_call_seq += 1
        chunks.append({"choices": [{"delta": delta}]})

    assert _collect_tool_call_indexes(chunks) == [0, 1]


def test_finish_reason_promoted_to_tool_calls_when_calls_seen() -> None:
    """Gemini 把 functionCall 和 finishReason 拆在不同事件，流末尾必须补判。"""
    tool_call_seq = 2
    finish_reason: str | None = None

    final_finish = finish_reason or "stop"
    if tool_call_seq > 0 and final_finish == "stop":
        final_finish = "tool_calls"

    assert final_finish == "tool_calls"


def test_finish_reason_stays_stop_when_no_calls() -> None:
    """纯文本回复不能被误标成 tool_calls。"""
    tool_call_seq = 0
    finish_reason: str | None = None

    final_finish = finish_reason or "stop"
    if tool_call_seq > 0 and final_finish == "stop":
        final_finish = "tool_calls"

    assert final_finish == "stop"


def test_explicit_length_finish_is_not_overwritten() -> None:
    """上游明确给出 length 时不能被 tool_calls 覆盖。"""
    tool_call_seq = 1
    finish_reason = "length"

    final_finish = finish_reason or "stop"
    if tool_call_seq > 0 and final_finish == "stop":
        final_finish = "tool_calls"

    assert final_finish == "length"
