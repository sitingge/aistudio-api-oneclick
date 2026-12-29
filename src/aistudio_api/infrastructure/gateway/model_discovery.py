"""动态模型发现与元数据获取服务。"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aistudio_api.infrastructure.gateway.session import GatewaySession

from aistudio_api.infrastructure.account.cookie_parser import (
    build_makersuite_headers,
    load_cookies_from_auth_file,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("model_discovery")


# ListModels field 65 (index 64) 主能力码语义映射
MODEL_CAPABILITY_NAMES: dict[int, str] = {
    1: "chat_model",
    9: "code_execution",
    10: "function_declarations",
    12: "google_search",
    13: "url_context",
    20: "video_route",
    21: "image_route",
    25: "thinking",
    26: "live_route",
    35: "thinking_budget",
    37: "speech_route",
    43: "media_resolution",
    46: "speech_translation",
    47: "aspect_ratio",
    48: "code_assistant",
    49: "output_resolution",
    52: "thinking_level",
    53: "music_route",
    54: "image_search",
    58: "google_maps",
    59: "interaction_route",
    67: "tts_voices",
    85: "speech_metadata",
    91: "output_continuation",
}

# ListModels item[71] (thinkingConfigMetadata) 思考档位枚举映射：
# 注意：ListModels 枚举与 GenerateContent wire 枚举不同！
# 在 ListModels 中 5=xhigh（gemini-4-neon / gemini-4-hydrogen / gemini-helium），
# 6=off/none（仅出现在 gemini-live-1 / gemini-4-live 的 [6, 4, 1, 2, 3] 首位，绝不能误判成 xhigh）。
LIST_MODELS_THINKING_LEVEL_NAMES: dict[int, str] = {
    4: "minimal",
    1: "low",
    2: "medium",
    3: "high",
    5: "xhigh",
}

THINKING_LEVEL_CANONICAL_ORDER: tuple[str, ...] = (
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
)

_THINKING_LEVEL_NAME_ALIASES: dict[str, str] = {
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "extra_high": "xhigh",
    "extra-high": "xhigh",
    "extra high": "xhigh",
    "extrahigh": "xhigh",
}


def decode_list_models_thinking_level(raw: object) -> str | None:
    """将 ListModels item[71] 中的单个思考档位编码（或名称）规范化为小写档位名。"""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return LIST_MODELS_THINKING_LEVEL_NAMES.get(raw)
    if isinstance(raw, float) and raw.is_integer():
        return LIST_MODELS_THINKING_LEVEL_NAMES.get(int(raw))
    if isinstance(raw, str):
        norm = raw.strip().lower().replace("_", "-").replace(" ", "-")
        return _THINKING_LEVEL_NAME_ALIASES.get(norm)
    return None


def decode_list_models_thinking_levels(raw: object) -> list[str]:
    """将 ListModels item[71][6] 的思考档位数组解码并按 minimal→xhigh 标准顺序去重。

    兼容位置感知的 6 判定：
    - Live 模型返回 [6, 4, 1, 2, 3] 时，6 位于 4(minimal)/1(low) 之前，表示关闭思考(off)，忽略；
    - 若未来上游某对话模型把 ListModels 的 xhigh 也迁为 6（出现在 3(high) 之后且不含 5），自动识别为 xhigh。
    """
    if not isinstance(raw, (list, tuple, set)):
        return []
    ordered = list(raw) if isinstance(raw, (list, tuple)) else []
    found: set[str] = set()
    for item in raw:
        decoded = decode_list_models_thinking_level(item)
        if decoded:
            found.add(decoded)
    if ordered and "xhigh" not in found:
        int_seq: list[int] = [
            int(x)
            for x in ordered
            if not isinstance(x, bool)
            and (isinstance(x, int) or (isinstance(x, float) and x.is_integer()))
        ]
        if 6 in int_seq and 3 in int_seq and int_seq.index(6) > int_seq.index(3):
            found.add("xhigh")
    return [lvl for lvl in THINKING_LEVEL_CANONICAL_ORDER if lvl in found]


def infer_thinking_levels_for_model(model_id: str) -> tuple[list[str], str | None]:
    """离线兜底：当上游 ListModels 元数据尚未拉取到时，按模型家族推断支持的思考档位与默认档位。"""
    lowered = (model_id or "").strip().removeprefix("models/").lower()
    if not lowered:
        return [], None

    # 明确不支持思考档位切换的模型家族
    if any(
        tok in lowered
        for tok in (
            "tts",
            "veo",
            "lyria",
            "transcribe",
            "decision",
            "embedding",
            "deep-research",
            "antigravity",
            "learnlm",
            "omni",
            "2.5-flash-image",
            "3-pro-image",
            "imagen",
        )
    ):
        return [], None
    if (
        "live" in lowered
        and "extended-thinking" not in lowered
        and "3.1-flash-live" not in lowered
        and "live-duplex" not in lowered
        and lowered not in ("gemini-live-1", "gemini-4-live")
    ):
        return [], None

    # 已知支持思考档位的生图模型
    if "nano-banana-3" in lowered or "nano-banana-2.1" in lowered:
        return ["minimal", "medium", "high"], "medium"
    if "3.1-flash-image" in lowered or "3.1-flash-lite-image" in lowered:
        return ["minimal", "high"], "minimal"

    # Gemini 4 / Helium 系列
    if "helium" in lowered:
        return ["minimal", "low", "medium", "high", "xhigh"], "high"
    if "gemini-4-neon" in lowered or "gemini-4-hydrogen" in lowered:
        return ["low", "medium", "high", "xhigh"], "high"
    if (
        "gemini-4-carbon" in lowered
        or "gemini-4-argon" in lowered
        or "gemini-4" in lowered
    ):
        return ["low", "medium", "high"], "medium"

    # Gemma 4 系列（上游仅支持 minimal 与 high）
    if "gemma-4" in lowered:
        return ["minimal", "high"], "high"
    if "gemma" in lowered:
        return [], None

    # Gemini 3.x 系列
    if any(
        tok in lowered
        for tok in (
            "gemini-3.6-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-3-flash",
            "gemini-flash-lite-latest",
            "gemini-robotics-er-2",
        )
    ):
        default_lvl = (
            "minimal"
            if "lite" in lowered
            else ("high" if "3-flash" in lowered or "robotics" in lowered else "medium")
        )
        return ["minimal", "low", "medium", "high"], default_lvl
    if "gemini-3-pro" in lowered and "3.1" not in lowered:
        return ["low", "high"], "high"
    if any(
        tok in lowered
        for tok in (
            "gemini-3.8-flash",
            "gemini-3.7-flash",
            "gemini-3.5-flash",
            "gemini-3.1-pro",
            "gemini-pro-latest",
            "gemini-flash-latest",
            "gemini-2.5-",
        )
    ):
        default_lvl = "high" if "pro" in lowered else "medium"
        return ["low", "medium", "high"], default_lvl

    # 其他通用对话模型兜底
    if any(tok in lowered for tok in ("gemini", "flash", "pro")):
        return ["low", "medium", "high"], None
    return [], None


def _extract_int_list(raw: object) -> list[int]:
    if not isinstance(raw, list):
        return []
    res: list[int] = []
    for item in raw:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            res.append(item)
        elif isinstance(item, float) and item.is_integer():
            res.append(int(item))
    return res


def _extract_model_aliases(raw: object) -> list[str]:
    if not isinstance(raw, list) or not raw:
        return []
    if isinstance(raw[0], str):
        return [
            s.removeprefix("models/") for s in raw if isinstance(s, str) and s.strip()
        ]
    aliases: list[str] = []
    for item in raw:
        if (
            isinstance(item, list)
            and item
            and isinstance(item[0], str)
            and item[0].strip()
        ):
            aliases.append(item[0].removeprefix("models/"))
    return aliases


# 本地保底默认模型列表（当网络未就绪或未配置账号时使用）
_FALLBACK_MODELS = [
    {
        "id": "gemini-4-hydrogen",
        "displayName": "Gemini 4 Hydrogen",
        "description": "Gemini 4 Hydrogen flagship model",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "defaultThinkingLevel": 3,
        "thinkingLevels": [1, 2, 3, 5],
        "defaultThinkingLevelName": "high",
        "supportedThinkingLevels": ["low", "medium", "high", "xhigh"],
    },
    {
        "id": "gemini-4-argon",
        "displayName": "Gemini 4 Argon",
        "description": "Gemini 4 Argon Pro flagship model",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "paid": True,
        "accessModes": [3],
        "defaultThinkingLevel": 2,
        "thinkingLevels": [1, 2, 3],
        "defaultThinkingLevelName": "medium",
        "supportedThinkingLevels": ["low", "medium", "high"],
    },
    {
        "id": "gemini-4-neon",
        "displayName": "Gemini 4 Neon",
        "description": "Gemini 4 Neon Pro flagship model",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "paid": True,
        "accessModes": [3],
        "defaultThinkingLevel": 3,
        "thinkingLevels": [1, 2, 3, 5],
        "defaultThinkingLevelName": "high",
        "supportedThinkingLevels": ["low", "medium", "high", "xhigh"],
    },
    {
        "id": "gemini-4-carbon",
        "displayName": "Gemini 4 Carbon",
        "description": "Gemini 4 Carbon Ultra flagship model",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "paid": True,
        "accessModes": [4],
        "defaultThinkingLevel": 2,
        "thinkingLevels": [1, 2, 3],
        "defaultThinkingLevelName": "medium",
        "supportedThinkingLevels": ["low", "medium", "high"],
    },
    {
        "id": "gemini-3.8-flash",
        "displayName": "Gemini 3.8 Flash",
        "description": "Latest Gemini 3.8 Flash model",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "defaultThinkingLevel": 2,
        "thinkingLevels": [1, 2, 3],
        "defaultThinkingLevelName": "medium",
        "supportedThinkingLevels": ["low", "medium", "high"],
    },
    {
        "id": "gemini-3.7-flash",
        "displayName": "Gemini 3.7 Flash",
        "description": "Gemini 3.7 Flash default text model",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "defaultThinkingLevel": 2,
        "thinkingLevels": [1, 2, 3],
        "defaultThinkingLevelName": "medium",
        "supportedThinkingLevels": ["low", "medium", "high"],
    },
    {
        "id": "gemini-3.5-flash-lite",
        "displayName": "Gemini 3.5 Flash Lite",
        "description": "Ultra fast and lightweight model",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "defaultThinkingLevel": 4,
        "thinkingLevels": [4, 1, 2, 3],
        "defaultThinkingLevelName": "minimal",
        "supportedThinkingLevels": ["minimal", "low", "medium", "high"],
    },
    {
        "id": "gemini-3.1-pro-preview",
        "displayName": "Gemini 3.1 Pro Preview",
        "description": "Pro capabilities with complex reasoning",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "defaultThinkingLevel": 3,
        "thinkingLevels": [1, 2, 3],
        "defaultThinkingLevelName": "high",
        "supportedThinkingLevels": ["low", "medium", "high"],
    },
    {
        "id": "gemini-3.6-flash",
        "displayName": "Gemini 3.6 Flash",
        "description": "High throughput flash model",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "defaultThinkingLevel": 2,
        "thinkingLevels": [4, 1, 2, 3],
        "defaultThinkingLevelName": "medium",
        "supportedThinkingLevels": ["minimal", "low", "medium", "high"],
    },
    {
        "id": "gemini-3.5-flash",
        "displayName": "Gemini 3.5 Flash",
        "description": "Balanced high-performance flash model",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "defaultThinkingLevel": 2,
        "thinkingLevels": [1, 2, 3],
        "defaultThinkingLevelName": "medium",
        "supportedThinkingLevels": ["low", "medium", "high"],
    },
    {
        "id": "gemini-3.1-flash-image",
        "displayName": "Nano Banana 2",
        "description": "Image generation and multimodal editing",
        "inputTokenLimit": 65536,
        "outputTokenLimit": 32768,
        "defaultThinkingLevel": 4,
        "thinkingLevels": [4, 3],
        "defaultThinkingLevelName": "minimal",
        "supportedThinkingLevels": ["minimal", "high"],
    },
    {
        "id": "gemini-3-pro-image",
        "displayName": "Nano Banana Pro",
        "description": "High-fidelity multimodal generation",
        "inputTokenLimit": 65536,
        "outputTokenLimit": 32768,
        "supportedThinkingLevels": [],
    },
    {
        "id": "gemma-4-31b-it",
        "displayName": "Gemma 4 31B IT",
        "description": "Open weights flagship text model",
        "inputTokenLimit": 262144,
        "outputTokenLimit": 8192,
        "defaultThinkingLevel": 3,
        "thinkingLevels": [4, 3],
        "defaultThinkingLevelName": "high",
        "supportedThinkingLevels": ["minimal", "high"],
    },
    {
        "id": "gemma-4-26b-a4b-it",
        "displayName": "Gemma 4 26B A4B IT",
        "description": "Open weights instruction tuned model",
        "inputTokenLimit": 262144,
        "outputTokenLimit": 8192,
        "defaultThinkingLevel": 3,
        "thinkingLevels": [4, 3],
        "defaultThinkingLevelName": "high",
        "supportedThinkingLevels": ["minimal", "high"],
    },
    {
        "id": "veo-3.1-generate-preview",
        "displayName": "Veo 3.1",
        "description": "Video generation preview model",
        "inputTokenLimit": 1024,
        "outputTokenLimit": 8192,
        "supportedThinkingLevels": [],
    },
    {
        "id": "gemini-pro-latest",
        "displayName": "Gemini Pro Latest",
        "description": "Latest stable Gemini Pro alias",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "defaultThinkingLevel": 3,
        "thinkingLevels": [1, 2, 3],
        "defaultThinkingLevelName": "high",
        "supportedThinkingLevels": ["low", "medium", "high"],
    },
    {
        "id": "gemini-flash-latest",
        "displayName": "Gemini Flash Latest",
        "description": "Latest stable Gemini Flash alias",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "defaultThinkingLevel": 2,
        "thinkingLevels": [1, 2, 3],
        "defaultThinkingLevelName": "medium",
        "supportedThinkingLevels": ["low", "medium", "high"],
    },
    {
        "id": "gemini-flash-lite-latest",
        "displayName": "Gemini Flash-Lite Latest",
        "description": "Latest stable Gemini Flash Lite alias",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "defaultThinkingLevel": 4,
        "thinkingLevels": [4, 1, 2, 3],
        "defaultThinkingLevelName": "minimal",
        "supportedThinkingLevels": ["minimal", "low", "medium", "high"],
    },
    {
        "id": "gemini-3.8-flash-tts",
        "displayName": "Gemini 3.8 Flash TTS",
        "description": "Text to speech audio generation model",
        "inputTokenLimit": 8192,
        "outputTokenLimit": 16384,
        "supportedThinkingLevels": [],
    },
    {
        "id": "gemini-2.5-flash-preview-tts",
        "displayName": "Gemini 2.5 Flash Preview TTS",
        "description": "Gemini 2.5 TTS voice synthesis model",
        "inputTokenLimit": 8192,
        "outputTokenLimit": 16384,
        "supportedThinkingLevels": [],
    },
    {
        "id": "gemini-omni-1.1-flash",
        "displayName": "Gemini Omni 1.1 Flash",
        "description": "Omni multimodal text and video generation model",
        "inputTokenLimit": 131072,
        "outputTokenLimit": 65536,
        "supportedThinkingLevels": [],
    },
    {
        "id": "gemini-decision-1",
        "displayName": "Gemini Decision 1",
        "description": "Calibrated multimodal decision model for yes/no, choice, and score questions",
        "category": "decision",
        "inputTokenLimit": 262144,
        "outputTokenLimit": 1,
        "supportedGenerationMethods": ["createDecision"],
        "supportedThinkingLevels": [],
    },
]


class ModelDiscoveryService:
    """动态获取 Google AI Studio 支持的模型列表（带缓存与保底）。"""

    def __init__(self, cache_ttl_seconds: int = 600) -> None:
        self._cache_ttl = cache_ttl_seconds
        self._cached_models: list[dict[str, object]] = []
        self._last_fetched_at: float = 0.0
        self._is_fallback: bool = False
        self._last_error: str | None = None
        self._last_status_code: int | None = None
        self._failed_tiers: list[str] = []
        self._quota_family_map: dict[str, str] = {}
        self._quota_family_members: dict[str, list[str]] = {}
        self._lock = asyncio.Lock()
        self._cache_epoch: int = 0
        self._bg_refresh_task: asyncio.Task[None] | None = None
        self._bg_refresh_min_interval: float = 60.0
        self._last_bg_refresh_at: float = 0.0
        # 零额外探活的被动学习缓存：仅在真实业务请求收到上游 400 拒绝某思考档位时记录（TTL 6 小时）
        self._rejected_thinking_levels: dict[str, dict[str, float]] = {}
        self._rejected_thinking_ttl: float = 6 * 3600.0

    @property
    def is_fallback(self) -> bool:
        return self._is_fallback

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def failed_tiers(self) -> list[str]:
        return list(self._failed_tiers)

    def invalidate_cache(self, *, only_if_degraded: bool = False) -> bool:
        """Clear cached upstream model list so next discovery uses updated account/tier.

        When ``only_if_degraded=True``, skip invalidation if we already hold a healthy
        non-fallback cache with zero failed tiers so routine rolling Set-Cookie writes
        do not defeat the 600s SWR TTL on every request. When partially degraded
        (e.g. one unused tier expired), also enforce the minimum background refresh
        interval so rolling cookies do not re-trigger ListModels on every request.
        """
        if only_if_degraded:
            if (
                self._cached_models
                and not self._is_fallback
                and not self._failed_tiers
                and self._last_fetched_at > 0
            ):
                return False
            now = time.time()
            if (
                self._cached_models
                and self._last_bg_refresh_at > 0
                and (now - self._last_bg_refresh_at) < self._bg_refresh_min_interval
            ):
                return False
        else:
            # 账号增删/等级变更/启停/解除验证：重置冷却，确保下次立即刷新
            self._last_bg_refresh_at = 0.0
        self._cache_epoch += 1
        self._last_fetched_at = 0.0
        self._is_fallback = False
        self._last_error = None
        self._failed_tiers = []
        return True

    @staticmethod
    def _merge_discovered_models(
        batches: list[list[dict[str, object]]],
    ) -> list[dict[str, object]]:
        merged: list[dict[str, object]] = []
        by_id: dict[str, dict[str, object]] = {}
        for batch in batches:
            for item in batch:
                clean_id = (
                    str(item.get("id") or item.get("name") or "")
                    .removeprefix("models/")
                    .strip()
                )
                if not clean_id:
                    continue
                key = clean_id.lower()
                existing = by_id.get(key)
                if existing is None:
                    copied = dict(item)
                    by_id[key] = copied
                    merged.append(copied)
                    continue
                old_aliases = existing.get("aliases")
                new_aliases = item.get("aliases")
                if isinstance(new_aliases, list) and new_aliases:
                    combined = (
                        list(old_aliases) if isinstance(old_aliases, list) else []
                    )
                    for alias in new_aliases:
                        if alias not in combined:
                            combined.append(alias)
                    existing["aliases"] = combined
                for field_key in (
                    "capabilities",
                    "capabilityCodes",
                    "thinkingLevels",
                    "supportedThinkingLevels",
                    "voices",
                    "accessModes",
                ):
                    if not existing.get(field_key) and item.get(field_key):
                        existing[field_key] = item[field_key]
                if (
                    isinstance(existing.get("supportedThinkingLevels"), list)
                    and isinstance(item.get("supportedThinkingLevels"), list)
                    and item["supportedThinkingLevels"]
                ):
                    merged_lvls = decode_list_models_thinking_levels(
                        [
                            *existing["supportedThinkingLevels"],
                            *item["supportedThinkingLevels"],
                        ]
                    )
                    if merged_lvls:
                        existing["supportedThinkingLevels"] = merged_lvls
                if (
                    existing.get("defaultThinkingLevel") is None
                    and item.get("defaultThinkingLevel") is not None
                ):
                    existing["defaultThinkingLevel"] = item["defaultThinkingLevel"]
                if not existing.get("defaultThinkingLevelName") and item.get(
                    "defaultThinkingLevelName"
                ):
                    existing["defaultThinkingLevelName"] = item[
                        "defaultThinkingLevelName"
                    ]
                if not existing.get("thinkingLevelMetadataKnown") and item.get(
                    "thinkingLevelMetadataKnown"
                ):
                    existing["thinkingLevelMetadataKnown"] = True
        return merged

    def _collect_discovery_credentials_by_tier(
        self, session: GatewaySession | None
    ) -> list[tuple[str, list[tuple[dict[str, str], str, str, str | None]]]]:
        """按订阅等级分组收集拉取模型凭据（同等级保留所有健康备选账号，首个失败自动顺延重试）。"""
        grouped: dict[str, list[tuple[dict[str, str], str, str, str | None]]] = {}
        seen_files: set[str] = set()

        def _add(
            tier_name: str,
            ck: dict[str, str],
            au: str,
            acc_id: str | None = None,
        ) -> None:
            key = (tier_name or "Free").strip().lower() or "free"
            grouped.setdefault(key, []).append(
                (ck, str(au or "0"), tier_name or "Free", acc_id)
            )

        session_auth_file = (
            getattr(session, "_auth_file", None) if session is not None else None
        )
        if session_auth_file:
            session_cookies = load_cookies_from_auth_file(session_auth_file) or None
            if session_cookies:
                s_user = (
                    session.get_current_auth_user()
                    if session is not None and hasattr(session, "get_current_auth_user")
                    else "0"
                )
                s_tier = (
                    session.get_current_tier()
                    if session is not None and hasattr(session, "get_current_tier")
                    else "Free"
                )
                _add(str(s_tier or "Free"), session_cookies, str(s_user or "0"), None)
                seen_files.add(str(session_auth_file))

        try:
            from aistudio_api.infrastructure.account.account_store import AccountStore

            store = AccountStore()
            active = store.get_active_account()
            accounts = store.list_accounts()
        except Exception:
            accounts = []
            active = None
            store = None  # type: ignore[assignment]

        expired_ids: set[str] = set()
        try:
            from aistudio_api.api.state import runtime_state

            rotator = getattr(runtime_state, "rotator", None)
            if rotator is not None:
                for acc_id, st in rotator.get_all_stats().items():
                    if isinstance(st, dict) and st.get("session_expired"):
                        expired_ids.add(str(acc_id))
        except Exception:
            pass

        tier_rank = {
            "ultra_20x": 5,
            "ultra": 4,
            "pro": 3,
            "plus": 2,
            "free": 1,
        }
        ordered_accounts = sorted(
            [
                acc
                for acc in accounts
                if getattr(acc, "enabled", True)
                and not getattr(acc, "needs_verification", False)
            ],
            key=lambda a: (
                -tier_rank.get(str(getattr(a, "tier", "Free") or "Free").lower(), 0),
                1 if a.id in expired_ids else 0,
                0 if active and a.id == active.id else 1,
            ),
        )
        for acc in ordered_accounts:
            if store is None:
                break
            auth_path = store.get_auth_path_optional(acc.id, require_exists=True)
            if not auth_path:
                continue
            if str(auth_path) in seen_files:
                # 补齐 session 首项缺失的 account_id，方便 401 时路由到所属浏览器扩展
                for cands in grouped.values():
                    for idx, item in enumerate(cands):
                        if item[3] is None and item[1] == str(acc.auth_user or "0"):
                            cands[idx] = (item[0], item[1], item[2], acc.id)
                            break
                continue
            acc_cookies = load_cookies_from_auth_file(str(auth_path)) or None
            if not acc_cookies:
                continue
            seen_files.add(str(auth_path))
            acc_tier = str(getattr(acc, "tier", "Free") or "Free")
            _add(acc_tier, acc_cookies, str(acc.auth_user or "0"), acc.id)

        return sorted(
            grouped.items(),
            key=lambda item: -tier_rank.get(item[0], 0),
        )

    def _collect_discovery_credentials(
        self, session: GatewaySession | None
    ) -> list[tuple[dict[str, str], str, str]]:
        """兼容方法：每个订阅等级返回首选的一份凭据。"""
        groups = self._collect_discovery_credentials_by_tier(session)
        return [(cands[0][0], cands[0][1], cands[0][2]) for _, cands in groups if cands]

    async def _fetch_tier_with_failover(
        self,
        tier_key: str,
        candidates: list[tuple[dict[str, str], str, str, str | None]],
        *,
        failed_401_sessions: set[str] | None = None,
    ) -> tuple[
        str,
        list[dict[str, object]],
        tuple[dict[str, str], str, str] | None,
        str | None,
        bool,
        list[str],
    ]:
        """在同一订阅等级内按顺序尝试候选账号，首个拉取成功即停止。

        对共享同一 Google 浏览器登录态（相同 SID/SAPISID 锚点）的多登兄弟号做 401 去重：
        一旦该登录态返回 401，立即跳过同会话其余子号，避免短时间连打多次 401 触发风控。
        """
        from aistudio_api.infrastructure.account.cookie_parser import (
            compute_session_anchor,
        )

        last_err: str | None = None
        saw_401 = False
        failed_401_account_ids: list[str] = []
        for c_cookies, c_user, c_tier, c_acc_id in candidates:
            anchor = compute_session_anchor(c_cookies)
            if (
                failed_401_sessions is not None
                and anchor
                and anchor in failed_401_sessions
            ):
                saw_401 = True
                if c_acc_id and c_acc_id not in failed_401_account_ids:
                    failed_401_account_ids.append(c_acc_id)
                continue

            self._last_status_code = None
            try:
                res = await self._fetch_via_http(c_cookies, c_user, tier=c_tier)
                if res:
                    return (
                        tier_key,
                        res,
                        (c_cookies, c_user, c_tier),
                        None,
                        False,
                        [],
                    )
                if self._last_status_code == 401 or (
                    self._last_error and "401" in self._last_error
                ):
                    saw_401 = True
                    if failed_401_sessions is not None and anchor:
                        failed_401_sessions.add(anchor)
                    if c_acc_id and c_acc_id not in failed_401_account_ids:
                        failed_401_account_ids.append(c_acc_id)
                if self._last_error:
                    last_err = self._last_error
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
                logger.warning(
                    "拉取模型列表失败(tier=%s, auth_user=%s): %s",
                    c_tier,
                    c_user,
                    e,
                )
        return tier_key, [], None, last_err, saw_401, failed_401_account_ids

    async def _try_recover_401_via_extension(
        self,
        account_ids: list[str],
    ) -> tuple[bool, bool, str]:
        """委托统一的防风控 401 续票协调器（单飞 + 归属浏览器强绑定 + 全局 10m/15m 冷却）。"""
        from aistudio_api.application.session_recovery import recover_session_on_401

        target_acc_id = next((aid for aid in account_ids if aid), None)
        if not target_acc_id:
            return False, False, "none"

        res = await recover_session_on_401(
            account_id=target_acc_id,
            local_reason="model_discovery_401",
            tab_reason="model_discovery_401_tab",
            allow_tab_fallback=True,
            accept_updated_on_tab=True,
        )
        return res.recovered, res.needs_login, res.stage

    async def _run_tier_discovery(
        self,
        tier_groups: list[
            tuple[str, list[tuple[dict[str, str], str, str, str | None]]]
        ],
    ) -> tuple[
        list[list[dict[str, object]]],
        tuple[dict[str, str], str, str] | None,
        list[str],
        list[str],
        bool,
        list[str],
    ]:
        batches: list[list[dict[str, object]]] = []
        first_ok_cred: tuple[dict[str, str], str, str] | None = None
        failed_tiers: list[str] = []
        tier_errors: list[str] = []
        any_401 = False
        failed_401_ids: list[str] = []
        # 跨档共享已确认 401 的浏览器会话锚点，避免同会话多登子号被并发连打多次 401
        failed_401_sessions: set[str] = set()

        for t_key, cands in tier_groups:
            (
                _,
                res,
                ok_cred,
                err,
                saw_401,
                acc_401_ids,
            ) = await self._fetch_tier_with_failover(
                t_key,
                cands,
                failed_401_sessions=failed_401_sessions,
            )
            if res:
                batches.append(res)
                if first_ok_cred is None and ok_cred is not None:
                    first_ok_cred = ok_cred
            else:
                failed_tiers.append(t_key)
                if err:
                    tier_errors.append(f"{t_key}: {err}")
                if saw_401:
                    any_401 = True
                    for aid in acc_401_ids:
                        if aid not in failed_401_ids:
                            failed_401_ids.append(aid)
        return (
            batches,
            first_ok_cred,
            failed_tiers,
            tier_errors,
            any_401,
            failed_401_ids,
        )

    def _schedule_background_refresh(
        self, *, session: GatewaySession | None = None
    ) -> None:
        """在不阻塞当前对话请求的前提下，在后台触发一次去重且带最短间隔节流的模型列表刷新。"""
        if self._bg_refresh_task is not None and not self._bg_refresh_task.done():
            return
        now = time.time()
        if (
            self._last_bg_refresh_at > 0
            and (now - self._last_bg_refresh_at) < self._bg_refresh_min_interval
        ):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._last_bg_refresh_at = now

        async def _worker() -> None:
            try:
                await self.get_models(force_refresh=True, session=session)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("后台刷新上游模型列表失败: %s", exc)

        self._bg_refresh_task = loop.create_task(_worker())

    async def get_models(
        self,
        *,
        force_refresh: bool = False,
        cookies: dict[str, str] | None = None,
        auth_user: str = "0",
        session: GatewaySession | None = None,
    ) -> list[dict[str, object]]:
        """获取可用模型列表（优先聚合号池各等级账号所见模型；缓存过期时 SWR 后台静默刷新，不阻塞对话请求）。"""
        now = time.time()
        if (
            not force_refresh
            and self._is_fallback
            and self._cached_models
            and cookies is None
            and self._last_bg_refresh_at > 0
            and (now - self._last_bg_refresh_at) < self._bg_refresh_min_interval
        ):
            return self._cached_models
        if not force_refresh and not self._is_fallback and self._cached_models:
            if now - self._last_fetched_at < self._cache_ttl:
                return self._cached_models
            # Stale-While-Revalidate: 已有真实上游模型缓存且非显式强制刷新时，
            # 0ms 返回现有列表并触发后台刷新，避免每 10 分钟同步卡住聊天请求 6~8 秒。
            if cookies is None:
                self._schedule_background_refresh(session=session)
                return self._cached_models

        async with self._lock:
            # 双重检查（含失败回退冷却窗口：防止首个请求失败后，排队等待锁的并发请求逐个再次撞上游）
            now_locked = time.time()
            if (
                not force_refresh
                and self._is_fallback
                and self._cached_models
                and cookies is None
                and self._last_bg_refresh_at > 0
                and (now_locked - self._last_bg_refresh_at)
                < self._bg_refresh_min_interval
            ):
                return self._cached_models
            if (
                not force_refresh
                and not self._is_fallback
                and self._cached_models
                and (now_locked - self._last_fetched_at < self._cache_ttl)
            ):
                return self._cached_models

            # 1. 按订阅等级分组拉取，每档内首个账号失效自动顺延尝试同档其他账号
            fetch_epoch = self._cache_epoch
            self._last_error = None
            self._last_status_code = None
            self._failed_tiers = []
            tier_groups: list[
                tuple[str, list[tuple[dict[str, str], str, str, str | None]]]
            ] = (
                [("free", [(cookies, auth_user or "0", "Free", None)])]
                if cookies
                else self._collect_discovery_credentials_by_tier(session)
            )

            if tier_groups:
                (
                    batches,
                    first_ok_cred,
                    failed_tiers,
                    tier_errors,
                    any_401,
                    failed_401_ids,
                ) = await self._run_tier_discovery(tier_groups)

                # 2. 遇到 401 SESSION_COOKIE_INVALID 且未传入显式测试 Cookie 时，
                # 复用统一的防风控 401 自动续票协调器（最多两轮：纯本地同步 -> 若仍 401 则解耦升级至静默刷新/新建 PG 标签页）
                if not cookies and any_401 and (not batches or failed_tiers):
                    for _recovery_round in range(2):
                        (
                            recovered,
                            needs_login,
                            stage,
                        ) = await self._try_recover_401_via_extension(failed_401_ids)
                        if not recovered:
                            break
                        reloaded_groups = self._collect_discovery_credentials_by_tier(
                            session
                        )
                        if not reloaded_groups:
                            break
                        (
                            batches,
                            first_ok_cred,
                            failed_tiers,
                            tier_errors,
                            any_401,
                            failed_401_ids,
                        ) = await self._run_tier_discovery(reloaded_groups)
                        if (
                            needs_login
                            or not any_401
                            or (batches and not failed_tiers)
                            or stage == "force_tab"
                        ):
                            break

                self._failed_tiers = failed_tiers
                if tier_errors:
                    self._last_error = "; ".join(tier_errors)
                elif batches:
                    self._last_error = None

                models = self._merge_discovered_models(batches) if batches else []
                if models:
                    # 若部分订阅档位（如 Pro/Ultra）本次拉取临时失败，保留上次真实缓存中缺失的模型，
                    # 防止专属模型瞬间消失并被悄悄回退替换成 flash。
                    if (
                        failed_tiers
                        and cookies is None
                        and self._cached_models
                        and not self._is_fallback
                    ):
                        seen_names = {
                            str(m.get("id") or m.get("name") or "")
                            .removeprefix("models/")
                            .strip()
                            .lower()
                            for m in models
                            if isinstance(m, dict) and (m.get("id") or m.get("name"))
                        }
                        preserved_count = 0
                        for prev in self._cached_models:
                            if not isinstance(prev, dict):
                                continue
                            pname = (
                                str(prev.get("id") or prev.get("name") or "")
                                .removeprefix("models/")
                                .strip()
                                .lower()
                            )
                            if pname and pname not in seen_names:
                                models.append(dict(prev))
                                seen_names.add(pname)
                                preserved_count += 1
                        if preserved_count:
                            logger.warning(
                                "部分订阅档位拉取失败(%s)，已从上次缓存保留 %d 个模型防止误回退",
                                failed_tiers,
                                preserved_count,
                            )
                    self._cached_models = models
                    now_done = time.time()
                    if self._cache_epoch != fetch_epoch:
                        # 拉取期间发生了并发 invalidate_cache（如导入了新 Pro 账号），
                        # 保留结果供本次返回，但清零时间戳确保下一次请求立即重新发现最新模型列表。
                        self._last_fetched_at = 0.0
                        if cookies is None:
                            self._last_bg_refresh_at = 0.0
                    else:
                        self._last_fetched_at = now_done
                        if cookies is None:
                            self._last_bg_refresh_at = now_done
                    self._is_fallback = False
                    logger.info(
                        "已更新上游模型列表: count=%d (sources=%d, failed_tiers=%s)",
                        len(models),
                        len(batches),
                        failed_tiers or "none",
                    )
                    if first_ok_cred is not None:
                        try:
                            await self._fetch_quota_models_via_http(
                                first_ok_cred[0],
                                first_ok_cred[1],
                                tier=first_ok_cred[2],
                            )
                        except Exception as qe:
                            logger.debug("拉取配额分组列表失败: %s", qe)
                    return models
            if cookies is None:
                self._last_bg_refresh_at = (
                    0.0 if self._cache_epoch != fetch_epoch else time.time()
                )
            if not self._cached_models or self._is_fallback:
                self._cached_models = [dict(m) for m in _FALLBACK_MODELS]
                self._last_fetched_at = (
                    0.0 if self._cache_epoch != fetch_epoch else time.time()
                )
                self._is_fallback = True

            return self._cached_models

    async def resolve_available_model(
        self, model_id: str, session: GatewaySession | None = None
    ) -> tuple[str, str | None]:
        """把客户端请求的模型名解析为上游真实可用的模型 ID。

        返回 ``(有效模型 ID, 替换说明)``；说明为 None 表示请求名本身可用。

        解析顺序：上游列表命中（含 aliases）→ 配置别名表 model_aliases.mapping
        → 配置兜底 model_aliases.fallback → 任意 flash 文本模型。
        这样客户端写旧文档里的 ``gemini-3.7-flash`` 或 ``gpt-4o`` 也不会 404。
        """
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_model_aliases,
        )

        clean = (model_id or "").removeprefix("models/").strip()
        if not clean:
            return clean, None

        discovered: list[dict[str, object]] = []
        try:
            discovered = await self.get_models(session=session)
        except Exception as e:
            logger.debug("解析模型名时获取模型列表失败: %s", e)

        known: dict[str, str] = {}
        for info in discovered:
            raw_id = str(info.get("id") or info.get("name") or "")
            clean_id = raw_id.removeprefix("models/")
            if not clean_id:
                continue
            known[clean_id.lower()] = clean_id
            raw_aliases = info.get("aliases")
            if isinstance(raw_aliases, list):
                for alias in raw_aliases:
                    key = str(alias).removeprefix("models/").lower()
                    if key and key not in known:
                        known[key] = clean_id

        lowered = clean.lower()
        if lowered in known:
            return known[lowered], None

        cfg = get_configured_model_aliases()
        if isinstance(cfg, dict) and cfg.get("enabled", True):
            raw_mapping = cfg.get("mapping")
            mapping = raw_mapping if isinstance(raw_mapping, dict) else {}
            target = ""
            for key, value in mapping.items():
                if str(key).removeprefix("models/").lower() == lowered:
                    target = str(value)
                    break
            if target:
                target_clean = target.removeprefix("models/").strip()
                if target_clean.lower() in known:
                    resolved = known[target_clean.lower()]
                    logger.warning(
                        "模型名兼容替换: %s -> %s (model_aliases.mapping)",
                        clean,
                        resolved,
                    )
                    return resolved, f"alias:{clean}->{resolved}"

            fallback = str(cfg.get("fallback") or "").strip()
            if fallback and fallback.removeprefix("models/").lower() in known:
                resolved = known[fallback.removeprefix("models/").lower()]
                logger.warning(
                    "模型名不在上游列表，回退到兜底模型: %s -> %s", clean, resolved
                )
                return resolved, f"fallback:{clean}->{resolved}"

        for candidate in known.values():
            low = candidate.lower()
            if "flash" in low and not any(
                marker in low for marker in ("image", "tts", "transcribe", "lite")
            ):
                logger.warning(
                    "模型名不在上游列表，自动选用: %s -> %s", clean, candidate
                )
                return candidate, f"auto:{clean}->{candidate}"
        return clean, None

    async def get_model_by_id(
        self, model_id: str, session: GatewaySession | None = None
    ) -> Mapping[str, object] | None:
        """根据 model_id 或模型别名获取单个模型元数据（含保底匹配与变体后缀兼容）。"""
        from aistudio_api.application.enhancements import split_model_flags

        discovered = await self.get_models(session=session)
        clean_target = model_id.removeprefix("models/")
        base_target, _, _ = split_model_flags(clean_target)
        candidates = (
            [clean_target, base_target]
            if base_target and base_target != clean_target
            else [clean_target]
        )
        for target in candidates:
            for model_info in discovered:
                model_raw_id = str(model_info.get("id") or model_info.get("name") or "")
                model_clean_id = model_raw_id.removeprefix("models/")
                if model_clean_id == target:
                    return model_info
                raw_aliases = model_info.get("aliases")
                if isinstance(raw_aliases, list) and target in raw_aliases:
                    return model_info
            for model_info in _FALLBACK_MODELS:
                model_raw_id = str(model_info.get("id") or model_info.get("name") or "")
                model_clean_id = model_raw_id.removeprefix("models/")
                if model_clean_id == target:
                    return model_info
        return None

    def get_cached_model_info(self, model_id: str) -> Mapping[str, object] | None:
        """同步查询已缓存的模型元数据（不触发网络请求）。"""
        clean_target = model_id.removeprefix("models/").lower()
        for model_info in self._cached_models:
            model_raw_id = str(model_info.get("id") or model_info.get("name") or "")
            if model_raw_id.removeprefix("models/").lower() == clean_target:
                return model_info
            raw_aliases = model_info.get("aliases")
            if isinstance(raw_aliases, list) and any(
                str(a).lower() == clean_target for a in raw_aliases
            ):
                return model_info
        return None

    def record_unsupported_thinking_level(self, model_id: str, level: str) -> None:
        """被动记录上游 400 明确拒绝的 (模型, 思考档位)，全程零额外请求、零探测。"""
        clean = (model_id or "").strip().removeprefix("models/").lower()
        norm_lvl = decode_list_models_thinking_level(level)
        if not clean or not norm_lvl:
            return
        bucket = self._rejected_thinking_levels.setdefault(clean, {})
        bucket[norm_lvl] = time.time()

    def get_rejected_thinking_levels(self, model_id: str) -> set[str]:
        """返回当前仍在有效冷却期内的上游已拒绝思考档位集合。"""
        clean = (model_id or "").strip().removeprefix("models/").lower()
        if not clean:
            return set()
        bucket = self._rejected_thinking_levels.get(clean)
        if not bucket:
            return set()
        now = time.time()
        expired = [
            k for k, ts in bucket.items() if (now - ts) > self._rejected_thinking_ttl
        ]
        for k in expired:
            bucket.pop(k, None)
        if not bucket:
            self._rejected_thinking_levels.pop(clean, None)
            return set()
        return set(bucket.keys())

    def clear_rejected_thinking_levels(self, model_id: str | None = None) -> None:
        """清除被动记录的不支持思考档位缓存（用于测试隔离或手动重置）。"""
        if model_id is None:
            self._rejected_thinking_levels.clear()
            return
        clean = (model_id or "").strip().removeprefix("models/").lower()
        if clean:
            self._rejected_thinking_levels.pop(clean, None)

    def get_supported_thinking_levels(
        self,
        model_id: str,
        model_info: Mapping[str, object] | None = None,
    ) -> tuple[list[str], str | None, str]:
        """解析模型真实支持的思考档位列表（纯内存，零额外网络请求）。

        返回 ``(supported_levels, default_level, source)``：
        - 优先读取上游 ListModels ``item[71]`` 已拉回的 ``supportedThinkingLevels`` / ``thinkingLevels``；
        - 若模型元数据来自上游且明确无思考档位能力（``thinkingLevelMetadataKnown=True`` 且不含 capability 52），
          直接返回空列表，不展示虚假开关；
        - 若处于离线兜底或单测简写字典（缺少 ``item[71]`` 字段），按模型家族安全推断；
        - 最后剔除运行期被动观察到被上游 400 拒绝的思考档位。
        """
        clean = (model_id or "").strip().removeprefix("models/")
        info = (
            model_info
            if isinstance(model_info, Mapping)
            else self.get_cached_model_info(clean)
        )

        levels: list[str] = []
        default_lvl: str | None = None
        source = "inferred"

        if isinstance(info, Mapping):
            raw_supported = info.get("supportedThinkingLevels")
            raw_ints = info.get("thinkingLevels")
            raw_def_name = info.get("defaultThinkingLevelName")
            raw_def_int = info.get("defaultThinkingLevel")
            meta_known = bool(info.get("thinkingLevelMetadataKnown"))
            cap_codes = _extract_int_list(info.get("capabilityCodes"))

            if isinstance(raw_supported, (list, tuple)):
                levels = decode_list_models_thinking_levels(raw_supported)
                default_lvl = decode_list_models_thinking_level(
                    raw_def_name
                ) or decode_list_models_thinking_level(raw_def_int)
                source = "upstream" if meta_known else "fallback"
            elif isinstance(raw_ints, (list, tuple)) and raw_ints:
                levels = decode_list_models_thinking_levels(raw_ints)
                default_lvl = decode_list_models_thinking_level(
                    raw_def_name
                ) or decode_list_models_thinking_level(raw_def_int)
                source = "upstream" if meta_known else "fallback"
            elif meta_known:
                if 35 in cap_codes and 52 not in cap_codes:
                    # 旧版 thinking_budget 模型（如 Gemini 2.5）仍接受 low/medium/high
                    levels = ["low", "medium", "high"]
                else:
                    levels = []
                default_lvl = decode_list_models_thinking_level(
                    raw_def_name
                ) or decode_list_models_thinking_level(raw_def_int)
                source = "upstream"
            else:
                levels, default_lvl = infer_thinking_levels_for_model(clean)
                source = "inferred"
        else:
            levels, default_lvl = infer_thinking_levels_for_model(clean)
            source = "inferred"

        rejected = self.get_rejected_thinking_levels(clean)
        if rejected and levels:
            levels = [lvl for lvl in levels if lvl not in rejected]
        if default_lvl and default_lvl not in levels:
            default_lvl = levels[-1] if levels else None
        return levels, default_lvl, source

    def resolve_quota_family(self, model_id: str) -> str:
        """解析模型所属的上游共享配额桶标识；未知时返回规范化模型名。"""
        clean = model_id.strip().removeprefix("models/").lower()
        return self._quota_family_map.get(clean, clean)

    def get_quota_family_siblings(self, model_id: str) -> tuple[str, ...]:
        """返回与目标模型共享同一上游配额桶的模型列表（含自身）。"""
        clean = model_id.strip().removeprefix("models/").lower()
        if not clean:
            return ()
        family = self._quota_family_map.get(clean)
        if not family:
            return (clean,)
        members = self._quota_family_members.get(family)
        if not members:
            return (clean,)
        return tuple(members)

    def is_model_allowed_for_tier(self, model_id: str, tier: str | None) -> bool:
        """根据 config.yaml 付费规则以及缓存的 ListModels accessModes 判断指定订阅等级是否可访问该模型。"""
        from aistudio_api.infrastructure.account.cookie_parser import (
            normalize_benefit_tier,
        )

        req_tiers = self.get_required_tiers(model_id)
        if req_tiers:
            norm_tier = normalize_benefit_tier(tier).lower()
            allowed = {normalize_benefit_tier(t).lower() for t in req_tiers}
            return norm_tier in allowed
        info = self.get_cached_model_info(model_id)
        if not info:
            return True
        raw_modes = info.get("accessModes")
        if not isinstance(raw_modes, list) or not raw_modes:
            return True
        norm_tier = (tier or "Free").strip().lower()
        is_high_tier = (
            norm_tier in ("plus", "pro", "ultra")
            or "ultra" in norm_tier
            or "pro" in norm_tier
        )
        is_ultra_tier = "ultra" in norm_tier
        for mode in raw_modes:
            if mode == 3 and is_high_tier:
                return True
            if mode == 4 and is_ultra_tier:
                return True
        # 如果 accessModes 只包含 1 (Paid API key) 且不含 3/4，对所有网页端等级放行尝试
        return all(m not in (3, 4) for m in raw_modes)

    def is_paid_model(self, model_id: str) -> bool:
        """判定目标模型是否为付费模型（由 config.yaml 的 paid_model_rules 严格驱动，结合 upstream accessModes）。"""
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_paid_model_rules,
        )

        clean_m = model_id.removeprefix("models/").lower()
        rules = get_configured_paid_model_rules()
        for rule_cfg in rules.values():
            if not isinstance(rule_cfg, dict):
                continue
            contains = [
                str(c).lower()
                for c in (rule_cfg.get("contains") or [])
                if isinstance(c, str)
            ]
            prefixes = [
                str(p).lower()
                for p in (rule_cfg.get("prefixes") or [])
                if isinstance(p, str)
            ]
            exact = [
                str(e).removeprefix("models/").lower()
                for e in (rule_cfg.get("exact") or [])
                if isinstance(e, str)
            ]
            if (
                (exact and clean_m in exact)
                or any(clean_m.startswith(p) for p in prefixes)
                or any(c in clean_m for c in contains)
            ):
                return True

        info = self.get_cached_model_info(clean_m)
        if info:
            if info.get("paid") is True:
                return True
            modes = info.get("accessModes")
            if isinstance(modes, list) and any(m in (3, 4) for m in modes):
                return True
            codes = info.get("capabilityCodes")
            if isinstance(codes, list) and 20 in codes:
                return True
        return False

    def get_required_tier(self, model_id: str) -> str:
        """获取目标模型所需的最低账号层级（兼容现有单层级调用）。"""
        tiers = self.get_required_tiers(model_id)
        if not tiers:
            return "Free"
        return tiers[0]

    def get_required_tiers(self, model_id: str) -> list[str]:
        """获取目标模型所允许调用的账号层级列表（由 upstream accessModes 与 config.yaml 共同驱动）。"""
        clean_m = model_id.removeprefix("models/").lower()
        info = self.get_cached_model_info(clean_m)
        if info:
            modes = info.get("accessModes")
            if isinstance(modes, list) and 4 in modes and 3 not in modes:
                return ["Ultra", "Ultra_20X"]

        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_paid_model_rules,
        )

        rules = get_configured_paid_model_rules()
        for rule_cfg in rules.values():
            if not isinstance(rule_cfg, dict):
                continue
            contains = [
                str(c).lower()
                for c in (rule_cfg.get("contains") or [])
                if isinstance(c, str)
            ]
            prefixes = [
                str(p).lower()
                for p in (rule_cfg.get("prefixes") or [])
                if isinstance(p, str)
            ]
            exact = [
                str(e).removeprefix("models/").lower()
                for e in (rule_cfg.get("exact") or [])
                if isinstance(e, str)
            ]
            if (
                (exact and clean_m in exact)
                or any(clean_m.startswith(p) for p in prefixes)
                or any(c in clean_m for c in contains)
            ):
                req = rule_cfg.get("required_tiers")
                if isinstance(req, list) and req:
                    return [str(t) for t in req]

        if info:
            modes = info.get("accessModes")
            if isinstance(modes, list) and 3 in modes:
                return ["Pro", "Ultra", "Ultra_20X"]
        return []

    async def _fetch_via_http(
        self,
        cookies: dict[str, str],
        auth_user: str,
        *,
        tier: str = "Free",
    ) -> list[dict[str, object]]:
        """通过 HTTP 客户端携带 SAPISIDHASH 拉取（自动翻页）。"""
        import json

        import httpx

        headers = build_makersuite_headers(
            cookies,
            auth_user=auth_user or "0",
            tier=tier,
            include_visit_id=True,
        )
        from aistudio_api.config import refresh_proxy_on_network_error, settings

        url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/ListModels"

        from aistudio_api.infrastructure.gateway.ssl_context import (
            get_shared_ssl_context,
        )

        async def _run_with_proxy(proxy_url: str | None) -> list[dict[str, object]]:
            pages: list[list[dict[str, object]]] = []
            seen_tokens: set[str] = set()
            page_token: str | None = None
            async with httpx.AsyncClient(
                timeout=10.0,
                proxy=proxy_url,
                verify=get_shared_ssl_context(http2=False),
            ) as client:
                for _ in range(10):
                    body = (
                        "[]"
                        if not page_token
                        else json.dumps([None, page_token], separators=(",", ":"))
                    )
                    resp = await client.post(url, headers=headers, content=body)
                    if resp.status_code != 200:
                        self._last_status_code = resp.status_code
                        reason = (
                            "登录态已失效(401)"
                            if resp.status_code == 401
                            else f"HTTP {resp.status_code}"
                        )
                        self._last_error = reason
                        logger.warning(
                            "ListModels 拉取失败(tier=%s, auth_user=%s, status=%d)",
                            tier,
                            auth_user,
                            resp.status_code,
                        )
                        break
                    raw_json = resp.json()
                    parsed = self._parse_raw_models(raw_json)
                    if parsed:
                        pages.append(parsed)
                    next_token = (
                        raw_json[1].strip()
                        if isinstance(raw_json, list)
                        and len(raw_json) > 1
                        and isinstance(raw_json[1], str)
                        and raw_json[1].strip()
                        else ""
                    )
                    if not next_token or next_token in seen_tokens:
                        break
                    seen_tokens.add(next_token)
                    page_token = next_token
            return self._merge_discovered_models(pages) if pages else []

        current_proxy = settings.proxy_url
        try:
            return await _run_with_proxy(current_proxy)
        except httpx.TransportError as first_err:
            new_proxy, changed = refresh_proxy_on_network_error(
                failed_proxy=current_proxy
            )
            if changed:
                from aistudio_api.infrastructure.waa.daemon import (
                    redact_proxy_for_log,
                    sync_signer_proxy,
                )

                logger.info(
                    "ListModels 网络异常，检测到代理变更(%s)，自动重试一次",
                    redact_proxy_for_log(new_proxy),
                )
                with contextlib.suppress(Exception):
                    await sync_signer_proxy(new_proxy)
                return await _run_with_proxy(new_proxy)
            raise first_err

    async def _fetch_quota_models_via_http(
        self,
        cookies: dict[str, str],
        auth_user: str,
        *,
        tier: str = "Free",
    ) -> dict[str, str]:
        """通过 ListQuotaModels RPC 拉取上游共享配额桶映射。"""
        import httpx

        headers = build_makersuite_headers(
            cookies,
            auth_user=auth_user or "0",
            tier=tier,
            include_visit_id=True,
        )
        from aistudio_api.config import settings
        from aistudio_api.infrastructure.gateway.ssl_context import (
            get_shared_ssl_context,
        )

        url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/ListQuotaModels"
        async with httpx.AsyncClient(
            timeout=10.0,
            proxy=settings.proxy_url,
            verify=get_shared_ssl_context(http2=False),
        ) as client:
            resp = await client.post(url, headers=headers, content="[]")
            if resp.status_code == 200:
                return self._parse_quota_models(resp.json())
        return {}

    def _parse_quota_models(self, raw_data: object) -> dict[str, str]:
        """解析 ListQuotaModels 响应，建立 model_id <-> quota_family 映射。"""
        if (
            not isinstance(raw_data, list)
            or not raw_data
            or not isinstance(raw_data[0], list)
        ):
            return {}

        family_map: dict[str, str] = {}
        for entry in raw_data[0]:
            if (
                not isinstance(entry, list)
                or not entry
                or not isinstance(entry[0], str)
            ):
                continue
            family_id = entry[0].strip().lower()
            if not family_id:
                continue
            raw_instances = (
                entry[4] if len(entry) > 4 and isinstance(entry[4], list) else []
            )
            for inst in raw_instances:
                if (
                    not isinstance(inst, list)
                    or not inst
                    or not isinstance(inst[0], str)
                ):
                    continue
                clean_id = inst[0].strip().removeprefix("models/").lower()
                if clean_id:
                    family_map[clean_id] = family_id
        if family_map:
            # 由最终归属重建成员，合并重复家族并移除跨家族的过期关联。
            family_members: dict[str, list[str]] = {}
            for model_id, family_id in family_map.items():
                family_members.setdefault(family_id, []).append(model_id)
            self._quota_family_map = family_map
            self._quota_family_members = family_members
            logger.debug(
                "已同步上游配额分组: families=%d, models=%d",
                len(family_members),
                len(family_map),
            )
        return family_map

    def _parse_raw_models(self, raw_data: object) -> list[dict[str, object]]:
        """解析 Google ListModels 的原始 protobuf 数组结构。"""
        if (
            not isinstance(raw_data, list)
            or not raw_data
            or not isinstance(raw_data[0], list)
        ):
            return []

        models: list[dict[str, object]] = []
        for item in raw_data[0]:
            if not isinstance(item, list) or not item or not isinstance(item[0], str):
                continue
            raw_id = item[0]  # e.g. "models/gemini-3.7-flash"
            model_id = raw_id.replace("models/", "")
            version = (
                str(item[2]).strip()
                if len(item) > 2 and isinstance(item[2], str) and item[2].strip()
                else "001"
            )
            display_name = (
                item[3]
                if len(item) > 3 and isinstance(item[3], str) and item[3].strip()
                else model_id
            )
            description = item[4] if len(item) > 4 and isinstance(item[4], str) else ""
            input_token_limit = (
                item[5] if len(item) > 5 and isinstance(item[5], (int, float)) else 0
            )
            output_token_limit = (
                item[6] if len(item) > 6 and isinstance(item[6], (int, float)) else 0
            )
            methods = item[7] if len(item) > 7 and isinstance(item[7], list) else []
            supported_methods = [str(m) for m in methods if isinstance(m, str)]
            temperature = (
                float(item[8])
                if len(item) > 8
                and isinstance(item[8], (int, float))
                and not isinstance(item[8], bool)
                else 1.0
            )
            top_p = (
                float(item[9])
                if len(item) > 9
                and isinstance(item[9], (int, float))
                and not isinstance(item[9], bool)
                else 0.95
            )
            top_k = (
                int(item[10])
                if len(item) > 10
                and isinstance(item[10], (int, float))
                and not isinstance(item[10], bool)
                else 64
            )
            aliases = _extract_model_aliases(item[56]) if len(item) > 56 else []
            capability_codes = _extract_int_list(item[64]) if len(item) > 64 else []
            capabilities = [
                MODEL_CAPABILITY_NAMES[c]
                for c in capability_codes
                if c in MODEL_CAPABILITY_NAMES
            ]
            default_thinking_level: int | None = None
            thinking_levels: list[int] = []
            if len(item) > 71 and isinstance(item[71], list):
                t_cfg = item[71]
                if (
                    len(t_cfg) > 5
                    and isinstance(t_cfg[5], int)
                    and not isinstance(t_cfg[5], bool)
                ):
                    default_thinking_level = t_cfg[5]
                if len(t_cfg) > 6:
                    thinking_levels = _extract_int_list(t_cfg[6])
            supported_thinking_levels = decode_list_models_thinking_levels(
                thinking_levels
            )
            if (
                not supported_thinking_levels
                and 35 in capability_codes
                and 52 not in capability_codes
            ):
                supported_thinking_levels = ["low", "medium", "high"]
            default_thinking_level_name = decode_list_models_thinking_level(
                default_thinking_level
            )
            if (
                default_thinking_level_name
                and supported_thinking_levels
                and default_thinking_level_name not in supported_thinking_levels
            ):
                default_thinking_level_name = None
            paid = bool(len(item) > 77 and item[77] == 2)
            access_modes = _extract_int_list(item[82]) if len(item) > 82 else []

            # 保留支持内容生成、决策、生图/视频/音乐/研究/嵌入等可用模型
            allowed_methods = (
                "generateContent",
                "createDecision",
                "predict",
                "generateVideos",
                "createInteraction",
                "bidiGenerateContent",
                "embedContent",
                "batchEmbedContents",
            )
            allowed_tokens = (
                "gemini",
                "gemma",
                "image",
                "imagen",
                "veo",
                "lyria",
                "omni",
                "tts",
                "decision",
                "learnlm",
                "deep-research",
                "antigravity",
                "nano-banana",
                "embedding",
            )
            lowered_id = model_id.lower()
            if not any(
                any(allowed in str(m) for allowed in allowed_methods) for m in methods
            ) and not any(tok in lowered_id for tok in allowed_tokens):
                continue

            voices: list[str] = []
            if len(item) > 66 and isinstance(item[66], list):
                for v_row in item[66]:
                    if (
                        isinstance(v_row, list)
                        and v_row
                        and isinstance(v_row[0], str)
                        and v_row[0].strip()
                    ):
                        voices.append(v_row[0].strip())

            is_image = (
                21 in capability_codes or "image" in model_id or "imagen" in model_id
            )
            is_video = (
                20 in capability_codes
                or "veo" in model_id
                or "omni" in model_id
                or "video" in model_id
            )
            is_audio = (
                37 in capability_codes
                or 53 in capability_codes
                or "lyria" in model_id
                or "tts" in model_id
            )

            from aistudio_api.infrastructure.gateway.model_defaults import (
                resolve_model_token_limits,
            )

            default_in_limit, default_out_limit = resolve_model_token_limits(model_id)
            norm_in_limit = (
                int(input_token_limit)
                if int(input_token_limit) > 0
                else default_in_limit
            )
            if (
                is_image
                and "nano-banana-2.1" not in model_id.lower()
                and norm_in_limit > default_in_limit
            ):
                # MakerSuite 对生图模型强制限制输入上限（例如 65,536），同步对齐以避免客户端超限报 400
                norm_in_limit = default_in_limit
            norm_out_limit = (
                int(output_token_limit)
                if int(output_token_limit) > 0
                else default_out_limit
            )
            category = "flagship"
            if "createDecision" in supported_methods or "decision" in model_id:
                category = "decision"
            elif is_image:
                category = "image"
            elif is_video:
                category = "video"
            elif is_audio:
                category = "audio"
            elif "lite" in model_id or "8b" in model_id or "flash" in model_id:
                category = "flash"
            elif "gemma" in model_id:
                category = "gemma"

            models.append(
                {
                    "id": model_id,
                    "name": raw_id,
                    "version": version,
                    "displayName": display_name,
                    "description": description,
                    "category": category,
                    "inputTokenLimit": norm_in_limit,
                    "outputTokenLimit": norm_out_limit,
                    "supportedGenerationMethods": supported_methods
                    or [
                        "generateContent",
                        "countTokens",
                        "createCachedContent",
                    ],
                    "temperature": temperature,
                    "topP": top_p,
                    "topK": top_k,
                    "aliases": aliases,
                    "voices": voices,
                    "capabilities": capabilities,
                    "capabilityCodes": capability_codes,
                    "defaultThinkingLevel": default_thinking_level,
                    "defaultThinkingLevelName": default_thinking_level_name,
                    "thinkingLevels": thinking_levels,
                    "supportedThinkingLevels": supported_thinking_levels,
                    "thinkingLevelMetadataKnown": True,
                    "paid": paid,
                    "accessModes": access_modes,
                    "is_image_model": is_image,
                    "is_video_model": is_video,
                    "is_audio_model": is_audio,
                }
            )

        return models


# 单例实例
model_discovery = ModelDiscoveryService()
