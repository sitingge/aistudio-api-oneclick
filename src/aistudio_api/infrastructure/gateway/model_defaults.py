"""Model-specific default behaviors for AI Studio wire requests."""

from __future__ import annotations

import json
import math
import os
import re
import threading
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from aistudio_api.config import resolve_config_file

from .wire_types import (
    AistudioImageOutputMode,
    AistudioThinkingConfig,
    ImageOutputType,
    MediaResolution,
    ThinkingLevel,
)

_resolve_config_path = resolve_config_file
_SAFETY_CATEGORY_ORDER = (
    ("harassment", 7),
    ("hate", 8),
    ("sexually explicit", 9),
    ("dangerous content", 10),
)


@dataclass(frozen=True)
class TierQuotaLimits:
    daily_limit: int = 20
    daily_token_limit: int | None = None


@dataclass(frozen=True)
class ModelDefaults:
    is_image_model: bool = False
    default_tools: tuple[str, ...] = ()
    generation_config_defaults: dict[str, object] = field(default_factory=dict)
    clear_generation_config_indexes: tuple[int, ...] = ()
    safety_settings: tuple[tuple[object, ...], ...] | None = None
    disable_safety_settings: bool = False
    drop_unsupported_params: bool = False
    specified_fields: frozenset[str] = frozenset()

    def generation_config_overrides(self) -> dict[str, object]:
        return dict(self.generation_config_defaults)

    def safety_settings_overrides(self) -> list[list[object]] | None:
        if self.safety_settings is None:
            return None
        return [list(item) for item in self.safety_settings]

    def merged(self, other: ModelDefaults) -> ModelDefaults:
        merged_generation = dict(self.generation_config_defaults)
        merged_generation.update(other.generation_config_defaults)
        merged_tools = self.default_tools + tuple(
            tool for tool in other.default_tools if tool not in self.default_tools
        )
        merged_indexes = self.clear_generation_config_indexes + tuple(
            idx
            for idx in other.clear_generation_config_indexes
            if idx not in self.clear_generation_config_indexes
        )
        return ModelDefaults(
            is_image_model=self.is_image_model or other.is_image_model,
            default_tools=merged_tools,
            generation_config_defaults=merged_generation,
            clear_generation_config_indexes=merged_indexes,
            safety_settings=other.safety_settings
            if other.safety_settings is not None
            else self.safety_settings,
            disable_safety_settings=self.disable_safety_settings
            or other.disable_safety_settings,
            drop_unsupported_params=(
                other.drop_unsupported_params
                if "drop_unsupported_params" in other.specified_fields
                else self.drop_unsupported_params
            ),
            specified_fields=self.specified_fields | other.specified_fields,
        )

    def overridden(self, other: ModelDefaults) -> ModelDefaults:
        merged_generation = dict(self.generation_config_defaults)
        if "generation_config_defaults" in other.specified_fields:
            merged_generation.update(other.generation_config_defaults)
        return ModelDefaults(
            is_image_model=other.is_image_model
            if "is_image_model" in other.specified_fields
            else self.is_image_model,
            default_tools=other.default_tools
            if "default_tools" in other.specified_fields
            else self.default_tools,
            generation_config_defaults=merged_generation,
            clear_generation_config_indexes=(
                other.clear_generation_config_indexes
                if "clear_generation_config_indexes" in other.specified_fields
                else self.clear_generation_config_indexes
            ),
            safety_settings=other.safety_settings
            if "safety_settings" in other.specified_fields
            else self.safety_settings,
            disable_safety_settings=(
                other.disable_safety_settings
                if "disable_safety_settings" in other.specified_fields
                else self.disable_safety_settings
            ),
            drop_unsupported_params=(
                other.drop_unsupported_params
                if "drop_unsupported_params" in other.specified_fields
                else self.drop_unsupported_params
            ),
            specified_fields=self.specified_fields | other.specified_fields,
        )


@dataclass(frozen=True)
class ModelProfile:
    name: str
    exact: tuple[str, ...] = ()
    prefixes: tuple[str, ...] = ()
    contains: tuple[str, ...] = ()
    defaults: ModelDefaults = field(default_factory=ModelDefaults)

    def matches(self, model: str) -> bool:
        return bool(
            (self.exact and model in self.exact)
            or any(model.startswith(prefix) for prefix in self.prefixes)
            or any(token in model for token in self.contains)
        )


def normalize_model_name(model: str) -> str:
    """Normalize model string (strip, lowercase, remove 'models/' prefix)."""
    return model.strip().removeprefix("models/").lower()


_normalize_model_name = normalize_model_name

_HYDROGEN_MODEL_RE = re.compile(
    r"^(?:models/)?gemini-4-hydrogen(?:-google)?$", re.IGNORECASE
)
_NEON_MODEL_RE = re.compile(r"^(?:models/)?gemini-4-neon(?:-google)?$", re.IGNORECASE)
_GEMINI4_MODEL_RE = re.compile(r"^(?:models/)?gemini-4(?:-|$)", re.IGNORECASE)


def is_hydrogen_model(model: str | None) -> bool:
    return bool(model and _HYDROGEN_MODEL_RE.match(str(model).strip()))


def is_neon_model(model: str | None) -> bool:
    return bool(model and _NEON_MODEL_RE.match(str(model).strip()))


def is_gemini4_model(model: str | None) -> bool:
    return bool(model and _GEMINI4_MODEL_RE.match(str(model).strip()))


def _coerce_thinking_level(value: object) -> ThinkingLevel:
    if isinstance(value, ThinkingLevel):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return ThinkingLevel.XHIGH if value == 5 else ThinkingLevel(value)
    label = str(value).strip().upper().replace("-", "_").replace(" ", "_")
    if label in ThinkingLevel.__members__:
        return ThinkingLevel[label]
    raise ValueError(f"Unsupported thinking_level: {value!r}")


def _coerce_media_resolution(value: object) -> int:
    if isinstance(value, MediaResolution):
        return int(value)
    if isinstance(value, int):
        return value
    return int(MediaResolution[str(value).strip().upper()])


def _coerce_image_output_mode(value: object) -> AistudioImageOutputMode | list[int]:
    if isinstance(value, AistudioImageOutputMode):
        return value
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        output_type = ImageOutputType(
            int(value.get("output_type", ImageOutputType.IMAGE))
        )
        include_text = bool(value.get("include_text"))
        return AistudioImageOutputMode(
            output_type=output_type, include_text=include_text
        )
    label = str(value).strip().lower()
    if label == "text_and_image":
        return AistudioImageOutputMode.text_and_image()
    if label == "image_only":
        return AistudioImageOutputMode.image_only()
    raise ValueError(f"Unsupported image_output_mode: {value!r}")


# 配置里按 Gemini / OpenAI 习惯写的参数名，统一到内部名称（否则写了不生效也没有提示）
_GENERATION_DEFAULT_ALIASES = {
    "max_output_tokens": "max_tokens",
    "maxOutputTokens": "max_tokens",
    "topP": "top_p",
    "topK": "top_k",
    "stopSequences": "stop_sequences",
    "presencePenalty": "presence_penalty",
    "frequencyPenalty": "frequency_penalty",
    "responseMimeType": "response_mime_type",
    "thinkingConfig": "thinking_config",
    "mediaResolution": "media_resolution",
}

# 上游 generationConfig 数组的最大下标约为 45，留足余量；负数或过大的下标会让每次调用都报错
_MAX_GENERATION_CONFIG_INDEX = 199


def _coerce_clear_index(value: object) -> int:
    index = -1 if isinstance(value, bool) else int(str(value))
    if not 0 <= index <= _MAX_GENERATION_CONFIG_INDEX:
        raise ValueError(
            f"clear_generation_config_indexes 只能是 0~{_MAX_GENERATION_CONFIG_INDEX} 的整数: {value}"
        )
    return index


def _coerce_generation_defaults(raw: dict[str, object] | None) -> dict[str, object]:
    raw = raw or {}
    coerced: dict[str, object] = {}
    for raw_key, value in raw.items():
        key = _GENERATION_DEFAULT_ALIASES.get(raw_key, raw_key)
        if key == "thinking_config" and isinstance(value, dict):
            raw_level = value.get(
                "level", value.get("thinkingLevel", value.get("thinking_level"))
            )
            raw_budget = value.get(
                "budget", value.get("thinkingBudget", value.get("thinking_budget"))
            )
            raw_mode = value.get("mode")
            level = _coerce_thinking_level(raw_level) if raw_level is not None else None
            budget = (
                int(str(raw_budget))
                if raw_budget is not None and not isinstance(raw_budget, bool)
                else None
            )
            if level is not None or budget is not None or raw_mode is not None:
                mode = (
                    int(str(raw_mode))
                    if raw_mode is not None and not isinstance(raw_mode, bool)
                    else 1
                )
                coerced[key] = AistudioThinkingConfig(
                    level=level, mode=mode, budget=budget
                ).to_wire()
            else:
                coerced[key] = None
        elif key == "image_output_mode":
            coerced[key] = (
                _coerce_image_output_mode(value) if value is not None else None
            )
        elif key == "media_resolution":
            coerced[key] = (
                _coerce_media_resolution(value) if value is not None else None
            )
        else:
            coerced[key] = value
    return coerced


def _normalize_safety_category(name: object) -> str:
    return " ".join(
        str(name).strip().lower().replace("_", " ").replace("-", " ").split()
    )


def _coerce_safety_threshold(value: object) -> int:
    threshold = int(str(value))
    if threshold < 1 or threshold > 5:
        raise ValueError(f"Unsupported safety threshold: {value!r}")
    return threshold


def _coerce_safety_settings(raw: object) -> tuple[tuple[object, ...], ...] | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        normalized = {
            _normalize_safety_category(name): _coerce_safety_threshold(value)
            for name, value in raw.items()
        }
        supported = {name for name, _ in _SAFETY_CATEGORY_ORDER}
        unknown = [name for name in normalized if name not in supported]
        if unknown:
            raise ValueError(f"Unsupported safety categories: {', '.join(unknown)}")
        return tuple(
            (None, None, category, normalized[name])
            for name, category in _SAFETY_CATEGORY_ORDER
            if name in normalized
        )
    if isinstance(raw, (list, tuple)):
        settings = []
        for item in raw:
            if not isinstance(item, (list, tuple)) or len(item) < 4:
                raise ValueError(f"Unsupported safety setting entry: {item!r}")
            settings.append(
                (None, None, int(item[2]), _coerce_safety_threshold(item[3]))
            )
        return tuple(settings)
    raise ValueError(f"Unsupported safety_settings: {raw!r}")


def _defaults_from_mapping(raw: dict[str, object] | None) -> ModelDefaults:
    raw_dict = raw or {}
    raw_default_tools = raw_dict.get("default_tools")
    default_tools_list = (
        raw_default_tools if isinstance(raw_default_tools, (list, tuple)) else ()
    )
    raw_gen_defaults = raw_dict.get("generation_config_defaults")
    gen_defaults = raw_gen_defaults if isinstance(raw_gen_defaults, dict) else None
    raw_clear_indexes = raw_dict.get("clear_generation_config_indexes")
    clear_indexes_list = (
        raw_clear_indexes if isinstance(raw_clear_indexes, (list, tuple)) else ()
    )
    return ModelDefaults(
        is_image_model=bool(raw_dict.get("is_image_model", False)),
        default_tools=tuple(str(x) for x in default_tools_list),
        generation_config_defaults=_coerce_generation_defaults(gen_defaults),
        clear_generation_config_indexes=tuple(
            _coerce_clear_index(v) for v in clear_indexes_list
        ),
        safety_settings=_coerce_safety_settings(raw_dict.get("safety_settings")),
        disable_safety_settings=bool(raw_dict.get("disable_safety_settings", False)),
        drop_unsupported_params=bool(raw_dict.get("drop_unsupported_params", False)),
        specified_fields=frozenset(raw_dict.keys()),
    )


def _profile_from_mapping(raw: dict[str, object]) -> ModelProfile:
    raw_match = raw.get("match")
    match: dict[str, object] = raw_match if isinstance(raw_match, dict) else {}
    raw_exact = match.get("exact")
    exact_list = raw_exact if isinstance(raw_exact, (list, tuple)) else ()
    raw_prefixes = match.get("prefixes")
    prefixes_list = raw_prefixes if isinstance(raw_prefixes, (list, tuple)) else ()
    raw_contains = match.get("contains")
    contains_list = raw_contains if isinstance(raw_contains, (list, tuple)) else ()
    return ModelProfile(
        name=str(raw.get("name", "unnamed")),
        exact=tuple(_normalize_model_name(str(v)) for v in exact_list),
        prefixes=tuple(_normalize_model_name(str(v)) for v in prefixes_list),
        contains=tuple(str(v).strip().lower() for v in contains_list),
        defaults=_defaults_from_mapping(raw),
    )


def _default_config() -> dict[str, object]:
    return {
        "logging": {
            "level": "INFO",
            "dump_requests": False,
        },
        "model_defaults": {
            "drop_unsupported_params": False,
            "profiles": [
                {
                    "name": "image_models",
                    "match": {"contains": ["image", "imagen", "nano-banana"]},
                    "is_image_model": True,
                    "disable_safety_settings": True,
                },
                {
                    "name": "video_models",
                    "match": {
                        "prefixes": ["veo-"],
                        "contains": ["veo", "omni", "video"],
                    },
                    "disable_safety_settings": True,
                },
                {
                    "name": "gemma_models",
                    "match": {"prefixes": ["gemma-"]},
                    "safety_settings": {
                        "Harassment": 5,
                        "Hate": 5,
                        "Sexually Explicit": 5,
                        "Dangerous Content": 5,
                    },
                },
                {
                    "name": "gemini_models",
                    "match": {"prefixes": ["gemini-"]},
                    "safety_settings": {
                        "Harassment": 5,
                        "Hate": 5,
                        "Sexually Explicit": 5,
                        "Dangerous Content": 5,
                    },
                    "drop_unsupported_params": True,
                },
            ],
            "models": {},
        },
        "rotator": {
            "max_retries": 5,
            "strategy": "sticky",
            "stickiness_bonus": 400.0,
            "stickiness_threshold": 0.8,
            "drip_penalty": 500.0,
            "tier_weights": {
                "Free": 0.0,
                "Plus": 0.5,
                "Pro": 1.0,
                "Ultra": 2.0,
                "Ultra_20X": 3.0,
            },
            "cooldowns": {
                "rate_limited_short": 60,
                "rate_limited_drip": 300,
                "rate_limited_drip_extended": 600,
            },
            # 每日额度刷新时刻：默认 Asia/Shanghai 16:00，即美西太平洋时间 00:00。
            # 上游 PG 额度按美西自然日结算，换算到北京时间就是每天下午 4 点。
            "quota_reset": {
                "timezone": "Asia/Shanghai",
                "hour": 16,
                "minute": 0,
            },
            # 网络类故障（403/5xx/传输中断）的处置策略：先同账号退避重试，
            # 连续失败达到 rotate_after 次才轮询到下一个账号，避免无意义地频繁换号。
            "network": {
                "same_account_retries": 2,
                "retry_backoff_seconds": 0.8,
                "rotate_after": 2,
                "avoid_seconds": 20,
            },
        },
        "paid_model_rules": {
            "ultra_required": {
                "contains": ["veo", "ultra", "omni", "carbon"],
                "required_tiers": ["Ultra", "Ultra_20X"],
            },
            "pro_required": {
                "contains": [
                    "argon",
                    "neon",
                    "image",
                    "imagen",
                    "nano-banana",
                    "gemini-3.1-pro",
                ],
                "required_tiers": ["Pro", "Ultra", "Ultra_20X"],
            },
        },
        # 模型名兼容：客户端（含本文档旧版示例）可能请求已下线或拼错的模型，
        # 这里把它们自动解析到上游真实存在的模型，避免 404 "Requested entity was not found"。
        "model_aliases": {
            "enabled": True,
            "fallback": "gemini-flash-latest",
            "mapping": {
                "gemini-3.7-flash": "gemini-3.8-flash",
                "gemini-3.7-flash-thinking": "gemini-3.8-flash",
                "gemini-3.6-flash-lite": "gemini-3.5-flash-lite",
                "gemini-3-pro": "gemini-pro-latest",
                "gpt-4o": "gemini-3.8-flash",
                "gpt-4o-mini": "gemini-flash-latest",
                "gpt-4.1": "gemini-3.8-flash",
                "gpt-5": "gemini-4-argon",
                "claude-3-5-sonnet": "gemini-3.8-flash",
                "claude-sonnet-4": "gemini-4-argon",
            },
        },
        "enhancements": {
            # 抗截断：正文塞进 output_text 的函数参数（content），单次请求、不续写；
            # 只对显式点名的 -抗截断 变体生效，真流式 / 假流式不改请求。
            "anti_truncation": {
                "enabled": True,
                "tool_name": "output_text",
                "ignore_client_max_tokens": True,
            },
            # 假流式：上游用非流式拿完整结果，再由网关切块按 SSE 推给客户端
            "fake_stream": {
                "enabled": False,
                "chunk_chars": 24,
                "chunk_delay_ms": 0,
            },
            # 失败自动重试：默认关闭，开启后按 max_retries 重试普通网络/上游瞬时故障
            "auto_retry": {
                "enabled": False,
                "max_retries": 0,
            },
            # 断连后台续收 + 一次性缓存回放：默认关闭，开启后客户端断连不中断上游，重连同请求直接回放
            "cache_replay": {
                "enabled": False,
                "ttl_seconds": 600,
                "max_entries": 20,
            },
            "hide_native_thinking": {
                "enabled": False,
            },
            # 模型列表：默认放开全部模型与基础原名，不做 60 条截断。
            "model_list": {
                "chat_only": False,
                "include_base": False,
                "max_entries": 0,
            },
            # 客户端模型拉取开关：默认全部模型/分类/支持通道均允许拉取，思考/图片变体默认按需开启
            "model_catalog": {
                "disabled_categories": [],
                "disabled_models": [],
                "disabled_variants": {},
                "enabled_thinking_variants": {},
                "image_defaults": {},
                "enabled_image_variants": {},
            },
        },
        "tier_quotas": {
            "Free": {
                "hydrogen_models": {
                    "match": {"contains": ["hydrogen"]},
                    "daily_limit": 50,
                    "daily_token_limit": 10_000_000,
                },
                "helium_models": {
                    "match": {"contains": ["helium"]},
                    "daily_limit": 50,
                },
                "flash_lite_35_models": {
                    "match": {"contains": ["gemini-3.5-flash-lite"]},
                    "daily_limit": 100,
                    "daily_token_limit": 11_000_000,
                },
                "flash_lite_models": {
                    "match": {"contains": ["flash-lite"]},
                    "daily_limit": 100,
                    "daily_token_limit": 5_000_000,
                },
                "flash_models": {
                    "match": {"contains": ["flash"]},
                    "daily_limit": 50,
                    "daily_token_limit": 5_000_000,
                },
                "pro_models": {"match": {"contains": ["pro"]}, "daily_limit": 10},
                "default_limit": 20,
            },
            "Plus": {
                "hydrogen_models": {
                    "match": {"contains": ["hydrogen"]},
                    "daily_limit": 50,
                    "daily_token_limit": 10_000_000,
                },
                "helium_models": {
                    "match": {"contains": ["helium"]},
                    "daily_limit": 50,
                },
                "flash_lite_35_models": {
                    "match": {"contains": ["gemini-3.5-flash-lite"]},
                    "daily_limit": 100,
                    "daily_token_limit": 11_000_000,
                },
                "flash_lite_models": {
                    "match": {"contains": ["flash-lite"]},
                    "daily_limit": 100,
                    "daily_token_limit": 5_000_000,
                },
                "flash_models": {
                    "match": {"contains": ["flash"]},
                    "daily_limit": 100,
                    "daily_token_limit": 10_000_000,
                },
                "pro_models": {"match": {"contains": ["pro"]}, "daily_limit": 30},
                "default_limit": 50,
            },
            "Pro": {
                "hydrogen_models": {
                    "match": {"contains": ["hydrogen"]},
                    "daily_limit": 100,
                    "daily_token_limit": 25_000_000,
                },
                "helium_models": {
                    "match": {"contains": ["helium"]},
                    "daily_limit": 100,
                },
                "argon_models": {
                    "match": {"contains": ["argon"]},
                    "daily_limit": 50,
                    "daily_token_limit": 15_000_000,
                },
                "neon_models": {
                    "match": {"contains": ["neon"]},
                    "daily_limit": 50,
                    "daily_token_limit": 15_000_000,
                },
                "image_models": {
                    "match": {"contains": ["image", "imagen", "nano-banana"]},
                    "daily_limit": 50,
                },
                "flash_30_31_models": {
                    "match": {"contains": ["gemini-3-flash", "gemini-3.1-flash-lite"]},
                    "daily_limit": 100,
                    "daily_token_limit": 11_000_000,
                },
                "flash_models": {
                    "match": {"contains": ["flash"]},
                    "daily_limit": 100,
                    "daily_token_limit": 25_000_000,
                },
                "pro_models": {
                    "match": {"contains": ["pro"]},
                    "daily_limit": 50,
                    "daily_token_limit": 13_000_000,
                },
                "default_limit": 50,
            },
            "Ultra": {
                "hydrogen_models": {
                    "match": {"contains": ["hydrogen"]},
                    "daily_limit": 150,
                    "daily_token_limit": 35_000_000,
                },
                "helium_models": {
                    "match": {"contains": ["helium"]},
                    "daily_limit": 150,
                },
                "argon_models": {
                    "match": {"contains": ["argon"]},
                    "daily_limit": 150,
                    "daily_token_limit": 20_000_000,
                },
                "carbon_models": {
                    "match": {"contains": ["carbon"]},
                    "daily_limit": 150,
                    "daily_token_limit": 20_000_000,
                },
                "neon_models": {
                    "match": {"contains": ["neon"]},
                    "daily_limit": 150,
                    "daily_token_limit": 20_000_000,
                },
                "image_models": {
                    "match": {"contains": ["image", "imagen", "nano-banana"]},
                    "daily_limit": 150,
                },
                "video_models": {"match": {"contains": ["veo"]}, "daily_limit": 50},
                "flash_30_31_models": {
                    "match": {"contains": ["gemini-3-flash", "gemini-3.1-flash-lite"]},
                    "daily_limit": 150,
                    "daily_token_limit": 15_000_000,
                },
                "flash_models": {
                    "match": {"contains": ["flash"]},
                    "daily_limit": 150,
                    "daily_token_limit": 30_000_000,
                },
                "pro_models": {
                    "match": {"contains": ["pro"]},
                    "daily_limit": 100,
                    "daily_token_limit": 16_000_000,
                },
                "default_limit": 150,
            },
            "Ultra_20X": {
                "hydrogen_models": {
                    "match": {"contains": ["hydrogen"]},
                    "daily_limit": 150,
                    "daily_token_limit": 35_000_000,
                },
                "helium_models": {
                    "match": {"contains": ["helium"]},
                    "daily_limit": 150,
                },
                "argon_models": {
                    "match": {"contains": ["argon"]},
                    "daily_limit": 150,
                    "daily_token_limit": 20_000_000,
                },
                "carbon_models": {
                    "match": {"contains": ["carbon"]},
                    "daily_limit": 150,
                    "daily_token_limit": 20_000_000,
                },
                "neon_models": {
                    "match": {"contains": ["neon"]},
                    "daily_limit": 150,
                    "daily_token_limit": 20_000_000,
                },
                "image_models": {
                    "match": {"contains": ["image", "imagen", "nano-banana"]},
                    "daily_limit": 150,
                },
                "video_models": {"match": {"contains": ["veo"]}, "daily_limit": 50},
                "flash_30_31_models": {
                    "match": {"contains": ["gemini-3-flash", "gemini-3.1-flash-lite"]},
                    "daily_limit": 150,
                    "daily_token_limit": 15_000_000,
                },
                "flash_models": {
                    "match": {"contains": ["flash"]},
                    "daily_limit": 150,
                    "daily_token_limit": 30_000_000,
                },
                "pro_models": {
                    "match": {"contains": ["pro"]},
                    "daily_limit": 100,
                    "daily_token_limit": 16_000_000,
                },
                "default_limit": 150,
            },
            "overrides": {},
        },
        "account_presets": [
            {
                "id": "preset_all",
                "name": "全部启用 (最大并发)",
                "description": "激活所有可用账号，提供最充沛的并发与负载池",
                "action": "enable_all",
                "is_system": True,
            },
            {
                "id": "preset_paid_only",
                "name": "纯高阶付费池 (Plus/Pro/Ultra)",
                "description": "仅激活具有付费权益的账号，全力保障高阶模型调用",
                "action": "filter_tier",
                "target_tiers": ["Plus", "Pro", "Ultra", "Ultra_20X"],
                "is_system": True,
            },
            {
                "id": "preset_ultra_only",
                "name": "旗舰专属池 (Ultra 独占)",
                "description": "仅激活 Ultra 顶级算力账号，保障最顶尖模型调用",
                "action": "filter_tier",
                "target_tiers": ["Ultra", "Ultra_20X"],
                "is_system": True,
            },
            {
                "id": "preset_free_only",
                "name": "纯免费节能池 (Free)",
                "description": "仅激活 Free 等级账号，用于日常普通模型测试",
                "action": "filter_tier",
                "target_tiers": ["Free"],
                "is_system": True,
            },
            {
                "id": "preset_production",
                "name": "生产专属集群 (Production)",
                "description": "仅激活 group 标记为 production 的核心业务账号",
                "action": "filter_group",
                "target_groups": ["production"],
                "is_system": True,
            },
        ],
    }


CONFIG_FILE_LOCK = threading.RLock()
_CONFIG_CACHE: dict[str, tuple[tuple[int, int], dict[str, object]]] = {}
_LAST_GOOD_CONFIG: dict[str, dict[str, object]] = {}
_CONFIG_LOAD_ERROR: dict[str, str] = {}
_API_KEYS_CACHE: dict[
    str, tuple[tuple[int, int], frozenset[str], list[dict[str, Any]]]
] = {}


def _file_cache_key(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def _default_template_config_path() -> Path:
    return Path(__file__).resolve().parents[4] / "defaults" / "config.yaml"


def ensure_config_file_initialized(
    config_path: str | os.PathLike[str] | None = None,
) -> bool:
    """若目标 config.yaml 不存在，从 defaults/config.yaml 原子初始化。"""
    raw_target = (
        Path(config_path)
        if config_path is not None
        else Path(
            os.getenv("AISTUDIO_CONFIG_FILE")
            or (Path(__file__).resolve().parents[4] / "config.yaml")
        )
    )
    existed_before = raw_target.exists()
    resolved = _resolve_config_path(config_path)
    if resolved.exists():
        return not existed_before
    template = _default_template_config_path()
    if not template.is_file():
        return False
    with CONFIG_FILE_LOCK:
        if resolved.exists():
            return not existed_before
        try:
            from aistudio_api.infrastructure.utils.common import atomic_write_text

            content = template.read_text(encoding="utf-8")
            resolved.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(resolved, content, mode=0o600)
            return True
        except OSError:
            return False


def describe_yaml_error(exc: Exception) -> str:
    """描述 YAML 解析错误的位置与原因；不带原文片段，因为出错的那一行可能正好是 API Key。"""
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    problem = str(
        getattr(exc, "problem", None) or getattr(exc, "context", None) or "格式错误"
    )
    if mark is None:
        return problem if isinstance(exc, yaml.YAMLError) else type(exc).__name__
    return f"第 {mark.line + 1} 行第 {mark.column + 1} 列: {problem}"


def is_config_corrupted(
    config_path: str | os.PathLike[str] | None = None,
) -> tuple[bool, str | None]:
    """检查 config.yaml 是否处于启动损坏且无有效回退配置的状态（用于防止 Fail-Open 免密）。"""
    resolved = _resolve_config_path(config_path)
    path_key = str(resolved.resolve())
    with CONFIG_FILE_LOCK:
        _load_yaml_config(resolved)
        err = _CONFIG_LOAD_ERROR.get(path_key)
        return (True, err) if err else (False, None)


def load_yaml_dict_for_write(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """写回 config.yaml 前严格解析原文件：若磁盘文件存在但语法损坏或顶层非字典，拒绝覆盖以防清空原配置。"""
    resolved = _resolve_config_path(config_path)
    if not resolved.exists():
        return {}
    raw_text = resolved.read_text(encoding="utf-8")
    if not raw_text.strip():
        return {}
    try:
        parsed = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ValueError(
            f"config.yaml 存在 YAML 语法错误，已中止写入以防清空原配置，请先在 YAML 源码页修复: {describe_yaml_error(exc)}"
        ) from exc
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise ValueError(
            f"config.yaml 顶层结构非法（应为字典，实际为 {type(parsed).__name__}），已中止写入以防覆盖原配置"
        )
    return dict(parsed)


def invalidate_config_cache() -> None:
    """Clear in-memory configuration and API keys cache."""
    with CONFIG_FILE_LOCK:
        _CONFIG_CACHE.clear()
        _API_KEYS_CACHE.clear()
        _CONFIG_LOAD_ERROR.clear()
        _compiled_profiles.cache_clear()
        _compiled_model_overrides.cache_clear()


def _load_yaml_config(config_path: Path) -> dict[str, object]:
    path_key = str(config_path.resolve())
    with CONFIG_FILE_LOCK:
        if not config_path.exists():
            # 若正在加载当前生效的默认 config.yaml（且其文件名即 config.yaml），自动从 defaults/config.yaml 初始化
            try:
                default_target = _resolve_config_path().resolve()
                if (
                    config_path.name == "config.yaml"
                    and config_path.resolve() == default_target
                    and config_path.parent.exists()
                ):
                    ensure_config_file_initialized(config_path)
            except Exception:
                pass
            if not config_path.exists():
                _CONFIG_LOAD_ERROR.pop(path_key, None)
                return _default_config()

        cache_key = _file_cache_key(config_path)
        cached = _CONFIG_CACHE.get(path_key)
        if cached is not None and cached[0] == cache_key:
            return cached[1]

        try:
            raw_text = config_path.read_text(encoding="utf-8")
            loaded = yaml.safe_load(raw_text)
        except Exception as exc:
            import logging

            logging.getLogger("aistudio.model_defaults").error(
                "读取或解析 config.yaml 失败 (%s): %s，已回退使用上一份有效配置",
                config_path,
                describe_yaml_error(exc),
            )
            fallback = _LAST_GOOD_CONFIG.get(path_key)
            if fallback is not None:
                _CONFIG_LOAD_ERROR.pop(path_key, None)
                return dict(fallback)
            _CONFIG_LOAD_ERROR[path_key] = (
                f"YAML 语法解析失败: {describe_yaml_error(exc)}"
            )
            return _default_config()

        if loaded is None:
            loaded = {}
        elif not isinstance(loaded, dict):
            import logging

            logging.getLogger("aistudio.model_defaults").error(
                "config.yaml 顶层结构非法 (%s: %s)，已回退使用上一份有效配置",
                config_path,
                type(loaded).__name__,
            )
            fallback = _LAST_GOOD_CONFIG.get(path_key)
            if fallback is not None:
                _CONFIG_LOAD_ERROR.pop(path_key, None)
                return dict(fallback)
            _CONFIG_LOAD_ERROR[path_key] = f"顶层结构非法: {type(loaded).__name__}"
            return _default_config()

        merged: dict[str, object] = _default_config()
        merged.update(loaded)
        raw_merged_defaults = merged.get("model_defaults")
        raw_loaded_defaults = loaded.get("model_defaults")
        if isinstance(raw_merged_defaults, dict) and isinstance(
            raw_loaded_defaults, dict
        ):
            def_config = _default_config()
            def_md = def_config.get("model_defaults")
            merged_model_defaults = dict(def_md if isinstance(def_md, dict) else {})
            merged_model_defaults.update(raw_loaded_defaults)
            merged["model_defaults"] = merged_model_defaults
        _CONFIG_CACHE[path_key] = (cache_key, merged)
        _LAST_GOOD_CONFIG[path_key] = merged
        _CONFIG_LOAD_ERROR.pop(path_key, None)
        # 文件 (mtime_ns, size) 变更重载时同步清理已编译模型规则缓存，保证手工修改 config.yaml 立即热生效无需重启
        _compiled_profiles.cache_clear()
        _compiled_model_overrides.cache_clear()
        return merged


@lru_cache(maxsize=8)
def _compiled_profiles(config_path: str) -> tuple[ModelProfile, ...]:
    import logging

    config = _load_yaml_config(Path(config_path))
    raw_md = config.get("model_defaults")
    model_defaults = raw_md if isinstance(raw_md, dict) else {}
    raw_profiles = model_defaults.get("profiles")
    profiles_list = raw_profiles if isinstance(raw_profiles, list) else []
    compiled: list[ModelProfile] = []
    for idx, item in enumerate(profiles_list):
        if not isinstance(item, dict):
            continue
        try:
            compiled.append(_profile_from_mapping(item))
        except Exception as exc:
            logging.getLogger("aistudio.model_defaults").warning(
                "忽略格式非法的 model_defaults.profiles[%d] (%s): %s",
                idx,
                item.get("name"),
                exc,
            )
    return tuple(compiled)


@lru_cache(maxsize=8)
def _compiled_model_overrides(config_path: str) -> dict[str, ModelDefaults]:
    import logging

    config = _load_yaml_config(Path(config_path))
    raw_md = config.get("model_defaults")
    model_defaults = raw_md if isinstance(raw_md, dict) else {}
    raw_models = model_defaults.get("models")
    models_dict = raw_models if isinstance(raw_models, dict) else {}
    overrides: dict[str, ModelDefaults] = {}
    for model_name, raw_defaults in models_dict.items():
        if not isinstance(raw_defaults, dict):
            continue
        try:
            overrides[_normalize_model_name(str(model_name))] = _defaults_from_mapping(
                raw_defaults
            )
        except Exception as exc:
            logging.getLogger("aistudio.model_defaults").warning(
                "忽略格式非法的 model_defaults.models.%s: %s",
                model_name,
                exc,
            )
    return overrides


def resolve_model_defaults(
    model: str, *, config_path: str | os.PathLike[str] | None = None
) -> ModelDefaults:
    normalized = _normalize_model_name(model)
    resolved_path = str(_resolve_config_path(config_path))
    config = _load_yaml_config(Path(resolved_path))
    raw_md = config.get("model_defaults")
    global_drop = False
    if isinstance(raw_md, dict) and "drop_unsupported_params" in raw_md:
        global_drop = bool(raw_md["drop_unsupported_params"])
    elif "drop_unsupported_params" in config:
        global_drop = bool(config["drop_unsupported_params"])

    profiles = _compiled_profiles(resolved_path)
    resolved = ModelDefaults(drop_unsupported_params=global_drop)
    for profile in profiles:
        if profile.matches(normalized):
            resolved = resolved.merged(profile.defaults)
    override = _compiled_model_overrides(resolved_path).get(normalized)
    if override is not None:
        resolved = resolved.overridden(override)

    if resolved.is_image_model:
        allowed = {"google_search", "image_search", "google_search_and_image_search"}
        filtered = tuple(t for t in resolved.default_tools if t in allowed)
        if filtered != resolved.default_tools:
            from dataclasses import replace

            resolved = replace(resolved, default_tools=filtered)

    return resolved


def get_configured_api_key_items(
    config_path: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """获取 config.yaml 中配置的结构化 API Key 列表（含备注名、创建时间及可选模型权限/限额规则）。"""
    from aistudio_api.application.api_key_policy import (
        is_api_key_expired,
        normalize_api_key_record,
    )

    resolved_path = _resolve_config_path(config_path)
    path_key = str(resolved_path.resolve())
    with CONFIG_FILE_LOCK:
        cache_key = _file_cache_key(resolved_path) if resolved_path.exists() else (0, 0)
        cached = _API_KEYS_CACHE.get(path_key)
        if cached is not None and cached[0] == cache_key:
            return list(cached[2])

        config = _load_yaml_config(resolved_path)
        cache_key = _file_cache_key(resolved_path) if resolved_path.exists() else (0, 0)
        raw_keys = config.get("api_keys")
        items: list[dict[str, Any]] = []
        if isinstance(raw_keys, list):
            for idx, k in enumerate(raw_keys):
                try:
                    norm = normalize_api_key_record(k)
                except Exception as exc:
                    import logging

                    logging.getLogger("aistudio.model_defaults").warning(
                        "跳过解析异常的 api_keys[%d]: %s", idx, exc
                    )
                    continue
                if norm is not None:
                    items.append(norm)
        elif isinstance(raw_keys, str):
            for line in raw_keys.splitlines():
                for part in line.split(","):
                    try:
                        norm = normalize_api_key_record(part)
                    except Exception:
                        continue
                    if norm is not None:
                        items.append(norm)

        keys_set = frozenset(
            str(item["key"])
            for item in items
            if item.get("key")
            and item.get("enabled", True) is not False
            and not is_api_key_expired(item)
        )
        if not _CONFIG_LOAD_ERROR.get(path_key):
            _API_KEYS_CACHE[path_key] = (cache_key, keys_set, items)
        return items


def get_configured_api_keys(
    config_path: str | os.PathLike[str] | None = None,
) -> frozenset[str]:
    """获取 config.yaml 中配置的所有有效（未禁用且未过期）API Key 集合。"""
    from aistudio_api.application.api_key_policy import is_api_key_expired

    items = get_configured_api_key_items(config_path)
    return frozenset(
        str(item["key"])
        for item in items
        if item.get("key")
        and item.get("enabled", True) is not False
        and not is_api_key_expired(item)
    )


def get_configured_logging_settings(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """获取 config.yaml 中配置的 logging 设置。"""
    resolved_path = _resolve_config_path(config_path)
    config = _load_yaml_config(resolved_path)
    raw_logging = config.get("logging")
    if isinstance(raw_logging, dict):
        return {
            "level": str(raw_logging.get("level") or "INFO").strip().upper(),
            "dump_requests": bool(raw_logging.get("dump_requests", False)),
            "dump_to_file": bool(raw_logging.get("dump_to_file", False)),
            "dump_to_file_configured": "dump_to_file" in raw_logging,
            "dump_dir": str(raw_logging.get("dump_dir") or "").strip(),
        }
    return {
        "level": "INFO",
        "dump_requests": False,
        "dump_to_file": False,
        "dump_to_file_configured": False,
        "dump_dir": "",
    }


def update_configured_logging_settings(
    level: str | None = None,
    dump_requests: bool | None = None,
    dump_to_file: bool | None = None,
    dump_dir: str | None = None,
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """更新 config.yaml 中的 logging 设置并刷新缓存。"""
    resolved_path = _resolve_config_path(config_path)
    with CONFIG_FILE_LOCK:
        parsed = load_yaml_dict_for_write(resolved_path)
        raw_logging = parsed.get("logging")
        logging_dict = dict(raw_logging) if isinstance(raw_logging, dict) else {}
        if level is not None:
            logging_dict["level"] = level.strip().upper()
        if dump_requests is not None:
            logging_dict["dump_requests"] = dump_requests
        if dump_to_file is not None:
            logging_dict["dump_to_file"] = dump_to_file
        if dump_dir is not None:
            logging_dict["dump_dir"] = dump_dir

        parsed["logging"] = logging_dict
        from aistudio_api.infrastructure.utils.common import atomic_write_text

        atomic_write_text(
            resolved_path,
            yaml.dump(parsed, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
        invalidate_config_cache()
        return logging_dict


# ─── 订阅层级每日软额度 (Tier Quotas) 与预设方案 (Presets) ───
def get_configured_tier_quotas(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """获取 config.yaml 中配置的订阅层级软额度规则，若缺失则安全回退至系统默认配置。"""
    resolved_path = _resolve_config_path(config_path)
    config = _load_yaml_config(resolved_path)
    raw_quotas = config.get("tier_quotas")
    if isinstance(raw_quotas, dict):
        return raw_quotas
    def_quotas = _default_config().get("tier_quotas")
    if isinstance(def_quotas, dict):
        return def_quotas
    return {}


def _parse_positive_int(raw: object, fallback: int) -> int:
    if isinstance(raw, bool):
        return fallback
    try:
        val = int(str(raw))
        return val if val > 0 else fallback
    except (ValueError, TypeError):
        return fallback


def _parse_optional_positive_int(
    raw: object, fallback: int | None = None
) -> int | None:
    if raw is None or isinstance(raw, bool):
        return fallback
    try:
        val = int(str(raw))
        return val if val > 0 else fallback
    except (ValueError, TypeError):
        return fallback


def resolve_tier_quota_limits(
    tier: str | None,
    model: str | None,
    config_path: str | os.PathLike[str] | None = None,
) -> TierQuotaLimits:
    """计算指定账号层级在目标模型上的每日请求次数与 Token 软额度限制。"""
    normalized_model = _normalize_model_name(model) if model else ""
    quotas = get_configured_tier_quotas(config_path)

    # 1. 解析层级基础规则（兼容 YAML 未加引号数字档位名，避免 .lower() 报错）
    clean_tier = str(tier or "Free").strip()
    if clean_tier not in quotas or clean_tier == "overrides":
        matched_key = None
        for k in quotas:
            k_str = str(k).strip()
            if k_str != "overrides" and k_str.lower() == clean_tier.lower():
                matched_key = k
                break
        if matched_key is not None:
            clean_tier = matched_key
        elif "Free" in quotas:
            clean_tier = "Free"
        else:
            clean_tier = next(
                (k for k in quotas if str(k).strip() != "overrides"), "Free"
            )

    tier_rules = quotas.get(clean_tier)
    base_limits = TierQuotaLimits(daily_limit=20, daily_token_limit=None)
    if isinstance(tier_rules, dict):
        default_limit = _parse_positive_int(tier_rules.get("default_limit"), 20)
        default_token_limit = _parse_optional_positive_int(
            tier_rules.get("default_token_limit")
        )
        base_limits = TierQuotaLimits(
            daily_limit=default_limit,
            daily_token_limit=default_token_limit,
        )
        if normalized_model:
            for rule_key, rule_data in tier_rules.items():
                if rule_key in (
                    "default_limit",
                    "default_token_limit",
                ) or not isinstance(rule_data, dict):
                    continue
                raw_match = rule_data.get("match")
                if isinstance(raw_match, dict):
                    contains = [
                        str(c).lower()
                        for c in (raw_match.get("contains") or [])
                        if isinstance(c, str)
                    ]
                    prefixes = [
                        str(p).lower()
                        for p in (raw_match.get("prefixes") or [])
                        if isinstance(p, str)
                    ]
                    exact = [
                        _normalize_model_name(str(e))
                        for e in (raw_match.get("exact") or [])
                        if isinstance(e, str)
                    ]
                    if (
                        (exact and normalized_model in exact)
                        or any(normalized_model.startswith(p) for p in prefixes)
                        or any(c in normalized_model for c in contains)
                    ):
                        rule_daily = _parse_positive_int(
                            rule_data.get("daily_limit"), default_limit
                        )
                        rule_token = (
                            _parse_optional_positive_int(
                                rule_data.get("daily_token_limit")
                            )
                            if "daily_token_limit" in rule_data
                            else default_token_limit
                        )
                        base_limits = TierQuotaLimits(
                            daily_limit=rule_daily,
                            daily_token_limit=rule_token,
                        )
                        break

    # 2. 精确模型覆盖 overrides (优先级最高，支持单数字或 {daily_limit, daily_token_limit})
    raw_overrides = quotas.get("overrides")
    if normalized_model and isinstance(raw_overrides, dict):
        for m_key, val in raw_overrides.items():
            if _normalize_model_name(str(m_key)) == normalized_model:
                if isinstance(val, dict):
                    ov_daily = (
                        _parse_positive_int(
                            val.get("daily_limit"), base_limits.daily_limit
                        )
                        if "daily_limit" in val
                        else base_limits.daily_limit
                    )
                    ov_token = (
                        _parse_optional_positive_int(val.get("daily_token_limit"))
                        if "daily_token_limit" in val
                        else base_limits.daily_token_limit
                    )
                    return TierQuotaLimits(
                        daily_limit=ov_daily,
                        daily_token_limit=ov_token,
                    )
                ov_scalar = _parse_optional_positive_int(val)
                if ov_scalar is not None:
                    return TierQuotaLimits(
                        daily_limit=ov_scalar,
                        daily_token_limit=base_limits.daily_token_limit,
                    )

    return base_limits


def resolve_tier_quota(
    tier: str | None,
    model: str | None,
    config_path: str | os.PathLike[str] | None = None,
) -> int:
    """计算指定账号层级在目标模型上的每日软额度限制（仅用于轮询打分权重，超额绝不禁用账号）。"""
    return resolve_tier_quota_limits(tier, model, config_path=config_path).daily_limit


def get_default_config_sections() -> dict[str, object]:
    """返回内置默认配置的核心可配置区块，供前端重置与表单初始化使用。"""
    defaults = _default_config()
    return {
        "model_defaults": defaults.get("model_defaults", {}),
        "tier_quotas": defaults.get("tier_quotas", {}),
        "paid_model_rules": defaults.get("paid_model_rules", {}),
        "rotator": defaults.get("rotator", {}),
        "model_aliases": defaults.get("model_aliases", {}),
        "enhancements": defaults.get("enhancements", {}),
    }


def _validate_allowed_models(raw: object, label: str) -> None:
    if raw is None or isinstance(raw, str):
        return
    if not isinstance(raw, list) or not all(isinstance(m, str) for m in raw):
        raise ValueError(f"{label}.allowed_models 必须是模型名列表")


def validate_config_sections(parsed: dict[str, object]) -> None:
    """校验关键配置段结构合法性，防止非法数值或类型写入 config.yaml。"""

    def _is_pos_int(v: object) -> bool:
        return isinstance(v, int) and not isinstance(v, bool) and v > 0

    def _is_nonneg_num(v: object) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0

    if "tier_quotas" in parsed and parsed["tier_quotas"] is not None:
        tq = parsed["tier_quotas"]
        if not isinstance(tq, dict):
            raise ValueError("tier_quotas 必须是字典结构")
        for tier_key, tier_val in tq.items():
            if tier_key == "overrides":
                if tier_val is None:
                    continue
                if not isinstance(tier_val, dict):
                    raise ValueError("tier_quotas.overrides 必须是字典结构")
                for ov_k, ov_v in tier_val.items():
                    if isinstance(ov_v, dict):
                        if (
                            "daily_limit" in ov_v
                            and ov_v["daily_limit"] is not None
                            and not _is_pos_int(ov_v["daily_limit"])
                        ):
                            raise ValueError(
                                f"tier_quotas.overrides.{ov_k}.daily_limit 必须是正整数"
                            )
                        if (
                            "daily_token_limit" in ov_v
                            and ov_v["daily_token_limit"] is not None
                            and not _is_pos_int(ov_v["daily_token_limit"])
                        ):
                            raise ValueError(
                                f"tier_quotas.overrides.{ov_k}.daily_token_limit 必须是正整数或 null"
                            )
                    elif not _is_pos_int(ov_v):
                        raise ValueError(
                            f"tier_quotas.overrides.{ov_k} 必须是正整数或包含 daily_limit 的对象"
                        )
                continue
            if not isinstance(tier_val, dict):
                raise ValueError(f"tier_quotas.{tier_key} 必须是字典结构")
            if (
                "default_limit" in tier_val
                and tier_val["default_limit"] is not None
                and not _is_pos_int(tier_val["default_limit"])
            ):
                raise ValueError(f"tier_quotas.{tier_key}.default_limit 必须是正整数")
            if (
                "default_token_limit" in tier_val
                and tier_val["default_token_limit"] is not None
                and not _is_pos_int(tier_val["default_token_limit"])
            ):
                raise ValueError(
                    f"tier_quotas.{tier_key}.default_token_limit 必须是正整数或 null"
                )
            for rule_key, rule_val in tier_val.items():
                if rule_key in ("default_limit", "default_token_limit"):
                    continue
                if not isinstance(rule_val, dict):
                    raise ValueError(
                        f"tier_quotas.{tier_key}.{rule_key} 必须是规则对象"
                    )
                if "daily_limit" in rule_val and not _is_pos_int(
                    rule_val["daily_limit"]
                ):
                    raise ValueError(
                        f"tier_quotas.{tier_key}.{rule_key}.daily_limit 必须是正整数"
                    )
                if (
                    "daily_token_limit" in rule_val
                    and rule_val["daily_token_limit"] is not None
                    and not _is_pos_int(rule_val["daily_token_limit"])
                ):
                    raise ValueError(
                        f"tier_quotas.{tier_key}.{rule_key}.daily_token_limit 必须是正整数或 null"
                    )

    if "paid_model_rules" in parsed and parsed["paid_model_rules"] is not None:
        pmr = parsed["paid_model_rules"]
        if not isinstance(pmr, dict):
            raise ValueError("paid_model_rules 必须是字典结构")
        for r_key, r_val in pmr.items():
            if not isinstance(r_val, dict):
                raise ValueError(f"paid_model_rules.{r_key} 必须是字典结构")
            req_tiers = r_val.get("required_tiers")
            if not isinstance(req_tiers, list) or not all(
                isinstance(t, str) and t.strip() for t in req_tiers
            ):
                raise ValueError(
                    f"paid_model_rules.{r_key}.required_tiers 必须是非空字符串列表"
                )

    if "rotator" in parsed and parsed["rotator"] is not None:
        rot = parsed["rotator"]
        if not isinstance(rot, dict):
            raise ValueError("rotator 必须是字典结构")
        for num_field in (
            "max_retries",
            "stickiness_bonus",
            "stickiness_threshold",
            "drip_penalty",
        ):
            if num_field in rot and not _is_nonneg_num(rot[num_field]):
                raise ValueError(f"rotator.{num_field} 必须是非负数字")
        if "stickiness_threshold" in rot:
            thresh = float(str(rot["stickiness_threshold"]))
            if thresh > 1.0:
                raise ValueError("rotator.stickiness_threshold 必须在 0.0 ~ 1.0 之间")
        if "tier_weights" in rot:
            tw = rot["tier_weights"]
            if not isinstance(tw, dict) or not all(
                isinstance(v, (int, float)) and not isinstance(v, bool)
                for v in tw.values()
            ):
                raise ValueError("rotator.tier_weights 必须是数字映射字典")
        if "cooldowns" in rot:
            cds = rot["cooldowns"]
            if not isinstance(cds, dict) or not all(
                _is_nonneg_num(v) for v in cds.values()
            ):
                raise ValueError("rotator.cooldowns 必须是非负数字映射字典")
        if "quota_reset" in rot and rot["quota_reset"] is not None:
            qr = rot["quota_reset"]
            if not isinstance(qr, dict):
                raise ValueError("rotator.quota_reset 必须是字典结构")
            if "timezone" in qr:
                tz = qr["timezone"]
                if not isinstance(tz, str) or not tz.strip():
                    raise ValueError("rotator.quota_reset.timezone 必须是非空字符串")
                try:
                    from zoneinfo import ZoneInfo

                    ZoneInfo(tz.strip())
                except Exception as e:
                    raise ValueError(
                        f"rotator.quota_reset.timezone 不是有效的 IANA 时区: {tz}"
                    ) from e
            for hf in ("hour", "minute"):
                if hf in qr:
                    hv = qr[hf]
                    limit = 23 if hf == "hour" else 59
                    if (
                        not isinstance(hv, int)
                        or isinstance(hv, bool)
                        or hv < 0
                        or hv > limit
                    ):
                        raise ValueError(
                            f"rotator.quota_reset.{hf} 必须是 0~{limit} 之间的整数"
                        )
        if "network" in rot and rot["network"] is not None:
            net = rot["network"]
            if not isinstance(net, dict):
                raise ValueError("rotator.network 必须是字典结构")
            for nk in (
                "same_account_retries",
                "rotate_after",
                "retry_backoff_seconds",
                "avoid_seconds",
            ):
                if nk in net and not _is_nonneg_num(net[nk]):
                    raise ValueError(f"rotator.network.{nk} 必须是非负数字")
        if "experimental_routing" in rot and rot["experimental_routing"] is not None:
            er = rot["experimental_routing"]
            if not isinstance(er, dict):
                raise ValueError("rotator.experimental_routing 必须是字典结构")
            for bk in (
                "enabled",
                "prefer_free_for_unassigned",
                "same_tier_failover",
                "independent_model_quotas",
            ):
                if bk in er and not isinstance(er[bk], bool):
                    raise ValueError(f"rotator.experimental_routing.{bk} 必须是布尔值")
            raw_am = er.get("account_models")
            if raw_am is not None:
                if not isinstance(raw_am, dict):
                    raise ValueError(
                        "rotator.experimental_routing.account_models 必须是字典结构"
                    )
                for aid, mlist in raw_am.items():
                    if not isinstance(aid, str) or not aid.strip():
                        raise ValueError(
                            "rotator.experimental_routing.account_models 的账号 ID 必须是非空字符串"
                        )
                    if not isinstance(mlist, list) or not all(
                        isinstance(m, str) for m in mlist
                    ):
                        raise ValueError(
                            f"rotator.experimental_routing.account_models.{aid} 必须是字符串列表"
                        )

    if "model_aliases" in parsed and parsed["model_aliases"] is not None:
        ma = parsed["model_aliases"]
        if not isinstance(ma, dict):
            raise ValueError("model_aliases 必须是字典结构")
        if "enabled" in ma and not isinstance(ma["enabled"], bool):
            raise ValueError("model_aliases.enabled 必须是布尔值")
        if "fallback" in ma and (
            not isinstance(ma["fallback"], str) or not ma["fallback"].strip()
        ):
            raise ValueError("model_aliases.fallback 必须是非空字符串")
        raw_map = ma.get("mapping")
        if raw_map is not None:
            if not isinstance(raw_map, dict):
                raise ValueError("model_aliases.mapping 必须是字典结构")
            for mk, mv in raw_map.items():
                if not isinstance(mk, str) or not mk.strip():
                    raise ValueError("model_aliases.mapping 的键必须是非空字符串")
                if not isinstance(mv, str) or not mv.strip():
                    raise ValueError("model_aliases.mapping 的值必须是非空字符串")

    if "enhancements" in parsed and parsed["enhancements"] is not None:
        enh = parsed["enhancements"]
        if not isinstance(enh, dict):
            raise ValueError("enhancements 必须是字典结构")
        at = enh.get("anti_truncation")
        if at is not None:
            if not isinstance(at, dict):
                raise ValueError("enhancements.anti_truncation 必须是字典结构")
            if "enabled" in at and not isinstance(at["enabled"], bool):
                raise ValueError("enhancements.anti_truncation.enabled 必须是布尔值")
            if "ignore_client_max_tokens" in at and not isinstance(
                at["ignore_client_max_tokens"], bool
            ):
                raise ValueError(
                    "enhancements.anti_truncation.ignore_client_max_tokens 必须是布尔值"
                )
            tool_name_val = at.get("tool_name")
            if tool_name_val is not None and (
                not isinstance(tool_name_val, str) or not tool_name_val.strip()
            ):
                raise ValueError(
                    "enhancements.anti_truncation.tool_name 必须是非空字符串"
                )
            # 旧配置里的 mode / max_rounds / continue_prompt 已不再生效（续写已下线），
            # 但允许原样存在（不报错），方便老 config.yaml 平滑升级。
        fs = enh.get("fake_stream")
        if fs is not None:
            if not isinstance(fs, dict):
                raise ValueError("enhancements.fake_stream 必须是字典结构")
            if "enabled" in fs and not isinstance(fs["enabled"], bool):
                raise ValueError("enhancements.fake_stream.enabled 必须是布尔值")
            for fk, limit in (("chunk_chars", 4000), ("chunk_delay_ms", 5000)):
                if fk in fs:
                    val = fs[fk]
                    if (
                        not isinstance(val, int)
                        or isinstance(val, bool)
                        or val < 0
                        or val > limit
                    ):
                        raise ValueError(
                            f"enhancements.fake_stream.{fk} 必须是 0~{limit} 的整数"
                        )
        ar = enh.get("auto_retry")
        if ar is not None:
            if not isinstance(ar, dict):
                raise ValueError("enhancements.auto_retry 必须是字典结构")
            if "enabled" in ar and not isinstance(ar["enabled"], bool):
                raise ValueError("enhancements.auto_retry.enabled 必须是布尔值")
            if "max_retries" in ar:
                mr = ar["max_retries"]
                if not isinstance(mr, int) or isinstance(mr, bool) or mr < 0 or mr > 10:
                    raise ValueError(
                        "enhancements.auto_retry.max_retries 必须是 0~10 的整数"
                    )
        cr = enh.get("cache_replay")
        if cr is not None:
            if not isinstance(cr, dict):
                raise ValueError("enhancements.cache_replay 必须是字典结构")
            if "enabled" in cr and not isinstance(cr["enabled"], bool):
                raise ValueError("enhancements.cache_replay.enabled 必须是布尔值")
            if "ttl_seconds" in cr:
                ttl = cr["ttl_seconds"]
                if (
                    not isinstance(ttl, int)
                    or isinstance(ttl, bool)
                    or ttl < 30
                    or ttl > 3600
                ):
                    raise ValueError(
                        "enhancements.cache_replay.ttl_seconds 必须是 30~3600 的整数"
                    )
            if "max_entries" in cr:
                me = cr["max_entries"]
                if (
                    not isinstance(me, int)
                    or isinstance(me, bool)
                    or me < 1
                    or me > 100
                ):
                    raise ValueError(
                        "enhancements.cache_replay.max_entries 必须是 1~100 的整数"
                    )
        hnt = enh.get("hide_native_thinking")
        if hnt is not None:
            if not isinstance(hnt, dict):
                raise ValueError("enhancements.hide_native_thinking 必须是字典结构")
            if "enabled" in hnt and not isinstance(hnt["enabled"], bool):
                raise ValueError(
                    "enhancements.hide_native_thinking.enabled 必须是布尔值"
                )
        mc = enh.get("model_catalog")
        if mc is not None:
            if not isinstance(mc, dict):
                raise ValueError("enhancements.model_catalog 必须是字典结构")
            for list_key in ("disabled_categories", "disabled_models"):
                if (
                    list_key in mc
                    and mc[list_key] is not None
                    and not isinstance(mc[list_key], list)
                ):
                    raise ValueError(
                        f"enhancements.model_catalog.{list_key} 必须是列表"
                    )
            for dict_key in (
                "disabled_variants",
                "enabled_thinking_variants",
                "image_defaults",
                "enabled_image_variants",
            ):
                if (
                    dict_key in mc
                    and mc[dict_key] is not None
                    and not isinstance(mc[dict_key], dict)
                ):
                    raise ValueError(
                        f"enhancements.model_catalog.{dict_key} 必须是字典结构"
                    )

    # 校验 model_defaults（防止把无法编译的错误规则保存进 config.yaml 导致后续全部调用失败）
    if "model_defaults" in parsed and parsed["model_defaults"] is not None:
        md = parsed["model_defaults"]
        if not isinstance(md, dict):
            raise ValueError("model_defaults 必须是字典结构")
        raw_profiles = md.get("profiles")
        if raw_profiles is not None:
            if not isinstance(raw_profiles, list):
                raise ValueError("model_defaults.profiles 必须是列表结构")
            for idx, item in enumerate(raw_profiles):
                if not isinstance(item, dict):
                    raise ValueError(
                        f"model_defaults.profiles[{idx}] 必须是字典对象（不能留空）"
                    )
                raw_match = item.get("match")
                if raw_match is not None:
                    if not isinstance(raw_match, dict):
                        raise ValueError(
                            f"model_defaults.profiles[{idx}].match 必须是字典结构"
                        )
                    for mk in ("contains", "prefixes", "exact"):
                        mv = raw_match.get(mk)
                        if mv is not None and (
                            not isinstance(mv, list)
                            or not all(isinstance(x, str) for x in mv)
                        ):
                            raise ValueError(
                                f"model_defaults.profiles[{idx}].match.{mk} 必须是字符串列表"
                            )
                try:
                    _profile_from_mapping(item)
                except Exception as exc:
                    raise ValueError(
                        f"model_defaults.profiles[{idx}] ({item.get('name') or '未命名'}) 规则无效: {exc}"
                    ) from exc
        raw_models = md.get("models")
        if raw_models is not None:
            if not isinstance(raw_models, dict):
                raise ValueError("model_defaults.models 必须是字典结构")
            for m_key, m_val in raw_models.items():
                if m_val is None:
                    continue
                if not isinstance(m_val, dict):
                    raise ValueError(f"model_defaults.models.{m_key} 必须是字典对象")
                try:
                    _defaults_from_mapping(m_val)
                except Exception as exc:
                    raise ValueError(
                        f"model_defaults.models.{m_key} 规则无效: {exc}"
                    ) from exc

    # 校验 cookie_keepalive（防止把保活间隔写成文字导致后台续期任务崩溃）
    if "cookie_keepalive" in parsed and parsed["cookie_keepalive"] is not None:
        ck = parsed["cookie_keepalive"]
        if not isinstance(ck, dict):
            raise ValueError("cookie_keepalive 必须是字典结构")
        for num_key, lo, hi in (
            ("interval_minutes", 1.0, 240.0),
            ("browser_interval_minutes", 3.0, 720.0),
            ("extension_interval_minutes", 1.0, 240.0),
        ):
            if num_key in ck and ck[num_key] is not None:
                v = ck[num_key]
                if (
                    isinstance(v, bool)
                    or not isinstance(v, (int, float))
                    or not math.isfinite(float(v))
                    or float(v) < lo
                    or float(v) > hi
                ):
                    raise ValueError(
                        f"cookie_keepalive.{num_key} 必须是 {lo:g}~{hi:g} 之间的数字"
                    )
        if "browser_mode" in ck and ck["browser_mode"] is not None:
            bm = ck["browser_mode"]
            if bm is not False and (
                not isinstance(bm, str)
                or bm.strip() not in ("off", "hidden", "headless")
            ):
                raise ValueError(
                    "cookie_keepalive.browser_mode 必须是 'off'、'hidden' 或 'headless'"
                )

    # 校验 api_keys 与 api_key_templates 限额与过期时间（禁止写错静默变成不限制或时间戳溢出）
    from aistudio_api.application.api_key_policy import (
        parse_expires_at,
        validate_strict_non_negative_int,
    )

    if "api_keys" in parsed and parsed["api_keys"] is not None:
        raw_ak = parsed["api_keys"]
        if not isinstance(raw_ak, (list, str)):
            raise ValueError("api_keys 必须是列表或字符串")
        seen_api_keys: set[str] = set()
        if isinstance(raw_ak, list):
            for idx, entry in enumerate(raw_ak):
                if isinstance(entry, str):
                    clean_k = entry.strip()
                    if clean_k:
                        if clean_k in seen_api_keys:
                            raise ValueError(
                                f"api_keys[{idx}] 存在重复的 API Key，请去重后再保存"
                            )
                        seen_api_keys.add(clean_k)
                    continue
                if not isinstance(entry, dict):
                    raise ValueError(f"api_keys[{idx}] 必须是字符串或字典对象")
                raw_k = entry.get("key")
                if isinstance(raw_k, str) and raw_k.strip():
                    clean_k = raw_k.strip()
                    if clean_k in seen_api_keys:
                        raise ValueError(
                            f"api_keys[{idx}] 存在重复的 API Key，请去重后再保存"
                        )
                    seen_api_keys.add(clean_k)
                for lf in ("rpm_limit", "daily_limit", "total_limit"):
                    if lf in entry and entry[lf] is not None:
                        validate_strict_non_negative_int(
                            entry[lf], f"api_keys[{idx}].{lf}"
                        )
                _validate_allowed_models(
                    entry.get("allowed_models"), f"api_keys[{idx}]"
                )
                if "model_limits" in entry and entry["model_limits"] is not None:
                    ml = entry["model_limits"]
                    if not isinstance(ml, dict):
                        raise ValueError(f"api_keys[{idx}].model_limits 必须是字典结构")
                    for mk, mv in ml.items():
                        if not isinstance(mv, dict):
                            raise ValueError(
                                f"api_keys[{idx}].model_limits.{mk} 必须是字典对象"
                            )
                        for lf in ("rpm_limit", "daily_limit", "total_limit"):
                            if lf in mv and mv[lf] is not None:
                                validate_strict_non_negative_int(
                                    mv[lf], f"api_keys[{idx}].model_limits.{mk}.{lf}"
                                )
                if (
                    "expires_at" in entry
                    and entry["expires_at"] is not None
                    and str(entry["expires_at"]).strip()
                ):
                    parse_expires_at(entry["expires_at"], strict=True)
        elif isinstance(raw_ak, str):
            for line in raw_ak.splitlines():
                for part in line.split(","):
                    clean_k = part.strip()
                    if not clean_k:
                        continue
                    if clean_k in seen_api_keys:
                        raise ValueError("api_keys 存在重复的 API Key，请去重后再保存")
                    seen_api_keys.add(clean_k)

    if "api_key_templates" in parsed and parsed["api_key_templates"] is not None:
        raw_tpls = parsed["api_key_templates"]
        if not isinstance(raw_tpls, list):
            raise ValueError("api_key_templates 必须是列表结构")
        for idx, tpl in enumerate(raw_tpls):
            if not isinstance(tpl, dict):
                raise ValueError(f"api_key_templates[{idx}] 必须是字典对象")
            _validate_allowed_models(
                tpl.get("allowed_models"), f"api_key_templates[{idx}]"
            )
            for lf in (
                "rpm_limit",
                "daily_limit",
                "total_limit",
                "default_expire_value",
            ):
                if lf in tpl and tpl[lf] is not None:
                    validate_strict_non_negative_int(
                        tpl[lf], f"api_key_templates[{idx}].{lf}"
                    )

    # 校验 server 监听地址与端口
    if "server" in parsed and parsed["server"] is not None:
        srv = parsed["server"]
        if not isinstance(srv, dict):
            raise ValueError("server 必须是字典结构")
        normalize_server_settings(srv, strict=True)

    # 校验 logging.dump_dir 安全边界（禁止指向 static/ 或越权路径）
    if "logging" in parsed and isinstance(parsed["logging"], dict):
        raw_dd = parsed["logging"].get("dump_dir")
        if raw_dd is not None and str(raw_dd).strip():
            from aistudio_api.infrastructure.utils.logger import validate_safe_dump_dir

            validate_safe_dump_dir(str(raw_dd).strip())


def get_configured_presets(
    config_path: str | os.PathLike[str] | None = None,
) -> list[dict[str, object]]:
    """获取 config.yaml 中配置的预设方案列表。"""
    resolved_path = _resolve_config_path(config_path)
    config = _load_yaml_config(resolved_path)
    raw_presets = config.get("account_presets")
    if isinstance(raw_presets, list):
        return [p for p in raw_presets if isinstance(p, dict)]
    def_presets = _default_config().get("account_presets")
    if isinstance(def_presets, list):
        return [p for p in def_presets if isinstance(p, dict)]
    return []


def get_configured_rotator_settings(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """获取 config.yaml 中配置的 rotator 调度策略、打分权重与冷却时间，缺失子项自动用系统默认配置补齐。"""
    resolved_path = _resolve_config_path(config_path)
    config = _load_yaml_config(resolved_path)
    def_rotator = _default_config().get("rotator")
    merged: dict[str, object] = (
        dict(def_rotator) if isinstance(def_rotator, dict) else {}
    )
    raw_rotator = config.get("rotator")
    if isinstance(raw_rotator, dict):
        for key, val in raw_rotator.items():
            if isinstance(val, dict) and isinstance(merged.get(key), dict):
                sub = dict(merged[key])  # type: ignore[arg-type]
                sub.update(val)
                merged[key] = sub
            elif val is not None:
                merged[key] = val
    return merged


def get_configured_quota_reset(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """获取每日额度刷新时刻配置（时区 + 小时 + 分钟），缺失时回退为北京时间 16:00。"""
    defaults = {"timezone": "Asia/Shanghai", "hour": 16, "minute": 0}
    raw_rotator = get_configured_rotator_settings(config_path)
    raw_reset = (
        raw_rotator.get("quota_reset") if isinstance(raw_rotator, dict) else None
    )
    if not isinstance(raw_reset, dict):
        def_rotator = _default_config().get("rotator")
        raw_reset = (
            def_rotator.get("quota_reset") if isinstance(def_rotator, dict) else None
        )
    if not isinstance(raw_reset, dict):
        return defaults

    tz_val = str(raw_reset.get("timezone") or defaults["timezone"]).strip()
    try:
        hour_val = int(str(raw_reset.get("hour", defaults["hour"])))
    except (TypeError, ValueError):
        hour_val = int(str(defaults["hour"]))
    try:
        minute_val = int(str(raw_reset.get("minute", defaults["minute"])))
    except (TypeError, ValueError):
        minute_val = int(str(defaults["minute"]))
    if not 0 <= hour_val <= 23:
        hour_val = int(str(defaults["hour"]))
    if not 0 <= minute_val <= 59:
        minute_val = int(str(defaults["minute"]))
    return {
        "timezone": tz_val or str(defaults["timezone"]),
        "hour": hour_val,
        "minute": minute_val,
    }


def get_configured_network_policy(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """获取网络类故障处置策略（同账号重试次数、退避基数、轮询阈值、规避时长）。"""
    defaults: dict[str, object] = {
        "same_account_retries": 2,
        "retry_backoff_seconds": 0.8,
        "rotate_after": 2,
        "avoid_seconds": 20,
    }
    raw_rotator = get_configured_rotator_settings(config_path)
    raw_net = raw_rotator.get("network") if isinstance(raw_rotator, dict) else None
    if not isinstance(raw_net, dict):
        def_rotator = _default_config().get("rotator")
        raw_net = def_rotator.get("network") if isinstance(def_rotator, dict) else None
    if not isinstance(raw_net, dict):
        return defaults

    def _num(key: str, *, integer: bool) -> float | int | None:
        if key not in raw_net:
            return None
        raw_val = raw_net[key]
        if not isinstance(raw_val, (int, float)) or isinstance(raw_val, bool):
            return None
        val = float(raw_val)
        if val < 0:
            return None
        return int(val) if integer else val

    merged = dict(defaults)
    for key, integer in (
        ("same_account_retries", True),
        ("rotate_after", True),
        ("retry_backoff_seconds", False),
        ("avoid_seconds", False),
    ):
        parsed = _num(key, integer=integer)
        if parsed is not None:
            merged[key] = parsed
    return merged


def get_configured_experimental_routing(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """获取实验性智能切号与模型专号路由配置（默认关闭，开启后才生效）。"""
    defaults: dict[str, object] = {
        "enabled": False,
        "prefer_free_for_unassigned": True,
        "same_tier_failover": True,
        "independent_model_quotas": True,
        "account_models": {},
    }
    raw_rotator = get_configured_rotator_settings(config_path)
    raw_er = (
        raw_rotator.get("experimental_routing")
        if isinstance(raw_rotator, dict)
        else None
    )
    if not isinstance(raw_er, dict):
        return {
            **defaults,
            "account_models": {},
        }

    normalized_am: dict[str, list[str]] = {}
    raw_am = raw_er.get("account_models")
    if isinstance(raw_am, dict):
        for raw_aid, raw_models in raw_am.items():
            aid = str(raw_aid or "").strip()
            if not aid or not isinstance(raw_models, list):
                continue
            deduped: list[str] = []
            seen: set[str] = set()
            for item in raw_models:
                if not isinstance(item, str):
                    continue
                norm = normalize_model_name(item)
                if norm and norm not in seen:
                    seen.add(norm)
                    deduped.append(norm)
            if deduped:
                normalized_am[aid] = deduped

    return {
        "enabled": bool(raw_er.get("enabled", False)),
        "prefer_free_for_unassigned": bool(
            raw_er.get("prefer_free_for_unassigned", True)
        ),
        "same_tier_failover": bool(raw_er.get("same_tier_failover", True)),
        "independent_model_quotas": bool(raw_er.get("independent_model_quotas", True)),
        "account_models": normalized_am,
    }


def get_configured_model_aliases(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """获取模型名兼容配置（enabled / fallback / mapping）。"""
    defaults = _default_config().get("model_aliases")
    default_map = dict(defaults) if isinstance(defaults, dict) else {}
    config = _load_yaml_config(_resolve_config_path(config_path))
    raw = config.get("model_aliases")
    if not isinstance(raw, dict):
        return default_map
    merged = dict(default_map)
    merged.update(raw)
    raw_mapping = raw.get("mapping")
    default_mapping = default_map.get("mapping")
    if isinstance(raw_mapping, dict) and isinstance(default_mapping, dict):
        combined = dict(default_mapping)
        combined.update({str(k): str(v) for k, v in raw_mapping.items()})
        merged["mapping"] = combined
    return merged


def _keepalive_override_path() -> Path:
    """控制台改过的保活设置在 data/keepalive_override.json，优先于 config.yaml。"""
    from aistudio_api.config import settings

    return Path(settings.data_dir) / "keepalive_override.json"


def set_cookie_keepalive(
    payload: dict[str, object],
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """把控制台改的保活参数落盘（独立 json，持 CONFIG_FILE_LOCK 原子替换）。"""
    from aistudio_api.infrastructure.utils.common import atomic_write_text

    with CONFIG_FILE_LOCK:
        current = get_configured_cookie_keepalive(config_path)
        merged = dict(current)
        if isinstance(payload.get("enabled"), bool):
            merged["enabled"] = payload["enabled"]
        if isinstance(payload.get("refresh_on_expired"), bool):
            merged["refresh_on_expired"] = payload["refresh_on_expired"]
        if isinstance(payload.get("allow_direct_rotate"), bool):
            merged["allow_direct_rotate"] = payload["allow_direct_rotate"]
        interval = payload.get("interval_minutes")
        if isinstance(interval, (int, float)) and not isinstance(interval, bool):
            merged["interval_minutes"] = max(1.0, min(240.0, float(interval)))
        b_interval = payload.get("browser_interval_minutes")
        if isinstance(b_interval, (int, float)) and not isinstance(b_interval, bool):
            merged["browser_interval_minutes"] = max(3.0, min(720.0, float(b_interval)))
        b_mode = payload.get("browser_mode")
        if isinstance(b_mode, str) and b_mode.strip() in ("hidden", "headless", "off"):
            merged["browser_mode"] = b_mode.strip()
        e_interval = payload.get("extension_interval_minutes")
        if isinstance(e_interval, (int, float)) and not isinstance(e_interval, bool):
            merged["extension_interval_minutes"] = max(
                1.0, min(240.0, float(e_interval))
            )
        path = _keepalive_override_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            path, json.dumps(merged, ensure_ascii=False, indent=2) + "\n", mode=0o600
        )
        return merged


def get_configured_cookie_keepalive(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """Cookie 自动保活配置（默认开启，每 5 分钟续期一次）。

    优先级：``data/keepalive_override.json``（控制台修改） > ``config.yaml`` > 内置默认。
    """
    default_cfg: dict[str, object] = {
        "enabled": True,
        "interval_minutes": 60,
        "refresh_on_expired": True,
        # 静默浏览器刷新：默认 off（由扩展被动监听 Cookie 变更同步，避免定时建/关标签页触发 Google 风控）
        "browser_mode": "off",
        "browser_interval_minutes": 60,
        # 浏览器扩展被动读取本地 Cookie 推送间隔（分钟，纯本地读取，不主动请求 Google）
        "extension_interval_minutes": 30,
        # 是否允许 Python httpx 直连 accounts.google.com/RotateCookies 主动轮换 Cookie：
        # 默认严格关闭！Python OpenSSL TLS + 伪造 UA 与真实浏览器争抢轮换 PSIDTS/SIDCC
        # 是触发 Google「设备不安全/强制退出全部账号」的头号元凶。
        "allow_direct_rotate": False,
    }
    config = _load_yaml_config(_resolve_config_path(config_path))
    raw = config.get("cookie_keepalive")
    override: dict[str, object] = {}
    try:
        ov_path = _keepalive_override_path()
        if ov_path.is_file():
            parsed = json.loads(ov_path.read_text(encoding="utf-8-sig"))
            if isinstance(parsed, dict):
                override = parsed
    except Exception:
        override = {}
    if not isinstance(raw, dict):
        raw = {}

    def _safe_clamped_float(val: object, default: float, lo: float, hi: float) -> float:
        if isinstance(val, bool) or val is None:
            return default
        try:
            num = float(val)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default
        if not math.isfinite(num):
            return default
        return max(lo, min(hi, num))

    def _normalize_browser_mode(val: object, default: str) -> str:
        # PyYAML (YAML 1.1) 会把未加引号的 browser_mode: off 解析为布尔值 False
        if val is False:
            return "off"
        if isinstance(val, str) and val.strip().lower() in (
            "hidden",
            "headless",
            "off",
        ):
            return val.strip().lower()
        return default

    merged = dict(default_cfg)
    if isinstance(raw.get("enabled"), bool):
        merged["enabled"] = raw["enabled"]
    if isinstance(raw.get("refresh_on_expired"), bool):
        merged["refresh_on_expired"] = raw["refresh_on_expired"]
    if isinstance(raw.get("allow_direct_rotate"), bool):
        merged["allow_direct_rotate"] = raw["allow_direct_rotate"]
    merged["interval_minutes"] = _safe_clamped_float(
        raw.get("interval_minutes"), float(default_cfg["interval_minutes"]), 1.0, 240.0
    )
    merged["browser_interval_minutes"] = _safe_clamped_float(
        raw.get("browser_interval_minutes"),
        float(default_cfg["browser_interval_minutes"]),
        3.0,
        720.0,
    )
    merged["extension_interval_minutes"] = _safe_clamped_float(
        raw.get("extension_interval_minutes"),
        float(default_cfg["extension_interval_minutes"]),
        1.0,
        240.0,
    )
    merged["browser_mode"] = _normalize_browser_mode(
        raw.get("browser_mode"), str(default_cfg["browser_mode"])
    )
    # 控制台保存的覆盖值优先级最高
    if isinstance(override.get("enabled"), bool):
        merged["enabled"] = override["enabled"]
    if isinstance(override.get("refresh_on_expired"), bool):
        merged["refresh_on_expired"] = override["refresh_on_expired"]
    if isinstance(override.get("allow_direct_rotate"), bool):
        merged["allow_direct_rotate"] = override["allow_direct_rotate"]
    if "interval_minutes" in override:
        merged["interval_minutes"] = _safe_clamped_float(
            override.get("interval_minutes"),
            float(merged["interval_minutes"]),
            1.0,
            240.0,
        )
    if "browser_interval_minutes" in override:
        merged["browser_interval_minutes"] = _safe_clamped_float(
            override.get("browser_interval_minutes"),
            float(merged["browser_interval_minutes"]),
            3.0,
            720.0,
        )
    if "browser_mode" in override:
        merged["browser_mode"] = _normalize_browser_mode(
            override.get("browser_mode"), str(merged["browser_mode"])
        )
    if "extension_interval_minutes" in override:
        merged["extension_interval_minutes"] = _safe_clamped_float(
            override.get("extension_interval_minutes"),
            float(merged["extension_interval_minutes"]),
            1.0,
            240.0,
        )
    return merged


def get_configured_enhancements(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """获取网关增强能力配置（抗截断 / 假流式）。"""
    defaults = _default_config().get("enhancements")
    default_cfg = defaults if isinstance(defaults, dict) else {}
    config = _load_yaml_config(_resolve_config_path(config_path))
    raw = config.get("enhancements")
    if not isinstance(raw, dict):
        return dict(default_cfg)
    merged: dict[str, object] = {}
    for section, def_val in default_cfg.items():
        base = dict(def_val) if isinstance(def_val, dict) else {}
        raw_val = raw.get(section)
        if isinstance(raw_val, dict):
            base.update(raw_val)
        merged[section] = base
    for section, raw_val in raw.items():
        if section not in merged and isinstance(raw_val, dict):
            merged[section] = raw_val
    return merged


def get_configured_auto_retry_settings() -> dict[str, int | bool]:
    """读取自动重试配置；默认关闭（0 次重试）。"""
    enh = get_configured_enhancements()
    raw = enh.get("auto_retry")
    cfg = raw if isinstance(raw, dict) else {}
    enabled = bool(cfg.get("enabled", False))
    raw_retries = cfg.get("max_retries", 0)
    try:
        max_retries = (
            int(str(raw_retries))
            if raw_retries is not None and not isinstance(raw_retries, bool)
            else 0
        )
    except (TypeError, ValueError):
        max_retries = 0
    max_retries = max(0, min(10, max_retries))
    return {"enabled": enabled, "max_retries": max_retries}


def get_configured_cache_replay_settings() -> dict[str, int | bool]:
    """读取断连后台续收与一次性缓存回放配置；默认关闭。"""
    enh = get_configured_enhancements()
    raw = enh.get("cache_replay")
    cfg = raw if isinstance(raw, dict) else {}
    enabled = bool(cfg.get("enabled", False))
    raw_ttl = cfg.get("ttl_seconds", 600)
    raw_max = cfg.get("max_entries", 20)
    try:
        ttl_seconds = (
            int(str(raw_ttl))
            if raw_ttl is not None and not isinstance(raw_ttl, bool)
            else 600
        )
    except (TypeError, ValueError):
        ttl_seconds = 600
    try:
        max_entries = (
            int(str(raw_max))
            if raw_max is not None and not isinstance(raw_max, bool)
            else 20
        )
    except (TypeError, ValueError):
        max_entries = 20
    ttl_seconds = max(30, min(3600, ttl_seconds))
    max_entries = max(1, min(100, max_entries))
    return {
        "enabled": enabled,
        "ttl_seconds": ttl_seconds,
        "max_entries": max_entries,
    }


def get_configured_hide_native_thinking(
    config_path: str | os.PathLike[str] | None = None,
) -> bool:
    """是否隐藏 Google 原生思维链输出（关闭 gc[16] 中的 mode=1）；默认关闭。"""
    enh = get_configured_enhancements(config_path)
    raw = enh.get("hide_native_thinking")
    if isinstance(raw, dict):
        return bool(raw.get("enabled", False))
    if isinstance(raw, bool):
        return raw
    return False


def resolve_model_token_limits(model_id: str | None) -> tuple[int, int]:
    """返回各模型真实支持的 (inputTokenLimit, outputTokenLimit) 默认上限。"""
    from aistudio_api.application.enhancements import split_model_flags

    raw = (model_id or "").strip().removeprefix("models/")
    base, _, _ = split_model_flags(raw)
    lowered = (base or raw).strip().lower()
    if not lowered:
        return (1_048_576, 65_536)

    # 决策 / 嵌入模型
    if "decision" in lowered:
        return (262_144, 1)
    if "embedding" in lowered:
        return (2_048, 1)

    # 生图模型（MakerSuite 上游对 3.1-flash-image / 3-pro-image / 2.5-flash-image 限制输入为 65,536）
    if any(tok in lowered for tok in ("image", "imagen", "nano-banana")):
        if "3.1-flash-lite-image" in lowered:
            return (65_536, 4_096)
        if "nano-banana-2.1" in lowered:
            return (131_072, 32_768)
        return (65_536, 32_768)

    # 语音合成 TTS
    if "tts" in lowered:
        return (8_192, 16_384)

    # 视频 / 音乐 / 实时
    if "omni" in lowered:
        return (131_072, 65_536)
    if "veo" in lowered:
        return (1_024, 8_192)
    if "lyria" in lowered:
        return (32_768, 8_192)
    if "live" in lowered or "transcribe" in lowered:
        return (131_072, 8_192)

    # 开源 Gemma 系列
    if "gemma-4" in lowered:
        return (262_144, 8_192)
    if "gemma-3" in lowered:
        return (131_072, 8_192)
    if "gemma" in lowered:
        return (8_192, 8_192)

    # Gemini 4 / 3.x / 2.5 / latest 主力对话模型
    if any(
        tok in lowered
        for tok in (
            "gemini-4",
            "gemini-3",
            "gemini-2.5",
            "gemini-pro-latest",
            "gemini-flash-latest",
            "gemini-flash-lite-latest",
            "deep-research",
            "hydrogen",
            "helium",
            "argon",
            "neon",
            "carbon",
        )
    ):
        return (1_048_576, 65_536)

    # Gemini 2.0 及更早模型
    if "gemini-2.0" in lowered or "gemini-1." in lowered:
        return (1_048_576, 8_192)

    return (1_048_576, 65_536)


def normalize_model_catalog(raw: object) -> dict[str, object]:
    """规范化客户端模型列表拉取控制配置。"""
    src = raw if isinstance(raw, dict) else {}

    def _norm_thinking(v: str) -> str:
        s = str(v or "").strip().lower().replace("_", "-").replace(" ", "-")
        if s in ("xhigh", "extra-high", "extrahigh"):
            return "xhigh"
        return s

    raw_cats = src.get("disabled_categories")
    disabled_categories = sorted(
        {
            str(x).strip().lower()
            for x in (raw_cats if isinstance(raw_cats, (list, tuple, set)) else ())
            if str(x).strip()
        }
    )

    raw_models = src.get("disabled_models")
    disabled_models = sorted(
        {
            str(x).strip().removeprefix("models/").lower()
            for x in (raw_models if isinstance(raw_models, (list, tuple, set)) else ())
            if str(x).strip().removeprefix("models/")
        }
    )

    raw_vars = src.get("disabled_variants")
    disabled_variants: dict[str, list[str]] = {}
    if isinstance(raw_vars, dict):
        for mk, mv in raw_vars.items():
            mid = str(mk).strip().removeprefix("models/").lower()
            if not mid or not isinstance(mv, (list, tuple, set)):
                continue
            cleaned = [
                v
                for v in ("流式", "假流式", "抗截断")
                if v in {str(item).strip() for item in mv}
            ]
            if cleaned:
                disabled_variants[mid] = cleaned

    valid_levels = ("minimal", "low", "medium", "high", "xhigh")
    raw_thinking = src.get("enabled_thinking_variants")
    enabled_thinking_variants: dict[str, dict[str, list[str]]] = {}
    if isinstance(raw_thinking, dict):
        for mk, mv in raw_thinking.items():
            mid = str(mk).strip().removeprefix("models/").lower()
            if not mid or not isinstance(mv, dict):
                continue
            per_var: dict[str, list[str]] = {}
            for vk in ("流式", "假流式", "抗截断"):
                lvls = mv.get(vk)
                if not isinstance(lvls, (list, tuple, set)):
                    continue
                norm_set = {_norm_thinking(str(lv)) for lv in lvls}
                cleaned_lvls = [lv for lv in valid_levels if lv in norm_set]
                if cleaned_lvls:
                    per_var[vk] = cleaned_lvls
            if per_var:
                enabled_thinking_variants[mid] = per_var

    from aistudio_api.application.enhancements import (
        format_image_variant_spec,
        normalize_image_aspect_ratio,
        normalize_image_size,
        parse_image_variant_spec,
    )

    raw_img_defaults = src.get("image_defaults")
    image_defaults: dict[str, dict[str, str]] = {}
    if isinstance(raw_img_defaults, dict):
        for mk, mv in raw_img_defaults.items():
            mid = str(mk).strip().removeprefix("models/").lower()
            if not mid or not isinstance(mv, dict):
                continue
            entry: dict[str, str] = {}
            ratio = normalize_image_aspect_ratio(
                mv.get("aspect_ratio", mv.get("aspectRatio"))
            )
            if ratio and ratio != "auto":
                entry["aspect_ratio"] = ratio
            size = normalize_image_size(mv.get("image_size", mv.get("imageSize")))
            if size and size != "auto":
                entry["image_size"] = size
            if entry:
                image_defaults[mid] = entry

    raw_img_vars = src.get("enabled_image_variants")
    enabled_image_variants: dict[str, dict[str, list[str]]] = {}
    if isinstance(raw_img_vars, dict):
        for mk, mv in raw_img_vars.items():
            mid = str(mk).strip().removeprefix("models/").lower()
            if not mid or not isinstance(mv, dict):
                continue
            per_var_img: dict[str, list[str]] = {}
            for vk in ("流式", "假流式"):
                specs = mv.get(vk)
                if not isinstance(specs, (list, tuple, set)):
                    continue
                cleaned_specs: list[str] = []
                for sp in specs:
                    r_part, s_part = parse_image_variant_spec(str(sp))
                    norm_sp = format_image_variant_spec(r_part, s_part)
                    if norm_sp and norm_sp not in cleaned_specs:
                        cleaned_specs.append(norm_sp)
                if cleaned_specs:
                    per_var_img[vk] = cleaned_specs
            if per_var_img:
                enabled_image_variants[mid] = per_var_img

    return {
        "disabled_categories": disabled_categories,
        "disabled_models": disabled_models,
        "disabled_variants": disabled_variants,
        "enabled_thinking_variants": enabled_thinking_variants,
        "image_defaults": image_defaults,
        "enabled_image_variants": enabled_image_variants,
    }


def get_configured_model_catalog(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """获取客户端模型列表拉取控制配置。"""
    enh = get_configured_enhancements(config_path=config_path)
    return normalize_model_catalog(enh.get("model_catalog"))


def get_configured_image_model_defaults(
    model_id: str | None,
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """获取指定图片模型的后台默认画幅与画质配置。"""
    clean_id = str(model_id or "").strip().removeprefix("models/").lower()
    if not clean_id:
        return {}
    catalog = get_configured_model_catalog(config_path=config_path)
    raw_defaults = catalog.get("image_defaults")
    if not isinstance(raw_defaults, dict):
        return {}
    entry = raw_defaults.get(clean_id)
    return dict(entry) if isinstance(entry, dict) else {}


def update_configured_model_catalog(
    payload: dict[str, object],
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """更新并持久化 enhancements.model_catalog 到 config.yaml，随后热重载配置缓存。"""
    target = _resolve_config_path(config_path)
    with CONFIG_FILE_LOCK:
        parsed = load_yaml_dict_for_write(target)

        enh = parsed.get("enhancements")
        enh_dict = dict(enh) if isinstance(enh, dict) else {}
        current = get_configured_model_catalog(config_path=target)
        merged = dict(current)
        for key in (
            "disabled_categories",
            "disabled_models",
            "disabled_variants",
            "enabled_thinking_variants",
            "image_defaults",
            "enabled_image_variants",
        ):
            if key in payload and payload[key] is not None:
                merged[key] = payload[key]
        normalized = normalize_model_catalog(merged)
        enh_dict["model_catalog"] = normalized
        parsed["enhancements"] = enh_dict
        validate_config_sections(parsed)

        from aistudio_api.infrastructure.utils.common import atomic_write_text

        atomic_write_text(
            target,
            yaml.safe_dump(parsed, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
        invalidate_config_cache()
        return normalized


def get_configured_paid_model_rules(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """获取 config.yaml 中配置的 paid_model_rules 付费模型判定与准入规则，若缺失安全回退至系统默认配置。"""
    resolved_path = _resolve_config_path(config_path)
    config = _load_yaml_config(resolved_path)
    raw_rules = config.get("paid_model_rules")
    if isinstance(raw_rules, dict):
        return raw_rules
    def_rules = _default_config().get("paid_model_rules")
    if isinstance(def_rules, dict):
        return def_rules
    return {}


def normalize_network_access_settings(raw: object) -> dict[str, str]:
    """规范化公网/域名调用接入偏好（mode / public_host / custom_domain）。"""
    src = raw if isinstance(raw, dict) else {}
    mode = str(src.get("mode") or "lan").strip().lower()
    if mode not in ("lan", "public", "domain"):
        mode = "lan"
    public_host = str(src.get("public_host") or "").strip()[:255]
    custom_domain = str(src.get("custom_domain") or "").strip()[:255]
    return {
        "mode": mode,
        "public_host": public_host,
        "custom_domain": custom_domain,
    }


def get_configured_network_access(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """读取 config.yaml 中持久化保存的公网 IP / 域名调用设置。"""
    resolved_path = _resolve_config_path(config_path)
    config = _load_yaml_config(resolved_path)
    return normalize_network_access_settings(config.get("network_access"))


def update_configured_network_access(
    payload: dict[str, object],
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """持久化保存公网 IP / 域名调用设置到 config.yaml。"""
    target = _resolve_config_path(config_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with CONFIG_FILE_LOCK:
        if target.exists():
            parsed = load_yaml_dict_for_write(target)
        else:
            parsed = _default_config()

        current = normalize_network_access_settings(parsed.get("network_access"))
        merged: dict[str, object] = dict(current)
        for key in ("mode", "public_host", "custom_domain"):
            if key in payload and payload[key] is not None:
                merged[key] = payload[key]
        normalized = normalize_network_access_settings(merged)
        parsed["network_access"] = normalized
        from aistudio_api.infrastructure.utils.common import atomic_write_text

        atomic_write_text(
            target,
            yaml.safe_dump(parsed, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
        invalidate_config_cache()
        return normalized


def normalize_server_settings(
    raw: object, *, strict: bool = False
) -> dict[str, object]:
    """规范化并校验服务监听地址与端口配置（server.host / server.port）。"""
    from aistudio_api.config import normalize_listen_host, normalize_listen_port

    src = raw if isinstance(raw, dict) else {}
    host = (
        normalize_listen_host(src.get("host"), strict=strict)
        if src.get("host") is not None
        else "0.0.0.0"
    )
    port = (
        normalize_listen_port(src.get("port"), strict=strict)
        if src.get("port") is not None
        else 8080
    )
    return {"host": host, "port": port}


def get_configured_server_settings(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """读取 config.yaml 中持久化保存的服务监听地址与端口配置。"""
    resolved_path = _resolve_config_path(config_path)
    config = _load_yaml_config(resolved_path)
    return normalize_server_settings(config.get("server"), strict=False)


def update_configured_server_settings(
    *,
    host: str | None = None,
    port: int | None = None,
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """持久化保存服务监听地址与端口到 config.yaml（仅修改 server 段，保留其余配置）。"""
    target = _resolve_config_path(config_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with CONFIG_FILE_LOCK:
        if target.exists():
            parsed = load_yaml_dict_for_write(target)
        else:
            parsed = _default_config()

        current = normalize_server_settings(parsed.get("server"), strict=False)
        merged: dict[str, object] = dict(current)
        if host is not None:
            merged["host"] = host
        if port is not None:
            merged["port"] = port
        normalized = normalize_server_settings(merged, strict=True)
        parsed["server"] = normalized

        from aistudio_api.infrastructure.utils.common import atomic_write_text

        atomic_write_text(
            target,
            yaml.safe_dump(parsed, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
        invalidate_config_cache()
        return normalized
