"""单 API Key 精细化权限、模型白名单、次数限额与每分钟速率控制（RPM）。

核心原则：
1. 默认零限制：未配置任何规则的 API Key（包括旧版纯字符串配置）与此前行为完全一致。
2. 智能基础模型归一：客户端传入带后缀变体（如 ``-流式``、``-假流式``、``-抗截断``、``-high``、``-1:1-1k``）
   时，自动解析为基础模型本名再做白名单与限额匹配。
3. 精准计数与安全持久化：
   - RPM 采用内存 60 秒滑动窗口；
   - 每日次数跟随网关统一的 ``quota_date_key`` 自动跨日重置；
   - 累计总次数与当日次数以 Key SHA-256 哈希作为主键持久化到 ``data/api_key_usage.json``（不落盘明文密钥）。
"""

from __future__ import annotations

import atexit
import copy
import hashlib
import json
import math
import re
import secrets
import threading
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from fastapi import HTTPException, Request

from aistudio_api.config import resolve_data_dir
from aistudio_api.infrastructure.utils.activity_log import mask_api_key
from aistudio_api.infrastructure.utils.common import (
    atomic_write_json,
    atomic_write_text,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("api_key_policy")

_PURGE_LOCK = threading.Lock()
_VALID_EXPIRE_UNITS = frozenset({"none", "minutes", "hours", "days"})
# Windows MSVC CRT 的 datetime.fromtimestamp 最大仅安全支持到约 3001 年；统一限制为 3000-01-01 UTC（~100 年内绝对安全）
_MAX_SAFE_EPOCH_SECONDS = 32503680000.0
_MAX_EXPIRE_SECONDS = 36500 * 86400.0  # 最多 100 年


def validate_strict_non_negative_int(value: Any, field_name: str) -> int:
    """严格校验非负整数（禁止 bool、小数、负数或非法字符串静默退化为 0）。"""
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValueError(f"{field_name} 必须是非负整数，不能是布尔值")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(
                f"{field_name} 必须是非负整数，收到小数或非有限数: {value}"
            )
        parsed = int(value)
    elif isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        if not (text.isdigit() or (text.startswith("+") and text[1:].isdigit())):
            raise ValueError(f"{field_name} 必须是非负整数，收到非法写法: {value!r}")
        parsed = int(text)
    else:
        raise ValueError(
            f"{field_name} 必须是非负整数，收到非法类型: {type(value).__name__}"
        )
    if parsed < 0:
        raise ValueError(f"{field_name} 不能为负数: {parsed}")
    return parsed


def _non_negative_int(value: Any, *, field_name: str = "") -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        logger.warning(
            "API Key 限额字段%s 收到布尔值 %r，已按 0（不限制）处理",
            f" {field_name}" if field_name else "",
            value,
        )
        return 0
    if isinstance(value, float) and (
        not math.isfinite(value) or not value.is_integer()
    ):
        logger.warning(
            "API Key 限额字段%s 收到非法数值 %r，已按 0（不限制）处理",
            f" {field_name}" if field_name else "",
            value,
        )
        return 0
    try:
        parsed = (
            int(value) if isinstance(value, (int, float)) else int(str(value).strip())
        )
    except (TypeError, ValueError):
        if str(value).strip():
            logger.warning(
                "API Key 限额字段%s 写法非法 %r，已按 0（不限制）处理",
                f" {field_name}" if field_name else "",
                value,
            )
        return 0
    if parsed < 0:
        logger.warning(
            "API Key 限额字段%s 为负数 %d，已按 0（不限制）处理",
            f" {field_name}" if field_name else "",
            parsed,
        )
        return 0
    return parsed


def _normalize_numeric_epoch(num: float, *, strict: bool = False) -> float | None:
    """规范化数字时间戳：自动识别 13 位毫秒时间戳并防越界溢出。"""
    if not math.isfinite(num) or num <= 0:
        if strict:
            raise ValueError(f"过期时间戳无效: {num}")
        return None
    val = num
    # 1e11 (~5138 年的秒 / 1973 年的毫秒) ~ 3.25e13 (3000 年的毫秒)：按毫秒自动折算为秒
    if val >= 1e11 and val <= _MAX_SAFE_EPOCH_SECONDS * 1000.0:
        val = val / 1000.0
    if val > _MAX_SAFE_EPOCH_SECONDS:
        if strict:
            raise ValueError("过期时间超出安全上限（不能晚于 3000-01-01）")
        logger.warning("忽略超出安全范围的 API Key 过期时间戳: %r", num)
        return None
    return val


def parse_expires_at(value: Any, *, strict: bool = False) -> float | None:
    """将过期时间解析为 UTC Epoch 秒；非严格模式下空值/无效值返回 None，绝不抛 OverflowError/OSError。"""
    if value is None or isinstance(value, bool):
        if strict and isinstance(value, bool):
            raise ValueError("expires_at 不能是布尔值")
        return None
    if isinstance(value, (int, float)):
        return _normalize_numeric_epoch(float(value), strict=strict)
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        try:
            return _normalize_numeric_epoch(
                dt.astimezone(UTC).timestamp(), strict=strict
            )
        except (OverflowError, OSError, ValueError) as exc:
            if strict:
                raise ValueError(f"过期时间超出允许范围: {value}") from exc
            logger.warning("忽略越界 datetime 过期时间 %r: %s", value, exc)
            return None
    text = str(value).strip()
    if not text:
        return None
    # 纯数字 epoch 秒/毫秒
    try:
        num = float(text)
    except ValueError:
        num = None
    if num is not None:
        return _normalize_numeric_epoch(num, strict=strict)
    iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return _normalize_numeric_epoch(dt.astimezone(UTC).timestamp(), strict=strict)
    except (OverflowError, OSError, ValueError):
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=UTC)
            return _normalize_numeric_epoch(dt.timestamp(), strict=strict)
        except (OverflowError, OSError, ValueError):
            continue
    if strict:
        raise ValueError(f"无法解析过期时间: {value!r}")
    logger.warning("忽略无法解析的 API Key 过期时间: %r", value)
    return None


def normalize_expires_at(value: Any, *, strict: bool = False) -> str | None:
    """将任意合法过期时间规范化为标准 UTC ISO 8601 字符串（带 +00:00）。"""
    ts = parse_expires_at(value, strict=strict)
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError) as exc:
        if strict:
            raise ValueError(f"过期时间超出系统允许范围: {value!r}") from exc
        logger.warning("忽略越界 API Key 过期时间 %r: %s", value, exc)
        return None


def compute_expires_at(
    *,
    expires_at: Any = None,
    expires_in_minutes: int | float | None = None,
    expires_in_hours: int | float | None = None,
    expires_in_days: int | float | None = None,
    now_ts: float | None = None,
) -> str | None:
    """根据绝对时间或相对时长计算规范化的 UTC 过期时间字符串；超长或非法时抛 ValueError。"""
    if expires_at is not None and str(expires_at).strip():
        return normalize_expires_at(expires_at, strict=True)
    total_seconds = 0.0
    for val, unit_sec, label in (
        (expires_in_days, 86400.0, "expires_in_days"),
        (expires_in_hours, 3600.0, "expires_in_hours"),
        (expires_in_minutes, 60.0, "expires_in_minutes"),
    ):
        if val is None:
            continue
        if isinstance(val, bool):
            raise ValueError(f"{label} 不能为布尔值")
        try:
            fval = float(val)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{label} 必须是有效数字") from exc
        if not math.isfinite(fval):
            raise ValueError(f"{label} 必须是有限数字")
        if fval < 0:
            raise ValueError(f"{label} 不能为负数")
        part = fval * unit_sec
        if not math.isfinite(part) or part > _MAX_EXPIRE_SECONDS:
            raise ValueError("有效期过长，最多支持设置 100 年（36500 天）")
        total_seconds += part
    if total_seconds <= 0.0:
        return None
    if not math.isfinite(total_seconds) or total_seconds > _MAX_EXPIRE_SECONDS:
        raise ValueError("有效期过长，最多支持设置 100 年（36500 天）")
    base_ts = float(now_ts) if now_ts is not None else time.time()
    target_ts = base_ts + total_seconds
    if not math.isfinite(target_ts) or target_ts > _MAX_SAFE_EPOCH_SECONDS:
        raise ValueError("计算后的过期时间超出安全上限（3000-01-01），请缩短有效期")
    try:
        base_dt = datetime.fromtimestamp(base_ts, tz=UTC)
        return (base_dt + timedelta(seconds=total_seconds)).isoformat(
            timespec="seconds"
        )
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError("有效期过长导致时间溢出，请缩短有效期") from exc


def compute_expires_at_from_template(
    template: dict[str, Any], *, now_ts: float | None = None
) -> str | None:
    """根据配置模板的默认有效期（数值 + 单位）计算本次创建 Key 的过期时间。"""
    val = _non_negative_int(template.get("default_expire_value"))
    unit = str(template.get("default_expire_unit") or "none").strip().lower()
    if val <= 0 or unit == "none":
        return None
    if unit == "minutes":
        return compute_expires_at(expires_in_minutes=val, now_ts=now_ts)
    if unit == "hours":
        return compute_expires_at(expires_in_hours=val, now_ts=now_ts)
    if unit == "days":
        return compute_expires_at(expires_in_days=val, now_ts=now_ts)
    return None


def is_api_key_expired(record: dict[str, Any], *, now_ts: float | None = None) -> bool:
    """判断单条 API Key 是否已过期。"""
    exp_ts = parse_expires_at(record.get("expires_at"))
    if exp_ts is None:
        return False
    current = time.time() if now_ts is None else float(now_ts)
    return current >= exp_ts


def normalize_policy_model_id(model_id: str | None) -> str:
    """将客户端请求的模型名（可能带 models/ 前缀、增强/思考/图片后缀或 model_aliases 别名）归一化为真实基础模型本名。"""
    from aistudio_api.application.enhancements import split_model_flags
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_model_aliases,
        normalize_model_name,
    )

    raw = str(model_id or "").strip().removeprefix("models/")
    if not raw:
        return ""
    base, _, _ = split_model_flags(raw)
    cleaned = (base or raw).strip().removeprefix("models/")
    # 先按 model_aliases.mapping 解析用户自定义别名（如 gpt-5 -> gemini-4-argon），防止通过别名绕过单模型限额
    try:
        alias_cfg = get_configured_model_aliases()
        mapping = alias_cfg.get("mapping") if isinstance(alias_cfg, dict) else None
        if isinstance(mapping, dict):
            lowered = cleaned.lower()
            for alias_k, alias_v in mapping.items():
                if str(alias_k).strip().removeprefix("models/").lower() == lowered:
                    target = str(alias_v).strip().removeprefix("models/")
                    if target:
                        target_base, _, _ = split_model_flags(target)
                        cleaned = (
                            (target_base or target).strip().removeprefix("models/")
                        )
                    break
    except Exception:
        pass
    # 再按规范化模型名归一
    try:
        mapped = normalize_model_name(cleaned)
        if mapped:
            cleaned = str(mapped).strip().removeprefix("models/")
    except Exception:
        pass
    return cleaned


def _normalize_allowed_models(raw: Any) -> list[str]:
    """规范化模型白名单；手改配置写成一行文字（逗号分隔）时也要生效，不能悄悄变成不限制。"""
    if isinstance(raw, str):
        raw = re.split(r"[,，;\s]+", raw)
    if not isinstance(raw, (list, tuple, set)):
        return []
    allowed: list[str] = []
    for item in raw:
        norm = normalize_policy_model_id(str(item or ""))
        if norm and norm not in allowed:
            allowed.append(norm)
    return allowed


def normalize_api_key_record(raw: Any) -> dict[str, Any] | None:
    """将 config.yaml 中单条 api_keys 记录规范化为包含完整可选规则的字典。"""
    if isinstance(raw, str):
        key_val = raw.strip()
        if not key_val:
            return None
        return {
            "key": key_val,
            "name": "API Key",
            "created_at": "",
            "created_by_ip": "",
            "expires_at": None,
            "enabled": True,
            "expired": False,
            "allowed_models": [],
            "rpm_limit": 0,
            "daily_limit": 0,
            "total_limit": 0,
            "model_limits": {},
        }
    if not isinstance(raw, dict):
        return None
    key_val = str(raw.get("key") or "").strip()
    if not key_val:
        return None
    name_val = str(raw.get("name") or "API Key").strip() or "API Key"
    created_val = str(raw.get("created_at") or "").strip()
    created_by_ip_val = str(raw.get("created_by_ip") or "").strip()[:64]
    expires_val = normalize_expires_at(raw.get("expires_at"))
    currently_expired = is_api_key_expired({"expires_at": expires_val})
    # 以到期时间为准：若未到期（含已续期或已改为永不过期），强制忽略历史残留的 expired 标记
    expired_val = bool(raw.get("expired")) if currently_expired else False
    enabled_val = (
        False
        if (expired_val or currently_expired)
        else (True if raw.get("enabled") is None else bool(raw.get("enabled")))
    )

    allowed_models = _normalize_allowed_models(raw.get("allowed_models"))

    model_limits_raw = raw.get("model_limits")
    model_limits: dict[str, dict[str, int]] = {}
    if isinstance(model_limits_raw, dict):
        for m_key, m_cfg in model_limits_raw.items():
            norm_m = normalize_policy_model_id(str(m_key or ""))
            if not norm_m or not isinstance(m_cfg, dict):
                continue
            rpm = _non_negative_int(m_cfg.get("rpm_limit"))
            daily = _non_negative_int(m_cfg.get("daily_limit"))
            total = _non_negative_int(m_cfg.get("total_limit"))
            if rpm > 0 or daily > 0 or total > 0:
                model_limits[norm_m] = {
                    "rpm_limit": rpm,
                    "daily_limit": daily,
                    "total_limit": total,
                }

    return {
        "key": key_val,
        "name": name_val,
        "created_at": created_val,
        "created_by_ip": created_by_ip_val,
        "expires_at": expires_val,
        "enabled": enabled_val,
        "expired": expired_val,
        "allowed_models": allowed_models,
        "rpm_limit": _non_negative_int(raw.get("rpm_limit")),
        "daily_limit": _non_negative_int(raw.get("daily_limit")),
        "total_limit": _non_negative_int(raw.get("total_limit")),
        "model_limits": model_limits,
    }


def serialize_api_key_record_for_yaml(record: dict[str, Any]) -> dict[str, Any]:
    """将规范化记录精简序列化以便写入 config.yaml（默认不限制项保持简洁）。"""
    out: dict[str, Any] = {
        "name": str(record.get("name") or "API Key"),
        "key": str(record.get("key") or ""),
        "created_at": str(record.get("created_at") or ""),
    }
    created_by_ip_val = str(record.get("created_by_ip") or "").strip()
    if created_by_ip_val:
        out["created_by_ip"] = created_by_ip_val
    expires_val = normalize_expires_at(record.get("expires_at"))
    if expires_val:
        out["expires_at"] = expires_val
    if record.get("enabled") is False:
        out["enabled"] = False
    if record.get("expired") is True:
        out["expired"] = True
        out["enabled"] = False
    allowed = record.get("allowed_models")
    if isinstance(allowed, list) and allowed:
        out["allowed_models"] = list(allowed)
    for field_name in ("rpm_limit", "daily_limit", "total_limit"):
        val = _non_negative_int(record.get(field_name))
        if val > 0:
            out[field_name] = val
    model_limits = record.get("model_limits")
    if isinstance(model_limits, dict) and model_limits:
        cleaned_ml: dict[str, dict[str, int]] = {}
        for m_id, m_cfg in model_limits.items():
            if not isinstance(m_cfg, dict):
                continue
            entry: dict[str, int] = {}
            for k in ("rpm_limit", "daily_limit", "total_limit"):
                v = _non_negative_int(m_cfg.get(k))
                if v > 0:
                    entry[k] = v
            if entry:
                cleaned_ml[str(m_id)] = entry
        if cleaned_ml:
            out["model_limits"] = cleaned_ml
    return out


def normalize_api_key_template(raw: Any) -> dict[str, Any] | None:
    """将 config.yaml 中的单条 API Key 配置模板规范化为统一字典。"""
    if not isinstance(raw, dict):
        return None
    name_val = str(raw.get("name") or "").strip()
    if not name_val:
        return None
    tpl_id = str(raw.get("id") or "").strip() or f"tpl_{secrets.token_hex(6)}"
    desc_val = str(raw.get("description") or "").strip()
    prefix_val = str(raw.get("key_name_prefix") or "").strip() or name_val
    enabled_val = True if raw.get("enabled") is None else bool(raw.get("enabled"))

    allowed_models = _normalize_allowed_models(raw.get("allowed_models"))

    model_limits_raw = raw.get("model_limits")
    model_limits: dict[str, dict[str, int]] = {}
    if isinstance(model_limits_raw, dict):
        for m_key, m_cfg in model_limits_raw.items():
            norm_m = normalize_policy_model_id(str(m_key or ""))
            if not norm_m or not isinstance(m_cfg, dict):
                continue
            rpm = _non_negative_int(m_cfg.get("rpm_limit"))
            daily = _non_negative_int(m_cfg.get("daily_limit"))
            total = _non_negative_int(m_cfg.get("total_limit"))
            if rpm > 0 or daily > 0 or total > 0:
                model_limits[norm_m] = {
                    "rpm_limit": rpm,
                    "daily_limit": daily,
                    "total_limit": total,
                }

    expire_unit = str(raw.get("default_expire_unit") or "none").strip().lower()
    if expire_unit not in _VALID_EXPIRE_UNITS:
        expire_unit = "none"
    expire_val = _non_negative_int(raw.get("default_expire_value"))
    if expire_val <= 0 or expire_unit == "none":
        expire_val = 0
        expire_unit = "none"

    return {
        "id": tpl_id,
        "name": name_val,
        "description": desc_val,
        "key_name_prefix": prefix_val,
        "enabled": enabled_val,
        "allowed_models": allowed_models,
        "rpm_limit": _non_negative_int(raw.get("rpm_limit")),
        "daily_limit": _non_negative_int(raw.get("daily_limit")),
        "total_limit": _non_negative_int(raw.get("total_limit")),
        "model_limits": model_limits,
        "default_expire_value": expire_val,
        "default_expire_unit": expire_unit,
        "created_at": str(raw.get("created_at") or "").strip(),
        "updated_at": str(raw.get("updated_at") or "").strip(),
    }


def serialize_api_key_template_for_yaml(template: dict[str, Any]) -> dict[str, Any]:
    """精简序列化配置模板以便写入 config.yaml。"""
    out: dict[str, Any] = {
        "id": str(template.get("id") or f"tpl_{secrets.token_hex(6)}"),
        "name": str(template.get("name") or "未命名模板"),
        "key_name_prefix": str(
            template.get("key_name_prefix") or template.get("name") or "API Key"
        ),
    }
    desc = str(template.get("description") or "").strip()
    if desc:
        out["description"] = desc
    if template.get("enabled") is False:
        out["enabled"] = False
    allowed = template.get("allowed_models")
    if isinstance(allowed, list) and allowed:
        out["allowed_models"] = list(allowed)
    for field_name in ("rpm_limit", "daily_limit", "total_limit"):
        val = _non_negative_int(template.get(field_name))
        if val > 0:
            out[field_name] = val
    model_limits = template.get("model_limits")
    if isinstance(model_limits, dict) and model_limits:
        cleaned_ml: dict[str, dict[str, int]] = {}
        for m_id, m_cfg in model_limits.items():
            if not isinstance(m_cfg, dict):
                continue
            entry: dict[str, int] = {}
            for k in ("rpm_limit", "daily_limit", "total_limit"):
                v = _non_negative_int(m_cfg.get(k))
                if v > 0:
                    entry[k] = v
            if entry:
                cleaned_ml[str(m_id)] = entry
        if cleaned_ml:
            out["model_limits"] = cleaned_ml
    expire_val = _non_negative_int(template.get("default_expire_value"))
    expire_unit = str(template.get("default_expire_unit") or "none").strip().lower()
    if expire_val > 0 and expire_unit in _VALID_EXPIRE_UNITS and expire_unit != "none":
        out["default_expire_value"] = expire_val
        out["default_expire_unit"] = expire_unit
    if template.get("created_at"):
        out["created_at"] = str(template["created_at"])
    if template.get("updated_at"):
        out["updated_at"] = str(template["updated_at"])
    return out


def _key_hash(key_value: str) -> str:
    return hashlib.sha256(key_value.encode("utf-8")).hexdigest()[:24]


def _current_quota_date_key() -> str:
    try:
        from aistudio_api.application.account_rotator import get_quota_reset_info

        info = get_quota_reset_info()
        key = str(info.get("quota_date_key") or "").strip()
        if key:
            return key
    except Exception:
        pass
    return time.strftime("%Y-%m-%d")


class ApiKeyUsageStore:
    """管理每个 API Key 的滑动 60 秒窗口（RPM）与内存记账 + 定时去抖原子刷盘的每日/累计调用计数。"""

    def __init__(self, *, flush_interval: float = 1.5) -> None:
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._loaded_path: str | None = None
        # usage[key_hash] = {
        #   "date_key": "YYYY-MM-DD",
        #   "total_requests": int,
        #   "today_requests": int,
        #   "models": { base_model: {"total": int, "today": int} }
        # }
        self._usage: dict[str, dict[str, Any]] = {}
        # 滑动 60 秒窗口时间戳：global -> deque[float], per_model[(kh, model)] -> deque[float]
        self._global_windows: dict[str, deque[float]] = {}
        self._model_windows: dict[tuple[str, str], deque[float]] = {}
        self._flush_interval = max(0.1, float(flush_interval))
        self._dirty = False
        self._dirty_path: Path | None = None
        self._flush_timer: threading.Timer | None = None
        self._flush_failures = 0

    def _usage_file(self) -> Path:
        return resolve_data_dir() / "api_key_usage.json"

    def _cancel_timer_locked(self) -> None:
        if self._flush_timer is not None:
            self._flush_timer.cancel()
            self._flush_timer = None

    def _schedule_flush_locked(
        self, target_path: Path, *, delay: float | None = None
    ) -> None:
        self._dirty = True
        self._dirty_path = target_path
        if self._flush_timer is not None and self._flush_timer.is_alive():
            return
        wait_s = self._flush_interval if delay is None else max(0.1, float(delay))
        timer = threading.Timer(wait_s, self.flush)
        timer.daemon = True
        timer.name = "api-key-usage-flush"
        self._flush_timer = timer
        timer.start()

    def flush(self) -> None:
        """将内存中的脏用量快照同步原子刷盘（在写盘锁内取快照防并发乱序，失败自动恢复脏标记并退避重试）。"""
        with self._io_lock:
            with self._lock:
                self._cancel_timer_locked()
                if not self._dirty:
                    return
                snapshot = copy.deepcopy(self._usage)
                target_path = self._dirty_path or self._usage_file()
                self._dirty = False
                self._dirty_path = None

            try:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_json(target_path, snapshot, mode=0o600)
                with self._lock:
                    self._flush_failures = 0
            except Exception as exc:
                with self._lock:
                    self._flush_failures += 1
                    retry_delay = min(
                        60.0, max(self._flush_interval, 2.0 * (2 ** min(self._flush_failures - 1, 5)))
                    )
                    # 仅在当前仍指向同一份数据文件时恢复脏标记并调度重试
                    current_path_key = str(self._usage_file().resolve())
                    if self._loaded_path in (None, current_path_key):
                        self._schedule_flush_locked(target_path, delay=retry_delay)
                logger.warning(
                    "保存 api_key_usage.json 失败（第 %d 次），已保留待写入标记并将在 %.1fs 后自动重试: %s",
                    self._flush_failures,
                    retry_delay,
                    exc,
                )

    def _ensure_loaded_locked(self) -> None:
        path = self._usage_file()
        path_key = str(path.resolve())
        if self._loaded_path == path_key:
            return
        self._cancel_timer_locked()
        self._dirty = False
        self._dirty_path = None
        self._loaded_path = path_key
        self._usage = {}
        if path.is_file():
            try:
                parsed = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    for kh, rec in parsed.items():
                        if isinstance(rec, dict):
                            self._usage[str(kh)] = rec
            except Exception as exc:
                logger.warning("读取 api_key_usage.json 失败，已重置内存用量: %s", exc)

    def _ensure_entry_for_date_locked(self, kh: str, date_key: str) -> dict[str, Any]:
        entry = self._usage.get(kh)
        if not isinstance(entry, dict):
            entry = {
                "date_key": date_key,
                "total_requests": 0,
                "today_requests": 0,
                "models": {},
            }
            self._usage[kh] = entry
        models = entry.get("models")
        if not isinstance(models, dict):
            models = {}
            entry["models"] = models
        if entry.get("date_key") != date_key:
            entry["date_key"] = date_key
            entry["today_requests"] = 0
            for m_rec in models.values():
                if isinstance(m_rec, dict):
                    m_rec["today"] = 0
        return entry

    @staticmethod
    def _prune_window(dq: deque[float], now: float) -> None:
        cutoff = now - 60.0
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def check_and_consume(
        self,
        *,
        policy: dict[str, Any],
        model_id: str,
        now: float | None = None,
        consume: bool = True,
        record_rpm: bool = True,
        check_limits: bool = True,
    ) -> None:
        """校验单 Key 规则与配额/RPM。

        - ``check_limits=False`` 时仅校验过期、禁用与模型白名单（用于 Cache Replay 命中前预检，
          让用完最后 1 次额度但断线的客户端仍能取回已扣过次数的缓存回复；未命中时 on_miss 会以
          ``check_limits=True, consume=True`` 严格拦截）。
        - ``consume=False`` 且 ``check_limits=True`` 时校验已超额与 RPM，但不扣减次数。
        """
        if is_api_key_expired(policy):
            purge_expired_api_keys()
            raise HTTPException(
                status_code=401,
                detail={
                    "message": f"API Key ({policy.get('name') or 'API Key'}) 已过期并已自动失效",
                    "type": "authentication_error",
                    "code": "api_key_expired",
                },
                headers={"WWW-Authenticate": "Bearer"},
            )
        if not policy.get("enabled", True):
            raise HTTPException(
                status_code=403,
                detail={
                    "message": f"API Key ({policy.get('name') or 'API Key'}) 已被管理员禁用",
                    "type": "permission_error",
                },
            )

        base_model = normalize_policy_model_id(model_id)
        allowed_models: list[str] = list(policy.get("allowed_models") or [])
        if allowed_models and base_model not in allowed_models:
            raise HTTPException(
                status_code=403,
                detail={
                    "message": f"当前 API Key 无权调用模型 '{base_model}'（仅允许: {', '.join(allowed_models[:8])}{'...' if len(allowed_models) > 8 else ''}）",
                    "type": "permission_error",
                },
            )
        if not check_limits and not consume:
            return

        key_val = str(policy.get("key") or "")
        kh = _key_hash(key_val)
        now_ts = time.monotonic() if now is None else now
        date_key = _current_quota_date_key()

        global_rpm = _non_negative_int(policy.get("rpm_limit"))
        global_daily = _non_negative_int(policy.get("daily_limit"))
        global_total = _non_negative_int(policy.get("total_limit"))

        model_limits = policy.get("model_limits")
        m_cfg = (
            model_limits.get(base_model)
            if isinstance(model_limits, dict) and base_model
            else None
        )
        model_rpm = (
            _non_negative_int(m_cfg.get("rpm_limit")) if isinstance(m_cfg, dict) else 0
        )
        model_daily = (
            _non_negative_int(m_cfg.get("daily_limit"))
            if isinstance(m_cfg, dict)
            else 0
        )
        model_total = (
            _non_negative_int(m_cfg.get("total_limit"))
            if isinstance(m_cfg, dict)
            else 0
        )

        with self._lock:
            self._ensure_loaded_locked()
            entry = self._ensure_entry_for_date_locked(kh, date_key)
            models_usage: dict[str, dict[str, int]] = entry["models"]
            m_usage = models_usage.get(base_model)
            if not isinstance(m_usage, dict):
                m_usage = {"total": 0, "today": 0}

            g_win = self._global_windows.setdefault(kh, deque())
            self._prune_window(g_win, now_ts)
            m_win_key = (kh, base_model)
            m_win = self._model_windows.setdefault(m_win_key, deque())
            self._prune_window(m_win, now_ts)

            # 1. 全局 RPM 校验
            if global_rpm > 0 and len(g_win) >= global_rpm:
                retry_after = max(1, math.ceil(60.0 - (now_ts - g_win[0])))
                raise HTTPException(
                    status_code=429,
                    detail={
                        "message": f"当前 API Key 请求频率超限（每分钟最多 {global_rpm} 条），请 {retry_after} 秒后重试",
                        "type": "api_key_rate_limit",
                        "code": "api_key_rpm_exceeded",
                    },
                    headers={
                        "Retry-After": str(retry_after),
                        "X-RateLimit-Scope": "api_key",
                    },
                )

            # 2. 单模型 RPM 校验
            if model_rpm > 0 and len(m_win) >= model_rpm:
                retry_after = max(1, math.ceil(60.0 - (now_ts - m_win[0])))
                raise HTTPException(
                    status_code=429,
                    detail={
                        "message": f"当前 API Key 调用模型 '{base_model}' 频率超限（每分钟最多 {model_rpm} 条），请 {retry_after} 秒后重试",
                        "type": "api_key_rate_limit",
                        "code": "api_key_model_rpm_exceeded",
                    },
                    headers={
                        "Retry-After": str(retry_after),
                        "X-RateLimit-Scope": "api_key",
                    },
                )

            # 3. 全局每日次数校验
            if global_daily > 0 and int(entry.get("today_requests", 0)) >= global_daily:
                raise HTTPException(
                    status_code=429,
                    detail={
                        "message": f"当前 API Key 今日可用次数已耗尽（{entry['today_requests']}/{global_daily} 次），等待每日刷新后再试",
                        "type": "api_key_quota_exceeded",
                        "code": "api_key_daily_limit_exceeded",
                    },
                    headers={"X-RateLimit-Scope": "api_key"},
                )

            # 4. 全局总次数校验
            if global_total > 0 and int(entry.get("total_requests", 0)) >= global_total:
                raise HTTPException(
                    status_code=429,
                    detail={
                        "message": f"当前 API Key 累计可用总次数已耗尽（{entry['total_requests']}/{global_total} 次）",
                        "type": "api_key_quota_exceeded",
                        "code": "api_key_total_limit_exceeded",
                    },
                    headers={"X-RateLimit-Scope": "api_key"},
                )

            # 5. 单模型每日次数校验
            if model_daily > 0 and int(m_usage.get("today", 0)) >= model_daily:
                raise HTTPException(
                    status_code=429,
                    detail={
                        "message": f"当前 API Key 今日调用模型 '{base_model}' 次数已达上限（{m_usage['today']}/{model_daily} 次）",
                        "type": "api_key_quota_exceeded",
                        "code": "api_key_model_daily_limit_exceeded",
                    },
                    headers={"X-RateLimit-Scope": "api_key"},
                )

            # 6. 单模型总次数校验
            if model_total > 0 and int(m_usage.get("total", 0)) >= model_total:
                raise HTTPException(
                    status_code=429,
                    detail={
                        "message": f"当前 API Key 调用模型 '{base_model}' 累计总次数已达上限（{m_usage['total']}/{model_total} 次）",
                        "type": "api_key_quota_exceeded",
                        "code": "api_key_model_total_limit_exceeded",
                    },
                    headers={"X-RateLimit-Scope": "api_key"},
                )

            # 全部校验通过 -> 按需登记滑窗与生成计数
            if consume or record_rpm:
                g_win.append(now_ts)
                if base_model:
                    m_win.append(now_ts)
            if consume:
                if base_model:
                    m_usage["total"] = int(m_usage.get("total", 0)) + 1
                    m_usage["today"] = int(m_usage.get("today", 0)) + 1
                    models_usage[base_model] = m_usage
                entry["total_requests"] = int(entry.get("total_requests", 0)) + 1
                entry["today_requests"] = int(entry.get("today_requests", 0)) + 1
                self._schedule_flush_locked(self._usage_file())

    def get_usage_snapshot(self, key_value: str) -> dict[str, Any]:
        kh = _key_hash(key_value)
        now_ts = time.monotonic()
        date_key = _current_quota_date_key()
        with self._lock:
            self._ensure_loaded_locked()
            entry = self._ensure_entry_for_date_locked(kh, date_key)
            g_win = self._global_windows.get(kh)
            if g_win is not None:
                self._prune_window(g_win, now_ts)
            rpm_current = len(g_win) if g_win is not None else 0

            models_out: dict[str, dict[str, int]] = {}
            raw_models = entry.get("models")
            if isinstance(raw_models, dict):
                for m_id, m_rec in raw_models.items():
                    if not isinstance(m_rec, dict):
                        continue
                    m_win = self._model_windows.get((kh, str(m_id)))
                    if m_win is not None:
                        self._prune_window(m_win, now_ts)
                    models_out[str(m_id)] = {
                        "total": int(m_rec.get("total", 0)),
                        "today": int(m_rec.get("today", 0)),
                        "rpm_current": len(m_win) if m_win is not None else 0,
                    }

            return {
                "date_key": date_key,
                "total_requests": int(entry.get("total_requests", 0)),
                "today_requests": int(entry.get("today_requests", 0)),
                "rpm_current": rpm_current,
                "models": models_out,
            }

    def reset_usage(
        self, key_value: str, *, model_id: str | None = None
    ) -> dict[str, Any]:
        kh = _key_hash(key_value)
        date_key = _current_quota_date_key()
        norm_model = normalize_policy_model_id(model_id) if model_id else None
        with self._lock:
            self._ensure_loaded_locked()
            if norm_model:
                entry = self._ensure_entry_for_date_locked(kh, date_key)
                raw_models = entry.get("models")
                if isinstance(raw_models, dict):
                    raw_models.pop(norm_model, None)
                self._model_windows.pop((kh, norm_model), None)
            else:
                self._usage.pop(kh, None)
                self._global_windows.pop(kh, None)
                for mk in [k for k in self._model_windows if k[0] == kh]:
                    self._model_windows.pop(mk, None)
            self._dirty = True
            self._dirty_path = self._usage_file()
        self.flush()
        return self.get_usage_snapshot(key_value)

    def clear_memory(self) -> None:
        """用于单元测试隔离。"""
        with self._lock:
            self._cancel_timer_locked()
            self._dirty = False
            self._dirty_path = None
            self._loaded_path = None
            self._usage.clear()
            self._global_windows.clear()
            self._model_windows.clear()


api_key_usage_store = ApiKeyUsageStore()
atexit.register(api_key_usage_store.flush)


def purge_expired_api_keys(
    *,
    config_path: str | Path | None = None,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """扫描 config.yaml 并自动停用所有已过期的 API Key（保留记录以防回退免密，同时清理对应持久化用量与缓存）。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        CONFIG_FILE_LOCK,
        _resolve_config_path,
        invalidate_config_cache,
    )

    resolved = _resolve_config_path(config_path)
    if not resolved.is_file():
        return []

    with CONFIG_FILE_LOCK, _PURGE_LOCK:
        try:
            content = resolved.read_text(encoding="utf-8")
            parsed = yaml.safe_load(content) or {}
        except Exception as exc:
            logger.debug("扫描过期 API Key 读取 config.yaml 失败: %s", exc)
            return []
        if not isinstance(parsed, dict):
            return []
        raw_keys = parsed.get("api_keys")
        if not raw_keys:
            return []

        records: list[dict[str, Any]] = []
        if isinstance(raw_keys, list):
            for item in raw_keys:
                try:
                    norm = normalize_api_key_record(item)
                except Exception as exc:
                    logger.warning("跳过格式异常的 API Key 记录: %s", exc)
                    continue
                if norm is not None:
                    records.append(norm)
        elif isinstance(raw_keys, str):
            for line in raw_keys.splitlines():
                for part in line.split(","):
                    try:
                        norm = normalize_api_key_record(part)
                    except Exception:
                        continue
                    if norm is not None:
                        records.append(norm)

        if not records:
            return []

        current_ts = time.time() if now_ts is None else float(now_ts)
        newly_expired: list[dict[str, Any]] = []
        updated_records: list[dict[str, Any]] = []
        for rec in records:
            if is_api_key_expired(rec, now_ts=current_ts):
                if not rec.get("expired") or rec.get("enabled", True):
                    rec = {**rec, "enabled": False, "expired": True}
                    newly_expired.append(rec)
                updated_records.append(rec)
            else:
                updated_records.append(rec)

        if not newly_expired:
            return []

        # 将过期 Key 标记为 expired=True / enabled=False 保留在列表中，避免最后一个 Key 被删光后接口意外变为免密！
        parsed["api_keys"] = [
            serialize_api_key_record_for_yaml(r) for r in updated_records
        ]
        try:
            atomic_write_text(
                resolved,
                yaml.dump(parsed, allow_unicode=True, sort_keys=False),
                mode=0o600,
            )
            invalidate_config_cache()
        except Exception as exc:
            logger.warning("标记过期 API Key 写回 config.yaml 失败: %s", exc)
            return []

        for rec in newly_expired:
            k_val = str(rec.get("key") or "")
            # 过期仅停用保留记录，不清空历史累计用量（续期后总次数限额仍继续生效；只有真正删除 Key 时才清零）
            logger.info(
                "API Key 已过期并自动停用（保留记录与历史用量）: 备注=%s, 前缀=%s, 过期时间=%s",
                rec.get("name") or "API Key",
                mask_api_key(k_val),
                rec.get("expires_at") or "",
            )
        return newly_expired


async def api_key_expiry_cleanup_loop(interval_seconds: float = 60.0) -> None:
    """后台定时巡检任务：在线程池中定期自动清理已过期的 API Key，避免阻塞主事件循环。"""
    import asyncio

    while True:
        try:
            removed = await asyncio.to_thread(purge_expired_api_keys)
            if removed:
                logger.info("定时巡检已自动清理 %d 个过期 API Key", len(removed))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("过期 API Key 定时巡检异常: %s", exc)
        await asyncio.sleep(max(10.0, float(interval_seconds)))


def get_api_key_policy_for_token(token: str | None) -> dict[str, Any] | None:
    """使用常量时间比对根据请求携带的 token 查找对应 API Key 规则；未找到返回 None。"""
    if not token:
        return None
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_api_key_items,
    )

    candidate_bytes = str(token).encode("utf-8", "surrogatepass")
    matched: dict[str, Any] | None = None
    for item in get_configured_api_key_items():
        key_val = str(item.get("key") or "")
        if key_val and secrets.compare_digest(candidate_bytes, key_val.encode("utf-8")):
            matched = item
    return matched


def enforce_api_key_policy(
    request: Request | None,
    model_id: str,
    *,
    consume: bool = True,
    record_rpm: bool = True,
    check_limits: bool = True,
) -> None:
    """在模型调用入口强制执行当前 API Key 的权限、次数与每分钟速率限制。
    check_limits=False & consume=False 用于缓存回放预检（只验 Key 有效性/禁用/模型白名单，放行断线重连取缓存）。
    """
    if request is None:
        return
    req_state = getattr(request, "state", None)
    if req_state is None:
        return
    if getattr(req_state, "is_admin_api_token", False) is True:
        return
    token = getattr(req_state, "api_key_token", None)
    if not token:
        return
    policy = get_api_key_policy_for_token(str(token))
    if policy is None:
        return
    api_key_usage_store.check_and_consume(
        policy=policy,
        model_id=model_id,
        consume=consume,
        record_rpm=record_rpm,
        check_limits=check_limits,
    )


def filter_model_items_for_request(
    request: Request | None,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """若客户端拉取模型列表或详情时携带了 API Key，则校验过期/禁用状态并按模型白名单过滤。"""
    if request is None:
        return items
    from aistudio_api.api.dependencies import (
        _extract_request_token,
        _safe_compare_digest,
    )
    from aistudio_api.config import settings

    req_state = getattr(request, "state", None)
    if (
        req_state is not None
        and getattr(req_state, "is_admin_api_token", False) is True
    ):
        return items
    token = (
        getattr(req_state, "api_key_token", None) if req_state is not None else None
    ) or _extract_request_token(request)
    if not token:
        return items
    if (
        settings.web_password
        and settings.web_password.strip()
        and _safe_compare_digest(str(token), settings.web_password)
    ):
        return items
    policy = get_api_key_policy_for_token(str(token))
    if policy is None:
        return items
    if is_api_key_expired(policy) or not policy.get("enabled", True):
        return []
    allowed = policy.get("allowed_models") or []
    if not allowed:
        return items
    allowed_set = set(allowed)
    filtered: list[dict[str, Any]] = []
    for item in items:
        raw_id = str(item.get("id") or item.get("name") or "")
        base_id = normalize_policy_model_id(raw_id)
        if base_id in allowed_set:
            filtered.append(item)
    return filtered
