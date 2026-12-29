"""OpenAI Chat Completions 协议适配层。

把 OpenAI 风格的 ``/v1/chat/completions`` 请求翻译成内部 Gemini 流水线请求，
再把 Gemini 的响应/SSE 事件翻译回 OpenAI 响应体与 ``chat.completion.chunk`` 流。

设计原则：
1. 只做协议翻译，不重复实现账号轮换与重试（全部复用 api_service_gemini）；
2. 上游错误保持真实语义：429=该账号该模型额度耗尽已切号、403/5xx=网络类故障；
3. 对未知的 OpenAI 参数保持宽容（忽略而不是 400），提升第三方客户端兼容性。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

from aistudio_api.api.response_models import GeminiGenerateContentResponse
from aistudio_api.api.schemas import (
    GeminiContent,
    GeminiFunctionCall,
    GeminiGenerateContentRequest,
    GeminiGenerationConfig,
    GeminiInlineData,
    GeminiPart,
    GeminiTool,
)
from aistudio_api.config import DEFAULT_TEXT_MODEL
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("openai.compat")

EMPTY_FALLBACK_TEXT = (
    "（上游这次没有返回内容：常见于模型侧安全拦截或空候选。"
    "若开启了自动重试，网关已按设定次数重试；若仍为空请直接重发，或改用 -假流式 变体/其他模型。）"
)

# 明确属于 Google 家族的模型标识片段：命中则原样透传给上游
GOOGLE_MODEL_HINTS: tuple[str, ...] = (
    "gemini",
    "gemma",
    "veo",
    "imagen",
    "hydrogen",
    "helium",
    "argon",
    "carbon",
    "neon",
    "learnlm",
    "deep-research",
    "omni",
    "nano-banana",
    "lyria",
    "antigravity",
    "robotics",
    "maas",
)

GEMINI_TO_OPENAI_FINISH_REASON: dict[str, str] = {
    "STOP": "stop",
    "FINISH_REASON_UNSPECIFIED": "stop",
    "MAX_TOKENS": "length",
    # 上游安全拦截不向客户端暴露成 content_filter：OpenAI 协议客户端（含 Codex/DSH 这类
    # 代理壳）会把 content_filter 当成硬失败直接中断整轮对话，而网关随后已经用
    # 「非流式补偿重试 + 兜底提示」把内容补上，所以统一回落成 stop。
    "SAFETY": "stop",
    "RECITATION": "stop",
    "BLOCKLIST": "stop",
    "PROHIBITED_CONTENT": "stop",
    "SPII": "stop",
    "IMAGE_SAFETY": "stop",
    "IMAGE_PROHIBITED_CONTENT": "stop",
    "IMAGE_RECITATION": "stop",
    "LANGUAGE": "stop",
    "OTHER": "stop",
    "MALFORMED_FUNCTION_CALL": "stop",
    "UNEXPECTED_TOOL_CALL": "stop",
    "TOO_MANY_TOOL_CALLS": "stop",
    "NO_IMAGE": "stop",
    "MISSING_THOUGHT_SIGNATURE": "stop",
}

OPENAI_STATUS_TO_ERROR_TYPE: dict[int, str] = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "invalid_request_error",
    422: "invalid_request_error",
    429: "rate_limit_error",
    500: "server_error",
    502: "api_error",
    503: "service_unavailable",
    504: "timeout_error",
}


def resolve_model_id(raw_model: str | None) -> str:
    """把客户端传入的模型名解析为候选的上游模型 ID。

    - 形如 ``models/gemini-x`` 去掉 ``models/`` 前缀；
    - 命中 ``model_aliases.mapping``（如 ``gpt-4o`` → ``gemini-3.8-flash``）直接替换；
    - Google 家族模型原样保留，交给上游列表校验；
    - 其余未知名称回落到 ``model_aliases.fallback``（默认 ``gemini-flash-latest``）。
    """
    raw = (raw_model or "").strip()
    if raw.startswith("models/"):
        raw = raw.removeprefix("models/")
    if not raw:
        return DEFAULT_TEXT_MODEL
    lowered = raw.lower()

    try:
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_model_aliases,
        )

        alias_cfg = get_configured_model_aliases()
    except Exception:
        alias_cfg = {}
    mapping = alias_cfg.get("mapping") if isinstance(alias_cfg, dict) else None
    if isinstance(mapping, dict):
        for key, value in mapping.items():
            if str(key).removeprefix("models/").lower() == lowered:
                target = str(value).removeprefix("models/")
                logger.info("模型名别名替换: %s -> %s", raw, target)
                return target

    if any(hint in lowered for hint in GOOGLE_MODEL_HINTS):
        return raw

    fallback = ""
    if isinstance(alias_cfg, dict):
        fallback = str(alias_cfg.get("fallback") or "").strip()
    fallback = fallback or DEFAULT_TEXT_MODEL
    logger.info("模型名不在已知范围，回退: %s -> %s", raw, fallback)
    return fallback


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return default


def _parse_data_url(url: str) -> tuple[str, str] | None:
    """解析 ``data:image/png;base64,xxx`` → (mime, base64)。"""
    if not url.startswith("data:"):
        return None
    header, _, payload = url.partition(",")
    if not payload:
        return None
    mime = header.removeprefix("data:").split(";", 1)[0] or "image/png"
    return mime, payload


_MD_DATA_IMAGE_RE = re.compile(
    r"!\[[^\]]*\]\((data:image/[a-zA-Z0-9.+_-]+;base64,[A-Za-z0-9+/=\s]+)\)"
)


def _split_markdown_data_images(text: str) -> list[GeminiPart]:
    """将文本中嵌入的 Markdown data:image base64 图片拆分为文本 + inlineData 分片，避免发回上游时撑爆文本上下文。"""
    if "data:image/" not in text or "![" not in text:
        return [GeminiPart(text=text)] if text else []
    parts: list[GeminiPart] = []
    pos = 0
    for match in _MD_DATA_IMAGE_RE.finditer(text):
        before = text[pos : match.start()]
        if before:
            parts.append(GeminiPart(text=before))
        raw_uri = re.sub(r"\s+", "", match.group(1))
        parsed = _parse_data_url(raw_uri)
        if parsed is not None:
            mime, b64 = parsed
            parts.append(
                GeminiPart(inlineData=GeminiInlineData(mimeType=mime, data=b64))
            )
        else:
            parts.append(GeminiPart(text=match.group(0)))
        pos = match.end()
    tail = text[pos:]
    if tail:
        parts.append(GeminiPart(text=tail))
    return parts


def _content_parts_from_openai(content: Any) -> list[GeminiPart]:
    """把 OpenAI 的 content（字符串或多模态数组）转换为 Gemini Part 列表。"""
    parts: list[GeminiPart] = []
    if isinstance(content, str):
        if content:
            parts.extend(_split_markdown_data_images(content))
        return parts
    for item in _as_list(content):
        if isinstance(item, str):
            if item:
                parts.extend(_split_markdown_data_images(item))
            continue
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type") or "").strip().lower()
        if item_type in (
            "text",
            "input_text",
            "output_text",
            "summary_text",
            "refusal",
        ):
            text = (
                item.get("text")
                if item.get("text") is not None
                else item.get("refusal")
            )
            if isinstance(text, str) and text:
                parts.extend(_split_markdown_data_images(text))
        elif item_type in ("image_url", "input_image", "image"):
            # 优先支持 MCP 图片块格式：{"type": "image", "data": "<b64>", "mimeType": "image/png"}
            raw_b64 = item.get("data")
            if isinstance(raw_b64, str) and raw_b64.strip():
                stripped_b64 = raw_b64.strip()
                parsed_b64 = _parse_data_url(stripped_b64)
                if parsed_b64 is not None:
                    mime, b64 = parsed_b64
                else:
                    mime = (
                        str(
                            item.get("mimeType") or item.get("mime_type") or "image/png"
                        ).strip()
                        or "image/png"
                    )
                    b64 = stripped_b64
                parts.append(
                    GeminiPart(inlineData=GeminiInlineData(mimeType=mime, data=b64))
                )
                continue
            raw = item.get("image_url")
            url = ""
            if isinstance(raw, dict):
                url = str(raw.get("url") or "")
            elif isinstance(raw, str):
                url = raw
            if not url:
                url = str(item.get("url") or "")
            if not url:
                continue
            parsed = _parse_data_url(url)
            if parsed is not None:
                mime, b64 = parsed
                parts.append(
                    GeminiPart(inlineData=GeminiInlineData(mimeType=mime, data=b64))
                )
            else:
                from aistudio_api.api.schemas import GeminiFileData

                parts.append(GeminiPart(fileData=GeminiFileData(fileUri=url)))
        elif item_type == "input_audio":
            audio_box = (
                item.get("input_audio")
                if isinstance(item.get("input_audio"), dict)
                else item
            )
            raw_data = str(audio_box.get("data") or "").strip()
            raw_fmt = str(audio_box.get("format") or "wav").strip().lower()
            if not raw_data:
                raise ValueError("input_audio 缺少音频 data 字段")
            parsed = _parse_data_url(raw_data)
            if parsed is not None:
                mime, b64 = parsed
            else:
                audio_mime_map = {
                    "wav": "audio/wav",
                    "mp3": "audio/mpeg",
                    "mpeg": "audio/mpeg",
                    "ogg": "audio/ogg",
                    "flac": "audio/flac",
                    "aac": "audio/aac",
                    "m4a": "audio/mp4",
                    "mp4": "audio/mp4",
                    "webm": "audio/webm",
                    "pcm": "audio/L16",
                }
                mime = audio_mime_map.get(raw_fmt, f"audio/{raw_fmt or 'wav'}")
                b64 = raw_data
            parts.append(
                GeminiPart(inlineData=GeminiInlineData(mimeType=mime, data=b64))
            )
        elif item_type in ("file", "input_file"):
            file_box = item.get("file") if isinstance(item.get("file"), dict) else item
            file_data = str(file_box.get("file_data") or "").strip()
            file_url = str(
                file_box.get("file_url") or item.get("file_url") or ""
            ).strip()
            file_id = str(file_box.get("file_id") or item.get("file_id") or "").strip()
            filename = str(
                file_box.get("filename") or item.get("filename") or ""
            ).strip()
            mime_hint = str(
                file_box.get("mime_type") or item.get("mime_type") or ""
            ).strip()
            if file_data:
                parsed = _parse_data_url(file_data)
                if parsed is not None:
                    mime, b64 = parsed
                else:
                    import mimetypes

                    guessed = mimetypes.guess_type(filename)[0] if filename else None
                    mime = mime_hint or guessed or "application/octet-stream"
                    b64 = file_data
                parts.append(
                    GeminiPart(inlineData=GeminiInlineData(mimeType=mime, data=b64))
                )
            elif file_url:
                from aistudio_api.api.schemas import GeminiFileData

                parts.append(GeminiPart(fileData=GeminiFileData(fileUri=file_url)))
            elif file_id:
                raise ValueError(
                    "不支持仅传 file_id 的文件附件，请改用 base64 file_data 或 file_url"
                )
            else:
                raise ValueError("file/input_file 缺少 file_data 或 file_url 字段")
        elif item_type in ("audio_url", "audio", "document"):
            raise ValueError(f"不支持的内容附件类型: {item_type}")
        elif item_type:
            # 兼容各类客户端可能附带的非附件块（如 thinking / redacted_thinking / tool_use / video_url 等）：
            # 记警告日志并跳过，避免把原本可用的请求直接拒成 400。
            logger.warning("忽略不支持的内容块类型: type=%s", item_type)
            continue
    return parts


def _tool_call_name_map(messages: list[dict[str, Any]]) -> dict[str, str]:
    """收集 tool_call_id → function name 映射，供 tool 结果消息回填函数名。"""
    mapping: dict[str, str] = {}
    for msg in messages:
        for call in _as_list(msg.get("tool_calls")):
            if not isinstance(call, dict):
                continue
            call_id = str(call.get("id") or "")
            func = (
                call.get("function") if isinstance(call.get("function"), dict) else {}
            )
            name = str(func.get("name") or (call.get("name") or ""))
            if call_id and name:
                mapping[call_id] = name
    return mapping


_MAX_SCHEMA_DEPTH = 32


def sanitize_json_schema_for_gemini(schema: Any, *, _depth: int = 0) -> Any:
    """递归清洗 OpenAI / Zod 工具或结构化输出 JSON Schema，使其兼容 Gemini 协议校验。

    - 仅在调用方传入 ``tools`` / ``functions`` / ``response_format.json_schema`` / ``text.format`` 时执行，
      普通聊天请求完全不触发，零流式延迟开销；
    - 剔除 Gemini 明确拒收的空字符串 enum（``enum[0]: cannot be empty``）与全空 enum 键；
      若 enum / const 含 ``null``，转为 ``nullable: True``；非空 ``const`` 降级为单值 ``enum``；
    - 剔除空 ``required: []`` 与非字符串项，剔除 ``$schema`` / ``$id`` / ``$comment`` 及布尔 ``additionalProperties``；
      保留 ``$defs`` / ``definitions`` 以便后续 ``encode_schema_to_wire`` 展开 ``$ref``，并完整保留 ``properties`` 内任意参数名；
    - 遇到 ``type: "array"``（含 ``["array", "null"]``）但缺失 ``items`` 时，优先从 ``prefixItems[0]`` 推断，
      否则自动补齐 ``{"type": "string"}``，避免 400 ``items: missing field``。
    - 始终返回新结构，绝不原地污染调用方 payload。
    """
    if _depth > _MAX_SCHEMA_DEPTH:
        raise ValueError(
            f"JSON Schema nesting depth exceeds maximum limit ({_MAX_SCHEMA_DEPTH})"
        )
    if isinstance(schema, list):
        return [
            sanitize_json_schema_for_gemini(item, _depth=_depth + 1) for item in schema
        ]
    if not isinstance(schema, dict):
        return schema

    out: dict[str, Any] = {}
    inferred_nullable = False
    for k, v in schema.items():
        if k in ("$schema", "$id", "$comment"):
            continue
        if k == "additionalProperties":
            if isinstance(v, dict):
                out[k] = sanitize_json_schema_for_gemini(v, _depth=_depth + 1)
            continue
        if k in ("properties", "$defs", "definitions") and isinstance(v, dict):
            props = {
                str(pk): sanitize_json_schema_for_gemini(pv, _depth=_depth + 1)
                for pk, pv in v.items()
                if isinstance(pk, str) and pk
            }
            if props or k != "properties":
                out[k] = props
            continue
        if k == "const":
            if v is None:
                inferred_nullable = True
            elif (
                isinstance(v, (str, int, float, bool))
                and not (isinstance(v, str) and v == "")
                and "enum" not in out
            ):
                out["enum"] = [v]
            continue
        if k == "enum":
            if not isinstance(v, list):
                continue
            values: list[Any] = []
            for item in v:
                if item is None:
                    inferred_nullable = True
                    continue
                if isinstance(item, str) and item == "":
                    continue
                values.append(sanitize_json_schema_for_gemini(item, _depth=_depth + 1))
            if values:
                out["enum"] = values
            continue
        if k == "required":
            if isinstance(v, list):
                req_vals = [item for item in v if isinstance(item, str) and item]
                if req_vals:
                    out["required"] = req_vals
            continue
        if k in (
            "anyOf",
            "oneOf",
            "allOf",
            "any_of",
            "one_of",
            "all_of",
        ) and isinstance(v, list):
            out[k] = [
                sanitize_json_schema_for_gemini(sub, _depth=_depth + 1) for sub in v
            ]
        elif k in ("not", "not_") and isinstance(v, dict):
            out[k] = sanitize_json_schema_for_gemini(v, _depth=_depth + 1)
        elif k in ("prefixItems", "prefix_items") and isinstance(v, list):
            out[k] = [
                sanitize_json_schema_for_gemini(sub, _depth=_depth + 1) for sub in v
            ]
        elif k == "items":
            if isinstance(v, dict):
                out[k] = sanitize_json_schema_for_gemini(v, _depth=_depth + 1)
            elif isinstance(v, list):
                first_dict = next((sub for sub in v if isinstance(sub, dict)), None)
                out[k] = (
                    sanitize_json_schema_for_gemini(first_dict, _depth=_depth + 1)
                    if first_dict is not None
                    else {"type": "string"}
                )
            elif v is True:
                out[k] = {"type": "object"}
            else:
                out[k] = {"type": "string"}
        else:
            out[k] = v

    if inferred_nullable and "nullable" not in out:
        out["nullable"] = True

    raw_type = out.get("type")
    is_array = (isinstance(raw_type, str) and raw_type.strip().lower() == "array") or (
        isinstance(raw_type, list)
        and any(isinstance(t, str) and t.strip().lower() == "array" for t in raw_type)
    )

    if is_array:
        cur_items = out.get("items")
        if not isinstance(cur_items, dict):
            prefix = out.get("prefixItems") or out.get("prefix_items")
            first_prefix = (
                next((sub for sub in prefix if isinstance(sub, dict)), None)
                if isinstance(prefix, list)
                else None
            )
            out["items"] = (
                sanitize_json_schema_for_gemini(first_prefix, _depth=_depth + 1)
                if first_prefix is not None
                else {"type": "string"}
            )
    return out


def _convert_tools(
    payload: dict[str, Any],
) -> tuple[list[GeminiTool] | None, dict[str, Any] | None]:
    """OpenAI tools / tool_choice → Gemini tools / toolConfig。"""
    declarations: list[dict[str, Any]] = []
    for tool in _as_list(payload.get("tools")):
        if not isinstance(tool, dict):
            continue
        func = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(func.get("name") or "")
        if not name:
            continue
        decl: dict[str, Any] = {"name": name}
        desc = func.get("description")
        if isinstance(desc, str) and desc:
            decl["description"] = desc
        params = func.get("parameters")
        if isinstance(params, dict) and params:
            decl["parameters"] = sanitize_json_schema_for_gemini(params)
        declarations.append(decl)

    # legacy functions 字段
    for func in _as_list(payload.get("functions")):
        if not isinstance(func, dict):
            continue
        name = str(func.get("name") or "")
        if not name:
            continue
        decl = {"name": name}
        if isinstance(func.get("description"), str):
            decl["description"] = func["description"]
        if isinstance(func.get("parameters"), dict):
            decl["parameters"] = sanitize_json_schema_for_gemini(func["parameters"])
        declarations.append(decl)

    tools: list[GeminiTool] | None = (
        [GeminiTool(functionDeclarations=declarations)] if declarations else None
    )

    tool_config: dict[str, Any] | None = None
    choice = payload.get("tool_choice")
    if tools is not None and choice is not None:
        if isinstance(choice, str):
            mode = {
                "auto": "AUTO",
                "none": "NONE",
                "required": "ANY",
                "any": "ANY",
            }.get(choice.strip().lower())
            if mode:
                tool_config = {"functionCallingConfig": {"mode": mode}}
        elif isinstance(choice, dict):
            func = (
                choice.get("function")
                if isinstance(choice.get("function"), dict)
                else choice
            )
            name = str(func.get("name") or "")
            if name:
                tool_config = {
                    "functionCallingConfig": {
                        "mode": "ANY",
                        "allowedFunctionNames": [name],
                    }
                }
    return tools, tool_config


def _convert_response_format(payload: dict[str, Any]) -> dict[str, Any]:
    """OpenAI response_format → Gemini responseMimeType / responseSchema。"""
    fmt = payload.get("response_format")
    if isinstance(fmt, str):
        if fmt.strip().lower() == "json_object":
            return {"responseMimeType": "application/json"}
        return {}
    if not isinstance(fmt, dict):
        return {}
    fmt_type = str(fmt.get("type") or "").strip().lower()
    if fmt_type == "json_object":
        return {"responseMimeType": "application/json"}
    if fmt_type == "json_schema":
        schema_obj = (
            fmt.get("json_schema") if isinstance(fmt.get("json_schema"), dict) else fmt
        )
        schema = schema_obj.get("schema")
        result: dict[str, Any] = {"responseMimeType": "application/json"}
        if isinstance(schema, dict) and schema:
            result["responseSchema"] = sanitize_json_schema_for_gemini(schema)
        return result
    return {}


def _normalize_openai_effort(raw: Any) -> str | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return {
            0: "none",
            1: "low",
            2: "medium",
            3: "high",
            4: "minimal",
            5: "xhigh",
            6: "xhigh",
        }.get(raw, str(raw))
    if not isinstance(raw, str):
        return None
    label = raw.strip().lower()
    if not label or label in ("auto", "dynamic", "default"):
        return None
    if label == "none":
        return "low"
    if label in (
        "xhigh",
        "extra_high",
        "extra-high",
        "extra high",
        "max",
        "very_high",
        "very-high",
    ):
        return "xhigh"
    return label


def _coerce_int_param(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped and (
            stripped.isdigit() or (stripped[0] in "+-" and stripped[1:].isdigit())
        ):
            return int(stripped)
    return None


def _extract_thinking_params(
    payload: dict[str, Any],
) -> tuple[dict[str, Any] | list[Any] | None, str | None]:
    """从 OpenAI 及常见兼容扩展字段中提取思考强度配置。

    兼容：
    - ``reasoning_effort`` / ``reasoningEffort``（含 ``xhigh``/``max`` 映射为 ``high``，``auto``/``dynamic`` 留空交由上游默认）
    - ``reasoning`` 对象（``{"effort": ...}`` / ``{"max_tokens": ...}`` / ``{"budget_tokens": ...}`` / ``{"enabled": false}``）
    - ``thinking`` 对象/布尔/字符串（Anthropic / DeepSeek 风格：``{"type": "enabled", "budget_tokens": ...}`` 等）
    - 顶层或嵌套在 ``google`` / ``generationConfig`` / ``extra_body`` 下的
      ``thinkingConfig`` / ``thinking_config`` / ``thinkingLevel`` / ``thinking_level`` / ``thinkingBudget`` / ``thinking_budget``
    """
    containers: list[dict[str, Any]] = [payload]
    for key in ("generationConfig", "generation_config", "google"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            containers.append(nested)
    extra_body = payload.get("extra_body")
    if isinstance(extra_body, dict):
        containers.append(extra_body)
        for key in ("generationConfig", "generation_config", "google"):
            nested = extra_body.get(key)
            if isinstance(nested, dict):
                containers.append(nested)

    thinking_config: dict[str, Any] | list[Any] | None = None
    effort: str | None = None

    for box in containers:
        raw_tc = box.get("thinkingConfig")
        if raw_tc is None:
            raw_tc = box.get("thinking_config")
        if isinstance(raw_tc, list):
            return list(raw_tc), None
        if isinstance(raw_tc, dict):
            tc = dict(raw_tc)
            if "budget_tokens" in tc and not any(
                k in tc for k in ("thinkingBudget", "thinking_budget", "budget")
            ):
                tc["thinkingBudget"] = tc["budget_tokens"]
            raw_tc_effort = tc.get("effort")
            if raw_tc_effort is not None and not any(
                k in tc for k in ("thinkingLevel", "thinking_level", "level")
            ):
                mapped = _normalize_openai_effort(raw_tc_effort)
                if mapped is not None:
                    tc["thinkingLevel"] = mapped
            raw_tc_level = tc.get(
                "thinkingLevel", tc.get("thinking_level", tc.get("level"))
            )
            if isinstance(raw_tc_level, str):
                mapped = _normalize_openai_effort(raw_tc_level)
                if mapped is None:
                    tc.pop("thinkingLevel", None)
                    tc.pop("thinking_level", None)
                    tc.pop("level", None)
                else:
                    tc["thinkingLevel"] = mapped
            thinking_config = tc
            break

    if thinking_config is None:
        tc_built: dict[str, Any] = {}
        for box in containers:
            raw_level = box.get("thinkingLevel")
            if raw_level is None:
                raw_level = box.get("thinking_level")
            if raw_level is not None and "thinkingLevel" not in tc_built:
                mapped = _normalize_openai_effort(raw_level)
                if mapped is not None:
                    tc_built["thinkingLevel"] = mapped
            raw_budget = box.get("thinkingBudget")
            if raw_budget is None:
                raw_budget = box.get("thinking_budget")
            budget = _coerce_int_param(raw_budget)
            if budget is not None and "thinkingBudget" not in tc_built:
                tc_built["thinkingBudget"] = budget
        if tc_built:
            thinking_config = tc_built

    if thinking_config is None:
        for box in containers:
            raw_thinking = box.get("thinking")
            if isinstance(raw_thinking, bool):
                if raw_thinking is False:
                    thinking_config = {"thinkingLevel": "NONE"}
                    break
            elif isinstance(raw_thinking, str):
                mapped = _normalize_openai_effort(raw_thinking)
                if mapped is not None:
                    effort = mapped
                    break
            elif isinstance(raw_thinking, dict):
                t_type = str(raw_thinking.get("type") or "").strip().lower()
                t_enabled = raw_thinking.get("enabled")
                if t_type == "disabled" or t_enabled is False:
                    thinking_config = {"thinkingLevel": "NONE"}
                    break
                t_level = _normalize_openai_effort(
                    raw_thinking.get("thinkingLevel")
                    or raw_thinking.get("thinking_level")
                    or raw_thinking.get("level")
                    or raw_thinking.get("effort")
                )
                t_budget = _coerce_int_param(
                    raw_thinking.get("budget_tokens")
                    if raw_thinking.get("budget_tokens") is not None
                    else raw_thinking.get(
                        "thinkingBudget",
                        raw_thinking.get("thinking_budget", raw_thinking.get("budget")),
                    )
                )
                tc_from_thinking: dict[str, Any] = {}
                if t_level is not None:
                    tc_from_thinking["thinkingLevel"] = t_level
                if t_budget is not None:
                    tc_from_thinking["thinkingBudget"] = t_budget
                if tc_from_thinking:
                    tc_from_thinking.setdefault("includeThoughts", True)
                    thinking_config = tc_from_thinking
                    break

    if thinking_config is None and effort is None:
        for box in containers:
            raw_reasoning = box.get("reasoning")
            if isinstance(raw_reasoning, str):
                mapped = _normalize_openai_effort(raw_reasoning)
                if mapped is not None:
                    effort = mapped
                    break
            elif isinstance(raw_reasoning, dict):
                if raw_reasoning.get("enabled") is False:
                    thinking_config = {"thinkingLevel": "NONE"}
                    break
                r_budget = _coerce_int_param(
                    raw_reasoning.get("max_tokens")
                    if raw_reasoning.get("max_tokens") is not None
                    else raw_reasoning.get("budget_tokens")
                )
                r_effort = _normalize_openai_effort(raw_reasoning.get("effort"))
                if r_budget is not None:
                    tc_from_reasoning: dict[str, Any] = {"thinkingBudget": r_budget}
                    if r_effort is not None:
                        tc_from_reasoning["thinkingLevel"] = r_effort
                    thinking_config = tc_from_reasoning
                    break
                if r_effort is not None:
                    effort = r_effort
                    break

    if effort is None:
        for box in containers:
            raw_effort = box.get("reasoning_effort")
            if raw_effort is None:
                raw_effort = box.get("reasoningEffort")
            mapped = _normalize_openai_effort(raw_effort)
            if mapped is not None:
                effort = mapped
                break

    return thinking_config, effort


def openai_request_to_gemini(
    payload: dict[str, Any], model_id: str
) -> GeminiGenerateContentRequest:
    """把 OpenAI Chat Completions 请求翻译为 Gemini generateContent 请求。"""
    logger.debug(
        "OpenAI→Gemini 转换: 请求模型=%s, 解析模型=%s",
        payload.get("model"),
        model_id,
    )
    messages = [m for m in _as_list(payload.get("messages")) if isinstance(m, dict)]
    call_names = _tool_call_name_map(messages)

    system_parts: list[GeminiPart] = []
    contents: list[GeminiContent] = []

    for msg in messages:
        role = str(msg.get("role") or "user").strip().lower()
        if role in ("system", "developer"):
            system_parts.extend(_content_parts_from_openai(msg.get("content")))
            continue

        if role in ("tool", "function"):
            call_id = str(msg.get("tool_call_id") or msg.get("id") or "")
            name = str(msg.get("name") or call_names.get(call_id) or "tool")
            raw_content = msg.get("content")
            media_parts: list[GeminiPart] = []
            text_chunks: list[str] = []

            def _split_tool_items(
                items: list[Any],
            ) -> tuple[list[str], list[GeminiPart]]:
                t_list: list[str] = []
                m_list: list[GeminiPart] = []
                for it in items:
                    if isinstance(it, str):
                        if it:
                            t_list.append(it)
                        continue
                    if not isinstance(it, dict):
                        t_list.append(json.dumps(it, ensure_ascii=False))
                        continue
                    itype = str(it.get("type") or "").strip().lower()
                    if itype in (
                        "image_url",
                        "input_image",
                        "image",
                        "input_audio",
                        "file",
                        "input_file",
                    ):
                        converted = _content_parts_from_openai([it])
                        m_list.extend(converted)
                    elif itype in ("text", "input_text", "output_text"):
                        tv = it.get("text")
                        if isinstance(tv, str) and tv:
                            t_list.append(tv)
                    else:
                        t_list.append(json.dumps(it, ensure_ascii=False))
                return t_list, m_list

            parsed: Any
            if isinstance(raw_content, list):
                text_chunks, media_parts = _split_tool_items(raw_content)
                if media_parts:
                    joined = "\n".join(text_chunks).strip()
                    parsed = {"result": joined or "(image attached)"}
                else:
                    text = json.dumps(raw_content, ensure_ascii=False)
                    parsed = raw_content
            else:
                if isinstance(raw_content, str):
                    text = raw_content
                else:
                    text = json.dumps(raw_content, ensure_ascii=False)
                try:
                    parsed = (
                        json.loads(text)
                        if text.strip().startswith(("{", "["))
                        else text
                    )
                except Exception:
                    parsed = text
                if isinstance(parsed, list):
                    t_c, m_c = _split_tool_items(parsed)
                    if m_c:
                        media_parts.extend(m_c)
                        joined = "\n".join(t_c).strip()
                        parsed = {"result": joined or "(image attached)"}
                elif isinstance(parsed, dict) and isinstance(
                    parsed.get("content"), list
                ):
                    # 兼容 MCP CallToolResult 包装对象：{"content": [{"type": "image", ...}], "isError": false}
                    t_c, m_c = _split_tool_items(parsed["content"])
                    if m_c:
                        media_parts.extend(m_c)
                        joined = "\n".join(t_c).strip()
                        parsed = {
                            **{k: v for k, v in parsed.items() if k != "content"},
                            "result": joined or "(image attached)",
                        }
            from aistudio_api.api.schemas import GeminiFunctionResponse

            fr = GeminiFunctionResponse(
                name=name,
                response=parsed if isinstance(parsed, dict) else {"result": parsed},
                id=call_id or None,
            )
            tool_turn_parts: list[GeminiPart] = [GeminiPart(functionResponse=fr)]
            if media_parts:
                tool_turn_parts.extend(media_parts)
            contents.append(GeminiContent(role="user", parts=tool_turn_parts))
            continue

        parts = _content_parts_from_openai(msg.get("content"))
        for call in _as_list(msg.get("tool_calls")):
            if not isinstance(call, dict):
                continue
            func = (
                call.get("function") if isinstance(call.get("function"), dict) else {}
            )
            name = str(func.get("name") or call.get("name") or "unknown")
            raw_args = func.get("arguments")
            if isinstance(raw_args, str):
                try:
                    args: Any = json.loads(raw_args) if raw_args.strip() else {}
                except Exception:
                    args = {"raw": raw_args}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = {}
            parts.append(
                GeminiPart(
                    functionCall=GeminiFunctionCall(
                        name=name,
                        args=args,
                        id=str(call.get("id") or "") or None,
                    )
                )
            )

        gemini_role = "model" if role == "assistant" else "user"
        if not parts:
            continue
        contents.append(GeminiContent(role=gemini_role, parts=parts))

    if not contents:
        raise ValueError("messages 不能为空，至少需要一条 user 消息")

    # 合并连续的相同角色轮次，兼容部分客户端把 assistant 拆成多条消息的写法
    merged: list[GeminiContent] = []
    for content in contents:
        if merged and merged[-1].role == content.role:
            merged[-1].parts.extend(content.parts)
        else:
            merged.append(content)

    # Google MakerSuite 严格禁止请求以 model 轮次结尾（否则报 HTTP 400:
    # "Requests ending with a model turn are not supported."）。
    # 当酒馆等客户端发起重试、继续生成或带 assistant 预填充时，末尾往往是 model，
    # 自动补一条轻量 user 续写轮次即可兼容。
    if merged and merged[-1].role == "model":
        merged.append(GeminiContent(role="user", parts=[GeminiPart(text="请继续。")]))

    generation: dict[str, Any] = {}
    raw_temp = payload.get("temperature")
    if isinstance(raw_temp, (int, float)) and not isinstance(raw_temp, bool):
        generation["temperature"] = float(raw_temp)
    raw_top_p = payload.get("top_p")
    if isinstance(raw_top_p, (int, float)) and not isinstance(raw_top_p, bool):
        generation["topP"] = float(raw_top_p)
    max_tokens = payload.get("max_completion_tokens")
    if not isinstance(max_tokens, int) or isinstance(max_tokens, bool):
        max_tokens = payload.get("max_tokens")
    if (
        isinstance(max_tokens, int)
        and not isinstance(max_tokens, bool)
        and max_tokens > 0
    ):
        generation["maxOutputTokens"] = max_tokens
    raw_top_k = payload.get("top_k")
    if isinstance(raw_top_k, int) and not isinstance(raw_top_k, bool):
        generation["topK"] = int(raw_top_k)
    raw_seed = payload.get("seed")
    if isinstance(raw_seed, int) and not isinstance(raw_seed, bool):
        generation["seed"] = int(raw_seed)
    raw_pres = payload.get("presence_penalty")
    if isinstance(raw_pres, (int, float)) and not isinstance(raw_pres, bool):
        generation["presencePenalty"] = float(raw_pres)
    raw_freq = payload.get("frequency_penalty")
    if isinstance(raw_freq, (int, float)) and not isinstance(raw_freq, bool):
        generation["frequencyPenalty"] = float(raw_freq)

    stop = payload.get("stop")
    if isinstance(stop, str) and stop:
        generation["stopSequences"] = [stop]
    elif isinstance(stop, list):
        stops = [
            str(s)
            for s in stop
            if isinstance(s, (str, int, float)) and not isinstance(s, bool) and str(s)
        ]
        if stops:
            generation["stopSequences"] = stops

    generation.update(_convert_response_format(payload))

    thinking_config, effort = _extract_thinking_params(payload)
    if thinking_config is not None:
        generation["thinkingConfig"] = thinking_config
    if effort is not None:
        generation["reasoningEffort"] = effort

    # OpenAI Chat 接口不会主动带 responseModalities；生图模型默认按 TEXT+IMAGE 输出模态请求上游
    try:
        from aistudio_api.infrastructure.gateway.model_defaults import (
            resolve_model_defaults,
        )

        lower_id = model_id.lower()
        is_image = (
            resolve_model_defaults(model_id).is_image_model
            or "image" in lower_id
            or "imagen" in lower_id
            or "nano-banana" in lower_id
        )
        if is_image and "responseModalities" not in generation:
            generation["responseModalities"] = ["TEXT", "IMAGE"]
        if is_image:
            from aistudio_api.application.enhancements import (
                normalize_image_aspect_ratio,
                normalize_image_size,
            )

            extra_body = (
                payload.get("extra_body")
                if isinstance(payload.get("extra_body"), dict)
                else {}
            )
            google_box = (
                extra_body.get("google")
                if isinstance(extra_body.get("google"), dict)
                else {}
            )
            img_box = None
            for box in (payload, extra_body, google_box):
                cand = box.get("imageConfig") or box.get("image_config")
                if isinstance(cand, dict):
                    img_box = cand
                    break
            raw_ratio = (
                (img_box or {}).get("aspectRatio")
                or (img_box or {}).get("aspect_ratio")
                or payload.get("aspect_ratio")
                or payload.get("aspectRatio")
            )
            raw_size = (
                (img_box or {}).get("imageSize")
                or (img_box or {}).get("image_size")
                or payload.get("image_size")
                or payload.get("imageSize")
            )
            norm_ratio = normalize_image_aspect_ratio(raw_ratio)
            norm_size = normalize_image_size(raw_size)
            img_out: dict[str, str] = {}
            if norm_ratio is not None:
                img_out["aspectRatio"] = norm_ratio
            if norm_size is not None:
                img_out["imageSize"] = norm_size
            if img_out:
                generation["imageConfig"] = img_out
    except Exception:
        pass

    tools, tool_config = _convert_tools(payload)

    return GeminiGenerateContentRequest(
        contents=merged,
        systemInstruction=(GeminiContent(parts=system_parts) if system_parts else None),
        tools=tools,
        toolConfig=tool_config,
        generationConfig=GeminiGenerationConfig(**generation) if generation else None,
    )


def _usage_to_openai(
    usage: dict[str, Any] | None, *, include_reasoning: bool = True
) -> dict[str, Any] | None:
    if not usage:
        return None
    prompt_tokens = int(
        usage.get("promptTokenCount") or usage.get("prompt_tokens") or 0
    )
    completion_tokens = int(
        usage.get("candidatesTokenCount") or usage.get("completion_tokens") or 0
    )
    reasoning_tokens = int(
        usage.get("thoughtsTokenCount") or usage.get("reasoning_tokens") or 0
    )
    total_tokens = int(usage.get("totalTokenCount") or usage.get("total_tokens") or 0)
    if total_tokens == 0:
        total_tokens = prompt_tokens + completion_tokens
    cached = usage.get("cachedContentTokenCount") or usage.get("cached_tokens")
    payload: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }
    if include_reasoning and reasoning_tokens:
        payload["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    if isinstance(cached, int) and not isinstance(cached, bool):
        payload["prompt_tokens_details"] = {"cached_tokens": cached}
    return payload


def _inline_data_to_markdown(mime_type: str, data: str) -> str:
    """把 Gemini inlineData（图片/音频/视频）格式化为 OpenAI 客户端可直接渲染的文本。"""
    mime = (mime_type or "application/octet-stream").strip()
    lowered = mime.lower()
    data_uri = f"data:{mime};base64,{data}"
    if lowered.startswith("image/"):
        return f"![image]({data_uri})"
    if lowered.startswith("audio/"):
        return f'<audio controls src="{data_uri}"></audio>'
    if lowered.startswith("video/"):
        return f'<video controls src="{data_uri}"></video>'
    return f"[media]({data_uri})"


def gemini_response_to_openai(
    resp: GeminiGenerateContentResponse,
    *,
    requested_model: str,
    include_usage: bool = True,
) -> dict[str, Any]:
    """把 Gemini 非流式响应翻译为 OpenAI ``chat.completion``。"""
    text_chunks: list[str] = []
    reasoning_chunks: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    media_markdowns: list[str] = []

    candidate = resp.candidates[0] if resp.candidates else None
    for part in candidate.content.parts if candidate is not None else []:
        if part.text:
            if getattr(part, "thought", False):
                reasoning_chunks.append(part.text)
            else:
                text_chunks.append(part.text)
        if part.functionCall is not None:
            args = part.functionCall.args
            if args is None:
                args = {}
            arguments = (
                args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
            )
            tool_calls.append(
                {
                    "id": part.functionCall.id or f"call_{uuid.uuid4().hex[:16]}",
                    "type": "function",
                    "function": {
                        "name": part.functionCall.name,
                        "arguments": arguments,
                    },
                }
            )
        if part.inlineData is not None and part.inlineData.data:
            if getattr(part, "thought", False):
                continue
            media_markdowns.append(
                _inline_data_to_markdown(part.inlineData.mimeType, part.inlineData.data)
            )

    finish_raw = (candidate.finishReason or "STOP") if candidate is not None else "STOP"
    finish_reason = GEMINI_TO_OPENAI_FINISH_REASON.get(str(finish_raw).upper(), "stop")
    if tool_calls and finish_reason == "stop":
        finish_reason = "tool_calls"

    text_body = "".join(text_chunks)
    if media_markdowns:
        media_block = "\n\n".join(media_markdowns)
        content = f"{text_body}\n\n{media_block}" if text_body.strip() else media_block
    else:
        content = text_body
    message: dict[str, Any] = {
        "role": "assistant",
        "content": content if content or not tool_calls else None,
    }
    if tool_calls:
        message["tool_calls"] = tool_calls
    if reasoning_chunks:
        message["reasoning_content"] = "".join(reasoning_chunks)

    return {
        "id": f"chatcmpl-{resp.responseId or uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": requested_model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
                "logprobs": None,
            }
        ],
        "usage": _usage_to_openai(
            resp.usageMetadata.model_dump(mode="json")
            if resp.usageMetadata is not None
            else None
        )
        if include_usage
        else None,
    }


def make_chunk(
    *,
    chunk_id: str,
    created: int,
    model: str,
    delta: dict[str, Any],
    finish_reason: str | None = None,
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
                "logprobs": None,
            }
        ],
    }
    if usage is not None:
        payload["usage"] = usage
    return payload


def gemini_sse_event_to_openai_deltas(
    event: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    """把单条 Gemini SSE 事件翻译为 (delta, finish_reason)。"""
    delta: dict[str, Any] = {}
    finish_reason: str | None = None
    candidates = event.get("candidates")
    if isinstance(candidates, list) and candidates:
        candidate = candidates[0] if isinstance(candidates[0], dict) else {}
        content = (
            candidate.get("content")
            if isinstance(candidate.get("content"), dict)
            else {}
        )
        parts = content.get("parts") if isinstance(content.get("parts"), list) else []
        text_parts: list[str] = []
        thought_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if isinstance(text, str) and text:
                if part.get("thought"):
                    thought_parts.append(text)
                else:
                    text_parts.append(text)
            inline_data = part.get("inlineData")
            if isinstance(inline_data, dict):
                raw_data = inline_data.get("data")
                raw_mime = str(
                    inline_data.get("mimeType") or "application/octet-stream"
                )
                if isinstance(raw_data, str) and raw_data and not part.get("thought"):
                    media_md = _inline_data_to_markdown(raw_mime, raw_data)
                    if text_parts:
                        text_parts.append("\n\n" + media_md)
                    else:
                        text_parts.append(media_md)
            fc = part.get("functionCall")
            if isinstance(fc, dict) and fc.get("name"):
                args = fc.get("args")
                arguments = (
                    args
                    if isinstance(args, str)
                    else json.dumps(args or {}, ensure_ascii=False)
                )
                tool_calls.append(
                    {
                        "index": len(tool_calls),
                        "id": str(fc.get("id") or f"call_{uuid.uuid4().hex[:16]}"),
                        "type": "function",
                        "function": {"name": str(fc["name"]), "arguments": arguments},
                    }
                )
        if text_parts:
            delta["content"] = "".join(text_parts)
        if thought_parts:
            delta["reasoning_content"] = "".join(thought_parts)
        if tool_calls:
            delta["tool_calls"] = tool_calls
        raw_finish = candidate.get("finishReason")
        if isinstance(raw_finish, str) and raw_finish:
            finish_reason = GEMINI_TO_OPENAI_FINISH_REASON.get(
                raw_finish.upper(), "stop"
            )
            if tool_calls and finish_reason == "stop":
                finish_reason = "tool_calls"
    return delta, finish_reason


def openai_error_payload(exc: Exception) -> tuple[int, dict[str, Any]]:
    """把内部异常翻译为 OpenAI 风格错误体 (status_code, body)。"""
    from fastapi import HTTPException

    from aistudio_api.application.api_service_gemini import (
        classify_gemini_error_payload,
    )

    message = ""
    status_code = 500
    detail: Any = None
    if isinstance(exc, HTTPException):
        status_code = int(exc.status_code)
        detail = exc.detail
        if isinstance(detail, dict):
            message = str(detail.get("message") or detail)
        elif detail is not None:
            message = str(detail)
    elif isinstance(exc, TimeoutError):
        status_code = 504
        message = str(exc) or "Upstream model response timed out."
    else:
        status_code, message, _ = classify_gemini_error_payload(exc)

    if status_code < 400:
        status_code = 500
    error_type = OPENAI_STATUS_TO_ERROR_TYPE.get(status_code, "api_error")
    code: Any = status_code
    if isinstance(detail, dict) and detail.get("type"):
        code = str(detail["type"])
    return status_code, {
        "error": {
            "message": message or "upstream error",
            "type": error_type,
            "param": None,
            "code": code,
        }
    }


def _convert_responses_content_parts(raw_content: Any) -> Any:
    """把 OpenAI Responses API 的 message.content（input_text / output_text / input_image / input_file）转换为 Chat Completions 内容格式。"""
    if isinstance(raw_content, str):
        return raw_content
    if not isinstance(raw_content, list):
        return "" if raw_content is None else str(raw_content)

    parts: list[dict[str, Any]] = []
    for item in raw_content:
        if isinstance(item, str):
            parts.append({"type": "text", "text": item})
            continue
        if not isinstance(item, dict):
            continue
        ptype = str(item.get("type") or "").strip().lower()
        if ptype in ("input_text", "output_text", "text", "summary_text"):
            text_val = item.get("text")
            if isinstance(text_val, str):
                parts.append({"type": "text", "text": text_val})
        elif ptype in ("input_image", "image_url", "image"):
            raw_b64 = item.get("data")
            if isinstance(raw_b64, str) and raw_b64.strip():
                stripped_b64 = raw_b64.strip()
                if stripped_b64.lower().startswith("data:"):
                    data_uri = stripped_b64
                else:
                    mime = (
                        str(
                            item.get("mimeType") or item.get("mime_type") or "image/png"
                        ).strip()
                        or "image/png"
                    )
                    data_uri = f"data:{mime};base64,{stripped_b64}"
                parts.append({"type": "image_url", "image_url": {"url": data_uri}})
                continue
            img_url = item.get("image_url")
            if isinstance(img_url, dict):
                img_url = img_url.get("url")
            if not (isinstance(img_url, str) and img_url.strip()):
                img_url = item.get("url")
            if isinstance(img_url, str) and img_url.strip():
                parts.append(
                    {"type": "image_url", "image_url": {"url": img_url.strip()}}
                )
        elif ptype == "input_audio":
            audio_box = (
                item.get("input_audio")
                if isinstance(item.get("input_audio"), dict)
                else item
            )
            parts.append(
                {
                    "type": "input_audio",
                    "input_audio": {
                        "data": audio_box.get("data"),
                        "format": audio_box.get("format") or "wav",
                    },
                }
            )
        elif ptype in ("input_file", "file"):
            file_src = item.get("file") if isinstance(item.get("file"), dict) else item
            file_data = (
                file_src.get("file_data")
                if file_src.get("file_data") is not None
                else item.get("file_data")
            )
            file_url = (
                file_src.get("file_url")
                if file_src.get("file_url") is not None
                else item.get("file_url")
            )
            file_id = (
                file_src.get("file_id")
                if file_src.get("file_id") is not None
                else item.get("file_id")
            )
            file_entry: dict[str, Any] = {}
            if isinstance(file_data, str) and file_data.strip():
                file_entry["file_data"] = file_data.strip()
            if isinstance(file_url, str) and file_url.strip():
                file_entry["file_url"] = file_url.strip()
            if isinstance(file_id, str) and file_id.strip():
                file_entry["file_id"] = file_id.strip()
            fname = file_src.get("filename") or item.get("filename")
            if fname:
                file_entry["filename"] = fname
            mtype = (
                file_src.get("mime_type")
                or file_src.get("mimeType")
                or item.get("mime_type")
                or item.get("mimeType")
            )
            if mtype:
                file_entry["mime_type"] = mtype
            parts.append({"type": "file", "file": file_entry})
        elif "text" in item and isinstance(item.get("text"), str):
            parts.append({"type": "text", "text": item["text"]})
    if len(parts) == 1 and parts[0].get("type") == "text":
        return parts[0]["text"]
    return parts


def responses_request_to_chat_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """把 OpenAI Responses API（``/v1/responses``）请求体无损翻译成 Chat Completions 内部结构。"""
    messages: list[dict[str, Any]] = []

    instructions = payload.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions})

    raw_input = payload.get("input")
    if isinstance(raw_input, str):
        messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        pending_tool_calls: list[dict[str, Any]] = []

        def _flush_pending_tool_calls() -> None:
            if pending_tool_calls:
                messages.append(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": list(pending_tool_calls),
                    }
                )
                pending_tool_calls.clear()

        for item in raw_input:
            if isinstance(item, str):
                _flush_pending_tool_calls()
                messages.append({"role": "user", "content": item})
                continue
            if not isinstance(item, dict):
                continue

            item_type = str(item.get("type") or "").strip().lower()
            if item_type in ("function_call", "custom_tool_call", "local_shell_call"):
                call_id = str(
                    item.get("call_id")
                    or item.get("id")
                    or f"call_{uuid.uuid4().hex[:16]}"
                )
                if item_type == "function_call":
                    fn_name = str(item.get("name") or "")
                    raw_args = item.get("arguments")
                    args_str = (
                        raw_args
                        if isinstance(raw_args, str)
                        else json.dumps(raw_args or {}, ensure_ascii=False)
                    )
                elif item_type == "custom_tool_call":
                    fn_name = str(item.get("name") or "custom_tool")
                    raw_in = (
                        item.get("input") if "input" in item else item.get("arguments")
                    )
                    if isinstance(raw_in, str):
                        try:
                            parsed_in = json.loads(raw_in)
                            args_str = (
                                raw_in
                                if isinstance(parsed_in, dict)
                                else json.dumps(
                                    {"input": parsed_in}, ensure_ascii=False
                                )
                            )
                        except Exception:
                            args_str = json.dumps({"input": raw_in}, ensure_ascii=False)
                    else:
                        args_str = json.dumps(
                            raw_in if isinstance(raw_in, dict) else {"input": raw_in},
                            ensure_ascii=False,
                        )
                else:
                    fn_name = str(item.get("name") or "local_shell")
                    action = item.get("action")
                    raw_args = (
                        action
                        if isinstance(action, dict)
                        else (item.get("arguments") or {})
                    )
                    args_str = (
                        raw_args
                        if isinstance(raw_args, str)
                        else json.dumps(raw_args, ensure_ascii=False)
                    )
                if fn_name:
                    pending_tool_calls.append(
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": fn_name, "arguments": args_str},
                        }
                    )
                continue

            _flush_pending_tool_calls()

            if item_type in (
                "function_call_output",
                "custom_tool_call_output",
                "local_shell_call_output",
            ):
                call_id = str(item.get("call_id") or item.get("id") or "")
                raw_out = item.get("output")
                _RESPONSES_OUTPUT_BLOCK_TYPES = frozenset(
                    {
                        "input_text",
                        "output_text",
                        "text",
                        "input_image",
                        "image_url",
                        "image",
                        "input_file",
                        "file",
                        "input_audio",
                        "audio",
                    }
                )
                is_content_block_list = (
                    isinstance(raw_out, list)
                    and bool(raw_out)
                    and all(
                        isinstance(el, dict) and isinstance(el.get("type"), str)
                        for el in raw_out
                    )
                    and any(
                        str(el.get("type") or "").strip().lower()
                        in _RESPONSES_OUTPUT_BLOCK_TYPES
                        for el in raw_out
                    )
                )
                if is_content_block_list:
                    # 仅对标准 Responses 多模态内容块列表拆分文本/图片/文件；普通 JSON 数组原样序列化保留
                    tool_content: Any = _convert_responses_content_parts(raw_out)
                elif isinstance(raw_out, str):
                    tool_content = raw_out
                else:
                    tool_content = json.dumps(raw_out, ensure_ascii=False)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": tool_content,
                    }
                )
                continue

            if item_type in ("reasoning", "item_reference"):
                continue

            role = str(item.get("role") or "user").strip().lower()
            if role not in ("system", "developer", "user", "assistant", "tool"):
                role = "user"
            content = _convert_responses_content_parts(item.get("content"))
            msg: dict[str, Any] = {"role": role, "content": content}
            if role == "tool" and item.get("tool_call_id"):
                msg["tool_call_id"] = str(item["tool_call_id"])
            if role == "assistant" and isinstance(item.get("tool_calls"), list):
                msg["tool_calls"] = item["tool_calls"]
            messages.append(msg)

        _flush_pending_tool_calls()
    elif isinstance(payload.get("messages"), list):
        messages.extend(m for m in payload["messages"] if isinstance(m, dict))

    if not messages:
        messages.append({"role": "user", "content": ""})

    chat_payload: dict[str, Any] = {
        "model": payload.get("model"),
        "messages": messages,
        "stream": bool(payload.get("stream")),
    }
    for key in (
        "temperature",
        "top_p",
        "stop",
        "seed",
        "tools",
        "tool_choice",
        "reasoning",
        "reasoning_effort",
        "reasoningEffort",
        "thinking",
        "thinking_level",
        "thinkingLevel",
        "thinking_budget",
        "thinkingBudget",
        "thinking_config",
        "thinkingConfig",
        "generationConfig",
        "generation_config",
        "google",
        "extra_body",
        "anti_truncation",
        "fake_stream",
        "fake_stream_chunk_chars",
    ):
        if key in payload and payload[key] is not None:
            chat_payload[key] = payload[key]

    if payload.get("max_output_tokens") is not None:
        chat_payload["max_tokens"] = payload["max_output_tokens"]
    elif payload.get("max_tokens") is not None:
        chat_payload["max_tokens"] = payload["max_tokens"]

    # Responses API text.format -> OpenAI response_format
    text_cfg = payload.get("text")
    if isinstance(text_cfg, dict) and isinstance(text_cfg.get("format"), dict):
        fmt = text_cfg["format"]
        fmt_type = str(fmt.get("type") or "").strip().lower()
        if fmt_type == "json_object":
            chat_payload["response_format"] = {"type": "json_object"}
        elif fmt_type == "json_schema":
            chat_payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": fmt.get("name") or "response",
                    "schema": fmt.get("schema")
                    if isinstance(fmt.get("schema"), dict)
                    else {},
                    "strict": fmt.get("strict"),
                },
            }
    elif payload.get("response_format") is not None:
        chat_payload["response_format"] = payload["response_format"]

    return chat_payload


def openai_usage_to_responses_usage(usage: dict[str, Any] | None) -> dict[str, Any]:
    """把内部 OpenAI/Gemini usage 统计统一成 OpenAI Responses API 的 usage 结构。"""
    src = usage if isinstance(usage, dict) else {}
    input_tokens = int(
        src.get("prompt_tokens")
        or src.get("promptTokenCount")
        or src.get("input_tokens")
        or 0
    )
    output_tokens = int(
        src.get("completion_tokens")
        or src.get("candidatesTokenCount")
        or src.get("output_tokens")
        or 0
    )
    reasoning_tokens = int(
        (
            src.get("completion_tokens_details", {}).get("reasoning_tokens")
            if isinstance(src.get("completion_tokens_details"), dict)
            else 0
        )
        or src.get("thoughtsTokenCount")
        or 0
    )
    cached_tokens = int(
        (
            src.get("prompt_tokens_details", {}).get("cached_tokens")
            if isinstance(src.get("prompt_tokens_details"), dict)
            else 0
        )
        or src.get("cachedContentTokenCount")
        or 0
    )
    total_tokens = int(
        src.get("total_tokens")
        or src.get("totalTokenCount")
        or (input_tokens + output_tokens)
    )
    return {
        "input_tokens": input_tokens,
        "input_tokens_details": {"cached_tokens": cached_tokens},
        "output_tokens": output_tokens,
        "output_tokens_details": {"reasoning_tokens": reasoning_tokens},
        "total_tokens": total_tokens,
    }


def build_openai_response_object(
    *,
    response_id: str,
    created_at: int,
    model: str,
    status: str = "completed",
    output_items: list[dict[str, Any]] | None = None,
    output_text: str = "",
    usage: dict[str, Any] | None = None,
    instructions: str | None = None,
    error: dict[str, Any] | None = None,
    incomplete_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造标准 OpenAI Responses API 响应对象（同时用于非流式返回与流式生命周期事件）。"""
    return {
        "id": response_id,
        "object": "response",
        "created_at": created_at,
        "status": status,
        "error": error,
        "incomplete_details": incomplete_details,
        "instructions": instructions,
        "model": model,
        "output": list(output_items or []),
        "output_text": output_text,
        "parallel_tool_calls": True,
        "usage": openai_usage_to_responses_usage(usage) if usage is not None else None,
    }


def gemini_response_to_openai_responses(
    resp: GeminiGenerateContentResponse,
    *,
    requested_model: str,
    instructions: str | None = None,
    response_id: str | None = None,
) -> dict[str, Any]:
    """把单次完整 Gemini 响应翻译为标准 OpenAI Responses API 对象。"""
    chat_obj = gemini_response_to_openai(resp, requested_model=requested_model)
    choice = (chat_obj.get("choices") or [{}])[0]
    message = choice.get("message") if isinstance(choice, dict) else {}
    if not isinstance(message, dict):
        message = {}

    rid = response_id or f"resp_{uuid.uuid4().hex[:24]}"
    created_at = int(time.time())
    output_items: list[dict[str, Any]] = []

    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        output_items.append(
            {
                "id": f"rs_{uuid.uuid4().hex[:24]}",
                "type": "reasoning",
                "status": "completed",
                "summary": [{"type": "summary_text", "text": reasoning}],
            }
        )

    raw_content = message.get("content")
    text_out = ""
    if isinstance(raw_content, str):
        text_out = raw_content
    elif isinstance(raw_content, list):
        text_out = "".join(
            str(p.get("text") or "")
            for p in raw_content
            if isinstance(p, dict) and p.get("type") == "text"
        )

    tool_calls = message.get("tool_calls")
    has_tools = isinstance(tool_calls, list) and len(tool_calls) > 0
    has_reasoning = isinstance(reasoning, str) and bool(reasoning)
    if not text_out and not has_tools and not has_reasoning:
        logger.warning("Responses 上游空响应，返回兜底提示: model=%s", requested_model)
        text_out = EMPTY_FALLBACK_TEXT
    if text_out or (not has_tools and not has_reasoning):
        output_items.append(
            {
                "id": f"msg_{uuid.uuid4().hex[:24]}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": text_out,
                        "annotations": [],
                    }
                ],
            }
        )

    if has_tools:
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            fn_name = str(fn.get("name") or "")
            if not fn_name:
                continue
            call_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:16]}")
            args = fn.get("arguments")
            args_str = (
                args
                if isinstance(args, str)
                else json.dumps(args or {}, ensure_ascii=False)
            )
            output_items.append(
                {
                    "id": f"fc_{uuid.uuid4().hex[:24]}",
                    "type": "function_call",
                    "status": "completed",
                    "call_id": call_id,
                    "name": fn_name,
                    "arguments": args_str,
                }
            )

    finish_reason = choice.get("finish_reason") if isinstance(choice, dict) else None
    is_truncated = finish_reason == "length"
    return build_openai_response_object(
        response_id=rid,
        created_at=created_at,
        model=requested_model,
        status="incomplete" if is_truncated else "completed",
        incomplete_details={"reason": "max_output_tokens"} if is_truncated else None,
        output_items=output_items,
        output_text=text_out,
        usage=chat_obj.get("usage"),
        instructions=instructions,
    )
