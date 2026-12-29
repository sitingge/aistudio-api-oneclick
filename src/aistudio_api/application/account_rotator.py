"""Account rotation and sticky dispatch for multi-account management."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from aistudio_api.config import resolve_rotator_state_file, settings
from aistudio_api.domain.errors import QuotaErrorInfo
from aistudio_api.infrastructure.utils.common import atomic_write_json

if TYPE_CHECKING:
    from aistudio_api.infrastructure.account.account_store import (
        AccountMeta,
        AccountStore,
    )
from aistudio_api.infrastructure.gateway.model_defaults import normalize_model_name
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("rotator")


def _get_experimental_routing_config() -> dict[str, object]:
    """读取实验性切号配置，异常时安全回退为关闭状态。"""
    try:
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_experimental_routing,
        )

        return get_configured_experimental_routing()
    except Exception:
        return {
            "enabled": False,
            "prefer_free_for_unassigned": True,
            "same_tier_failover": True,
            "independent_model_quotas": True,
            "account_models": {},
        }


_TIER_RANK_ORDER: dict[str, int] = {
    "free": 0,
    "plus": 1,
    "pro": 2,
    "ultra": 3,
    "ultra_20x": 4,
}


def _quota_reset_config() -> dict[str, object]:
    """读取每日额度刷新配置，异常时回退为北京时间 16:00（美西 00:00）。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_quota_reset,
    )

    try:
        return get_configured_quota_reset()
    except Exception:
        return {"timezone": "Asia/Shanghai", "hour": 16, "minute": 0}


def _quota_zone() -> ZoneInfo | timezone:
    """解析额度刷新时区；Windows 缺 tzdata 时按固定 UTC+8 兜底，保证不抛异常。"""
    cfg = _quota_reset_config()
    tz_name = str(cfg.get("timezone") or "Asia/Shanghai")
    for candidate in (tz_name, "Asia/Shanghai", "UTC"):
        try:
            return ZoneInfo(candidate)
        except Exception:
            continue
    return timezone(timedelta(hours=8))


def _quota_reset_moment(dt: datetime) -> datetime:
    """返回给定时刻所在自然日的刷新时刻。"""
    cfg = _quota_reset_config()
    hour = int(str(cfg.get("hour", 16)))
    minute = int(str(cfg.get("minute", 0)))
    return dt.replace(hour=hour, minute=minute, second=0, microsecond=0)


def get_pacific_date_key(ts: float | None = None) -> str:
    """获取当前「额度日」日期键 YYYY-MM-DD（以配置的每日刷新时刻为日界）。"""
    try:
        tz = _quota_zone()
        now_dt = datetime.fromtimestamp(ts or time.time(), tz=tz)
        boundary = _quota_reset_moment(now_dt)
        if now_dt < boundary:
            now_dt = now_dt - timedelta(days=1)
        return now_dt.strftime("%Y-%m-%d")
    except Exception:
        dt = datetime.fromtimestamp((ts or time.time()) - 28800, tz=UTC)
        return dt.strftime("%Y-%m-%d")


def get_seconds_until_pacific_midnight(ts: float | None = None) -> float:
    """获取距离下一次每日额度刷新的秒数（转 UTC 相减以消除跨夏令时 1h 偏差）。"""
    try:
        tz = _quota_zone()
        now_dt = datetime.fromtimestamp(ts or time.time(), tz=tz)
        next_reset = _quota_reset_moment(now_dt)
        if now_dt >= next_reset:
            next_reset = next_reset + timedelta(days=1)
        return max(
            0.0,
            (next_reset.astimezone(UTC) - now_dt.astimezone(UTC)).total_seconds(),
        )
    except Exception:
        now = time.time()
        pacific_offset = -28800  # UTC-8
        now_pacific = now + pacific_offset
        seconds_in_day = 86400
        remaining = seconds_in_day - (int(now_pacific) % seconds_in_day)
        return float(remaining)


def get_quota_reset_info() -> dict[str, object]:
    """返回额度刷新时刻的完整可视化信息，供前端倒计时与设置页使用。"""
    cfg = _quota_reset_config()
    tz_name = str(cfg.get("timezone") or "Asia/Shanghai")
    hour = int(str(cfg.get("hour", 16)))
    minute = int(str(cfg.get("minute", 0)))
    remaining = get_seconds_until_pacific_midnight()
    try:
        tz = _quota_zone()
        now_dt = datetime.fromtimestamp(time.time(), tz=tz)
        next_reset = _quota_reset_moment(now_dt)
        if now_dt >= next_reset:
            next_reset = next_reset + timedelta(days=1)
        next_reset_iso = next_reset.isoformat()
        tz_offset = now_dt.strftime("%z")
    except Exception:
        next_reset_iso = ""
        tz_offset = ""
        tz = UTC
    local_hhmm = f"{hour:02d}:{minute:02d}"
    beijing_equiv = ""
    try:
        beijing_next = next_reset.astimezone(ZoneInfo("Asia/Shanghai"))
        beijing_equiv = beijing_next.strftime("%Y-%m-%d %H:%M")
    except Exception:
        beijing_equiv = ""
    return {
        "timezone": tz_name,
        "hour": hour,
        "minute": minute,
        "local_time": local_hhmm,
        "timezone_offset": tz_offset,
        "next_reset_at": next_reset_iso,
        "next_reset_beijing": beijing_equiv,
        "seconds_remaining": int(max(0.0, remaining)),
        "quota_date_key": get_pacific_date_key(),
    }


def get_network_policy() -> dict[str, object]:
    """读取网络类故障处置策略。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_network_policy,
    )

    try:
        return get_configured_network_policy()
    except Exception:
        return {
            "same_account_retries": 2,
            "retry_backoff_seconds": 0.8,
            "rotate_after": 2,
            "avoid_seconds": 20,
        }


def normalize_model_key(model: str | None) -> str | None:
    """统一模型标识（去除 models/ 前缀并转小写），确保单模型统计准确隔离。"""
    if not model:
        return None
    return normalize_model_name(model)


@dataclass(slots=True)
class AccountModelDailyStats:
    """单账号在特定模型当天的统计数据。"""

    requests: int = 0
    success: int = 0
    rate_limited: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    last_used: float = 0.0
    cooldown_until: float = 0.0
    drip_mode: bool = False
    last_limit_metric: str = ""
    last_limit_value: int | None = None
    last_limit_unit: str = ""
    last_limit_dimension: str = ""
    last_limit_reason: str = ""
    last_limit_retry_after: float | None = None

    def limit_badge_label(self) -> str:
        """根据最近一次 429 的解析结果返回 TPD / TPM / RPD / RPM 等简明标签。"""
        unit = (self.last_limit_unit or "").strip().lower()
        dim = (self.last_limit_dimension or "").strip().lower()
        if unit == "zero":
            return "无额度"
        if dim == "token":
            if unit == "day":
                return "TPD"
            if unit == "minute":
                return "TPM"
            return "TOK"
        if dim == "request":
            if unit == "day":
                return "RPD"
            if unit == "minute":
                return "RPM"
            return "REQ"
        if unit == "day":
            return "日限"
        if unit == "minute":
            return "分限"
        return "429" if self.cooldown_until > time.time() else ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> AccountModelDailyStats:
        def _as_int(v: object) -> int:
            try:
                return int(str(v)) if v is not None else 0
            except (ValueError, TypeError):
                return 0

        def _as_float(v: object) -> float:
            try:
                return float(str(v)) if v is not None else 0.0
            except (ValueError, TypeError):
                return 0.0

        return cls(
            requests=_as_int(data.get("requests")),
            success=_as_int(data.get("success")),
            rate_limited=_as_int(data.get("rate_limited")),
            errors=_as_int(data.get("errors")),
            prompt_tokens=_as_int(data.get("prompt_tokens")),
            completion_tokens=_as_int(data.get("completion_tokens")),
            reasoning_tokens=_as_int(data.get("reasoning_tokens")),
            cached_tokens=_as_int(data.get("cached_tokens")),
            total_tokens=_as_int(data.get("total_tokens")),
            last_used=_as_float(data.get("last_used")),
            cooldown_until=_as_float(data.get("cooldown_until")),
            drip_mode=bool(data.get("drip_mode")),
            last_limit_metric=str(data.get("last_limit_metric") or ""),
            last_limit_value=(
                _as_int(data["last_limit_value"])
                if data.get("last_limit_value") is not None
                else None
            ),
            last_limit_unit=str(data.get("last_limit_unit") or ""),
            last_limit_dimension=str(data.get("last_limit_dimension") or ""),
            last_limit_reason=str(data.get("last_limit_reason") or ""),
            last_limit_retry_after=(
                _as_float(data["last_limit_retry_after"])
                if data.get("last_limit_retry_after") is not None
                else None
            ),
        )


@dataclass
class AccountStats:
    """账号多维透视与运行调度统计（按 Account x Model x Date 原生划分）。"""

    account_id: str
    total_requests: int = 0
    total_success: int = 0
    total_rate_limited: int = 0
    total_errors: int = 0
    auth_errors: int = 0
    last_used: float = 0.0
    last_rate_limited: float = 0.0
    last_auth_error: float = 0.0
    session_expired: bool = False
    last_session_expired: float = 0.0
    session_expired_until: float = 0.0
    session_expired_count: int = 0
    # 网络类故障（403/5xx/传输中断）计数：仅影响调度打分与短时规避，绝不消耗模型额度
    network_faults: int = 0
    last_network_fault: float = 0.0
    network_avoid_until: float = 0.0
    daily_date_la: str = ""
    daily_models: dict[str, AccountModelDailyStats] = field(default_factory=dict)
    # 单账号×单模型不支持缓存：clean_model -> {"until": float, "reason": str, "recorded_at": float}
    unsupported_models: dict[str, dict[str, object]] = field(default_factory=dict)

    # 快捷属性，保持调用方代码简洁
    @property
    def requests(self) -> int:
        return self.total_requests

    @requests.setter
    def requests(self, val: int) -> None:
        self.total_requests = val

    @property
    def success(self) -> int:
        return self.total_success

    @success.setter
    def success(self, val: int) -> None:
        self.total_success = val

    @property
    def rate_limited(self) -> int:
        return self.total_rate_limited

    @rate_limited.setter
    def rate_limited(self, val: int) -> None:
        self.total_rate_limited = val

    @property
    def errors(self) -> int:
        return self.total_errors

    @errors.setter
    def errors(self, val: int) -> None:
        self.total_errors = val

    def _check_date_reset(self, current_la: str) -> None:
        """若跨入新的一天（美西 00:00 PST），自动清零今日模型统计，但保留未到期的显式 429 冷却锁定。"""
        if not self.daily_date_la:
            self.daily_date_la = current_la
            return
        if self.daily_date_la < current_la:
            now = time.time()
            preserved: dict[str, AccountModelDailyStats] = {}
            for m_key, m_stats in self.daily_models.items():
                if (
                    m_stats.last_limit_retry_after is not None
                    and m_stats.last_limit_retry_after > 0
                    and m_stats.cooldown_until > now
                ):
                    preserved[m_key] = AccountModelDailyStats(
                        cooldown_until=m_stats.cooldown_until,
                        drip_mode=m_stats.drip_mode,
                        last_limit_metric=m_stats.last_limit_metric,
                        last_limit_value=m_stats.last_limit_value,
                        last_limit_unit=m_stats.last_limit_unit,
                        last_limit_dimension=m_stats.last_limit_dimension,
                        last_limit_reason=m_stats.last_limit_reason,
                        last_limit_retry_after=m_stats.last_limit_retry_after,
                    )
            self.daily_models = preserved
            self.daily_date_la = current_la

    def get_model_daily(self, model: str | None) -> AccountModelDailyStats:
        """获取或创建指定模型在当天的统计对象。"""
        current_la = get_pacific_date_key()
        self._check_date_reset(current_la)
        norm_m = normalize_model_key(model) or "general"
        if norm_m not in self.daily_models:
            self.daily_models[norm_m] = AccountModelDailyStats()
        return self.daily_models[norm_m]

    def _quota_siblings(self, model: str | None) -> tuple[str, ...]:
        if not model:
            return ()
        norm_m = normalize_model_key(model)
        if not norm_m:
            return ()
        # 实验性切号开启且启用按模型独立额度统计时，禁止不同模型间连带冷却
        exp_cfg = _get_experimental_routing_config()
        if exp_cfg.get("enabled") and exp_cfg.get("independent_model_quotas", True):
            return (norm_m,)
        try:
            from aistudio_api.infrastructure.gateway.model_discovery import (
                model_discovery,
            )

            siblings = model_discovery.get_quota_family_siblings(norm_m)
            if siblings:
                return siblings
        except Exception:
            pass
        return (norm_m,)

    def is_session_expired_active(self, now: float | None = None) -> bool:
        """判断 401 登录失效隔离是否仍在有效期内；到期后自动放行重试，防止无扩展服务器永久停用。"""
        if not self.session_expired:
            return False
        cur = time.time() if now is None else float(now)
        deadline = self.session_expired_until
        if deadline <= 0.0 and self.last_session_expired > 0.0:
            # 兼容旧版持久化数据：默认按 30 分钟时限处理
            deadline = self.last_session_expired + 1800.0
        return not (deadline > 0.0 and cur >= deadline)

    def is_model_unsupported(self, model: str | None, now: float | None = None) -> bool:
        """检查该账号是否已自动学习为暂不支持指定模型（精准隔离到单个模型，不连累其他模型）。"""
        if not model or not self.unsupported_models:
            return False
        norm_m = normalize_model_key(model)
        if not norm_m:
            return False
        info = self.unsupported_models.get(norm_m)
        if not isinstance(info, dict):
            return False
        cur = time.time() if now is None else float(now)
        try:
            until = float(str(info.get("until") or 0.0))
        except (ValueError, TypeError):
            until = 0.0
        if until > cur:
            return True
        self.unsupported_models.pop(norm_m, None)
        return False

    def record_model_unsupported(
        self,
        model: str,
        reason: str = "",
        *,
        duration_seconds: float | None = None,
    ) -> float:
        """记录该账号暂不支持指定模型，默认持续至下次每日配额刷新（6~24 小时自动重测）。"""
        now = time.time()
        norm_m = normalize_model_key(model)
        if not norm_m:
            return now
        if duration_seconds is not None and duration_seconds > 0:
            ttl = float(duration_seconds)
        else:
            until_reset = get_seconds_until_pacific_midnight(now)
            ttl = max(21600.0, min(86400.0, until_reset))
        until = now + ttl
        self.unsupported_models[norm_m] = {
            "until": until,
            "reason": str(reason or "当前账号不支持该模型")[:180],
            "recorded_at": now,
        }
        return until

    def get_active_unsupported_models(
        self, now: float | None = None
    ) -> dict[str, dict[str, object]]:
        """返回仍在有效隔离期内的不支持模型映射，并自动清理过期项。"""
        cur = time.time() if now is None else float(now)
        active: dict[str, dict[str, object]] = {}
        expired: list[str] = []
        for m_key, info in self.unsupported_models.items():
            if not isinstance(info, dict):
                expired.append(m_key)
                continue
            try:
                until = float(str(info.get("until") or 0.0))
            except (ValueError, TypeError):
                until = 0.0
            if until > cur:
                active[m_key] = {
                    "remaining": max(1, int(until - cur)),
                    "reason": str(info.get("reason") or "当前账号不支持该模型"),
                    "until": datetime.fromtimestamp(until, tz=UTC).isoformat(),
                }
            else:
                expired.append(m_key)
        for m_key in expired:
            self.unsupported_models.pop(m_key, None)
        return active

    def is_available(self, model: str | None = None) -> bool:
        """检查账号在指定模型下是否可用（软限额超标不禁用，仅上游真 429 冷却、单模型不支持与有效期内登录态失效不可用）。"""
        now = time.time()
        if self.is_session_expired_active(now):
            return False
        current_la = get_pacific_date_key(now)
        self._check_date_reset(current_la)

        global_stats = self.daily_models.get("general")
        if global_stats and global_stats.cooldown_until > now:
            return False
        if model:
            if self.is_model_unsupported(model, now):
                return False
            for key in self._quota_siblings(model):
                m_stats = self.daily_models.get(key)
                if m_stats and m_stats.cooldown_until > now:
                    return False

        return True

    def get_cooldown_remaining(self, model: str | None = None) -> float:
        """获取距离配额刷新的剩余秒数。"""
        now = time.time()
        current_la = get_pacific_date_key(now)
        self._check_date_reset(current_la)
        if self.is_session_expired_active(now):
            return 0.0
        global_cd = 0.0
        global_stats = self.daily_models.get("general")
        if global_stats and global_stats.cooldown_until > now:
            global_cd = global_stats.cooldown_until - now
        if model:
            max_cd = global_cd
            for key in self._quota_siblings(model):
                m_stats = self.daily_models.get(key)
                if m_stats and m_stats.cooldown_until > now:
                    max_cd = max(max_cd, m_stats.cooldown_until - now)
            return max_cd
        return max(
            (
                m_stats.cooldown_until - now
                for m_stats in self.daily_models.values()
                if m_stats.cooldown_until > now
            ),
            default=0.0,
        )

    def record_success(
        self, model: str | None = None, usage: dict[str, object] | None = None
    ) -> None:
        now = time.time()
        self.total_requests += 1
        self.total_success += 1
        self.last_used = now
        self.auth_errors = 0
        self.network_faults = 0
        self.network_avoid_until = 0.0
        self.session_expired = False
        self.session_expired_until = 0.0
        self.session_expired_count = 0

        def _reset_transient_rate_limit(st: AccountModelDailyStats) -> None:
            st.cooldown_until = 0.0
            st.last_limit_reason = ""
            st.last_limit_retry_after = None
            # 明确日限（day/zero）保留滴流态；原因不明或分钟级 429 一旦调用成功就清掉滴流态和次数，
            # 防止后面偶尔限流一次就直接飙到 1800s/3600s 冷却。
            if not st.drip_mode or (st.last_limit_unit or "").strip().lower() in (
                "",
                "unknown",
                "minute",
            ):
                st.drip_mode = False
                st.rate_limited = 0

        m_stats = self.get_model_daily(model)
        m_stats.requests += 1
        m_stats.success += 1
        m_stats.last_used = now
        _reset_transient_rate_limit(m_stats)
        if model:
            for key in self._quota_siblings(model):
                sib_stats = self.daily_models.get(key)
                if sib_stats is not None:
                    _reset_transient_rate_limit(sib_stats)

        if usage:
            pt = int(str(usage.get("prompt_tokens") or 0))
            ct = int(str(usage.get("completion_tokens") or 0))
            tt = int(str(usage.get("total_tokens") or 0))
            details = usage.get("completion_tokens_details")
            rt = 0
            if isinstance(details, dict):
                rt = int(str(details.get("reasoning_tokens") or 0))
            cached = int(str(usage.get("cached_tokens") or 0))
            m_stats.prompt_tokens += pt
            m_stats.completion_tokens += ct
            m_stats.reasoning_tokens += rt
            m_stats.cached_tokens += cached
            m_stats.total_tokens += tt if tt else (pt + ct)

    def record_rate_limited(
        self,
        model: str | None = None,
        *,
        daily: bool = False,
        quota_info: QuotaErrorInfo | None = None,
    ) -> None:
        now = time.time()
        cooldown_seconds = get_seconds_until_pacific_midnight()

        target_key = (
            "general" if (quota_info is not None and quota_info.is_global) else model
        )
        m_stats = self.get_model_daily(target_key)
        already_cooling = m_stats.cooldown_until > now
        self.total_requests += 1
        self.last_rate_limited = now
        m_stats.requests += 1
        m_stats.last_used = now
        if quota_info is not None:
            if quota_info.metric:
                m_stats.last_limit_metric = quota_info.metric
            if quota_info.limit is not None:
                m_stats.last_limit_value = quota_info.limit
            if quota_info.unit:
                m_stats.last_limit_unit = quota_info.unit
            if quota_info.dimension and quota_info.dimension != "unknown":
                m_stats.last_limit_dimension = quota_info.dimension
            reason_text = (
                quota_info.description or quota_info.raw_message or ""
            ).strip()
            if reason_text:
                m_stats.last_limit_reason = reason_text[:240]
            if (
                quota_info.retry_after_seconds is not None
                and quota_info.retry_after_seconds > 0
            ):
                m_stats.last_limit_retry_after = quota_info.retry_after_seconds

        if already_cooling:
            # 该模型当前已在冷却窗口内（多笔并发请求同时撞 429）：不重复累加限流阶梯，
            # 避免 5 个并发请求瞬间把 60s 冷却直接拉成 1 小时；仅当新回报更长的明确冷却时顺延。
            explicit_retry = (
                quota_info.retry_after_seconds
                if quota_info is not None
                and quota_info.retry_after_seconds is not None
                and quota_info.retry_after_seconds > 0
                else None
            )
            effective_daily = daily or (quota_info is not None and quota_info.is_daily)
            if effective_daily:
                m_stats.drip_mode = True
                m_stats.cooldown_until = max(
                    m_stats.cooldown_until,
                    now + max(1.0, cooldown_seconds, explicit_retry or 0.0),
                )
            elif explicit_retry is not None:
                m_stats.cooldown_until = max(
                    m_stats.cooldown_until, now + max(1.0, explicit_retry)
                )
            return

        self.total_rate_limited += 1
        m_stats.rate_limited += 1

        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_rotator_settings,
        )

        rot_cfg = get_configured_rotator_settings()
        cooldowns = rot_cfg["cooldowns"]
        if not isinstance(cooldowns, dict):
            raise RuntimeError("rotator 配置缺少 cooldowns 配置块")
        cd_short = float(str(cooldowns["rate_limited_short"]))
        cd_drip = float(str(cooldowns["rate_limited_drip"]))
        cd_drip_ext = float(str(cooldowns["rate_limited_drip_extended"]))

        explicit_retry = (
            quota_info.retry_after_seconds
            if quota_info is not None
            and quota_info.retry_after_seconds is not None
            and quota_info.retry_after_seconds > 0
            else None
        )
        effective_daily = daily or (quota_info is not None and quota_info.is_daily)
        if effective_daily:
            m_stats.drip_mode = True
            effective_cooldown = max(1.0, cooldown_seconds, explicit_retry or 0.0)
        elif explicit_retry is not None and (
            explicit_retry > 120.0
            or (quota_info is not None and quota_info.unit in ("day", "zero"))
        ):
            if explicit_retry >= 300.0:
                m_stats.drip_mode = True
            effective_cooldown = max(1.0, explicit_retry)
        elif quota_info is not None and quota_info.unit == "minute":
            raw_retry = (
                (explicit_retry + 0.5) if explicit_retry is not None else cd_short
            )
            effective_cooldown = min(
                max(1.0, raw_retry), 120.0, max(1.0, cooldown_seconds)
            )
        elif quota_info is not None and quota_info.unit == "zero":
            effective_cooldown = min(max(60.0, cd_drip_ext), max(1.0, cooldown_seconds))
        elif quota_info is not None and quota_info.unit == "unknown":
            escalate_steps = (60.0, 300.0, 900.0, 1800.0, 3600.0)
            idx = min(max(0, m_stats.rate_limited - 1), len(escalate_steps) - 1)
            base_cd = escalate_steps[idx]
            if explicit_retry is not None:
                base_cd = max(base_cd, explicit_retry + 0.5)
            if idx >= 2:
                m_stats.drip_mode = True
            effective_cooldown = min(base_cd, max(1.0, cooldown_seconds))
        else:
            is_drip = m_stats.drip_mode
            limit_count = m_stats.rate_limited
            if is_drip:
                cooldown_duration = cd_drip if limit_count <= 4 else cd_drip_ext
            elif limit_count <= 2:
                cooldown_duration = cd_short
            else:
                m_stats.drip_mode = True
                cooldown_duration = cd_drip
            effective_cooldown = min(cooldown_duration, max(60.0, cooldown_seconds))
        m_stats.cooldown_until = now + effective_cooldown

    def record_error(self, model: str | None = None) -> None:
        self.total_requests += 1
        self.total_errors += 1
        self.last_used = time.time()
        m_stats = self.get_model_daily(model)
        m_stats.requests += 1
        m_stats.errors += 1
        m_stats.last_used = time.time()

    def record_network_fault(self, model: str | None = None) -> None:
        """记录一次网络类故障（403/5xx/传输中断）。

        与 429 的本质区别：这里**不写** ``daily_models[m].requests``、
        也不设置 ``cooldown_until``，因此不会消耗/锁死任何模型额度；
        只累积故障分并在连续失败达到阈值后给出一小段「规避窗口」，
        让调度器在不频繁换号的前提下优先挑别的账号。
        """
        now = time.time()
        self.network_faults += 1
        self.last_network_fault = now
        self.last_used = now
        policy = get_network_policy()
        try:
            rotate_after = int(str(policy.get("rotate_after", 2)))
        except (TypeError, ValueError):
            rotate_after = 2
        try:
            avoid_seconds = float(str(policy.get("avoid_seconds", 20.0)))
        except (TypeError, ValueError):
            avoid_seconds = 20.0
        if self.network_faults >= max(1, rotate_after):
            self.network_avoid_until = now + max(0.0, avoid_seconds)
        if model:
            m_stats = self.get_model_daily(model)
            # 网络波动只记录在 network_faults / network_avoid_until 中，
            # 不累加当日 m_stats.errors，也不计入 requests，避免网络抖动把可用账号打分拖死。
            m_stats.last_used = now

    def is_network_avoided(self, ts: float | None = None) -> bool:
        """是否处于网络故障规避窗口内（软规避，不阻止单账号兜底使用）。"""
        return self.network_avoid_until > (ts or time.time())

    def record_auth_error(self, model: str | None = None) -> None:
        now = time.time()
        self.total_errors += 1
        self.auth_errors += 1
        self.last_auth_error = now
        self.last_used = now
        # 403 鉴权/WAA 重试未消耗上游模型配额，只记错误计数，不累加 requests
        m_stats = self.get_model_daily(model)
        m_stats.errors += 1

    def record_session_expired(self, model: str | None = None) -> None:
        now = time.time()
        self.last_auth_error = now
        self.last_used = now
        if self.is_session_expired_active(now):
            # 账号当前已处于有效隔离窗口内（多笔并发请求同时回 401）：不重复累加计次或翻倍隔离时长
            self.last_session_expired = now
            return
        self.total_errors += 1
        self.auth_errors += 1
        self.session_expired = True
        self.session_expired_count += 1
        # 带上限的渐进退避隔离：30m -> 1h -> 2h -> 4h（封顶 6h），到期自动放行重试，再失败再延长
        ttl = min(21600.0, 1800.0 * (2 ** min(self.session_expired_count - 1, 3)))
        self.last_session_expired = now
        self.session_expired_until = now + ttl
        # 401 登录态失效未消耗上游模型配额，只记错误计数，不累加 requests
        m_stats = self.get_model_daily(model)
        m_stats.errors += 1

    def clear_cooldown(
        self,
        model: str | None = None,
        *,
        reset_network: bool = False,
        preserve_drip: bool = False,
    ) -> None:
        """清除冷却与 429/403/失效锁定。

        默认只解除 429 冷却与规避窗口，保留网络故障计数（供调度打分与展示统计）；
        显式重置（用户在号池页面点「清冷却」）时才会把网络故障计数一并归零；
        ``preserve_drip=True`` 用于切号激活已可用账号时保留当日限流滴流态与次数。
        """
        now = time.time()
        self.auth_errors = 0
        self.network_avoid_until = 0.0
        if reset_network:
            self.network_faults = 0
        self.session_expired = False
        self.last_session_expired = 0.0
        self.session_expired_until = 0.0
        self.session_expired_count = 0
        if model:
            if not preserve_drip:
                norm_m = normalize_model_key(model)
                if norm_m:
                    self.unsupported_models.pop(norm_m, None)
            for key in self._quota_siblings(model):
                if key in self.daily_models:
                    st = self.daily_models[key]
                    if preserve_drip:
                        if st.cooldown_until <= now:
                            st.cooldown_until = 0.0
                    else:
                        st.cooldown_until = 0.0
                        st.rate_limited = 0
                        st.drip_mode = False
        else:
            if not preserve_drip:
                self.unsupported_models.clear()
            for st in self.daily_models.values():
                if preserve_drip:
                    if st.cooldown_until <= now:
                        st.cooldown_until = 0.0
                else:
                    st.cooldown_until = 0.0
                    st.rate_limited = 0
                    st.drip_mode = False

    def to_dict(self) -> dict[str, object]:
        return {
            "account_id": self.account_id,
            "total_requests": self.total_requests,
            "total_success": self.total_success,
            "total_rate_limited": self.total_rate_limited,
            "total_errors": self.total_errors,
            "auth_errors": self.auth_errors,
            "last_used": self.last_used,
            "last_rate_limited": self.last_rate_limited,
            "last_auth_error": self.last_auth_error,
            "session_expired": self.session_expired,
            "last_session_expired": self.last_session_expired,
            "session_expired_until": self.session_expired_until,
            "session_expired_count": self.session_expired_count,
            "network_faults": self.network_faults,
            "last_network_fault": self.last_network_fault,
            "network_avoid_until": self.network_avoid_until,
            "daily_date_la": self.daily_date_la,
            "daily_models": {
                m: m_stats.to_dict() for m, m_stats in self.daily_models.items()
            },
            "unsupported_models": dict(self.unsupported_models),
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> AccountStats:
        def _as_int(v: object) -> int:
            try:
                return int(str(v)) if v is not None else 0
            except (ValueError, TypeError):
                return 0

        def _as_float(v: object) -> float:
            try:
                return float(str(v)) if v is not None else 0.0
            except (ValueError, TypeError):
                return 0.0

        raw_daily = data.get("daily_models")
        daily_models: dict[str, AccountModelDailyStats] = {}
        if isinstance(raw_daily, dict):
            for m, m_data in raw_daily.items():
                if isinstance(m_data, dict):
                    daily_models[str(m)] = AccountModelDailyStats.from_dict(m_data)

        # 兼容旧版本保存的扁平字段
        tot_req = _as_int(data.get("total_requests") or data.get("requests"))
        tot_succ = _as_int(data.get("total_success") or data.get("success"))
        tot_limit = _as_int(data.get("total_rate_limited") or data.get("rate_limited"))
        tot_err = _as_int(data.get("total_errors") or data.get("errors"))

        old_model_reqs = data.get("model_requests")
        old_model_cds = data.get("model_cooldowns")
        old_model_rates = data.get("model_rate_limited")
        old_model_drips = data.get("model_drip_mode")
        if not daily_models and (
            isinstance(old_model_reqs, dict)
            or isinstance(old_model_cds, dict)
            or isinstance(old_model_rates, dict)
            or isinstance(old_model_drips, dict)
        ):
            all_keys: set[str] = set()
            for source in (
                old_model_reqs,
                old_model_cds,
                old_model_rates,
                old_model_drips,
            ):
                if isinstance(source, dict):
                    all_keys.update(str(k) for k in source)
            for m_k in all_keys:
                daily_models[str(m_k)] = AccountModelDailyStats(
                    requests=_as_int(old_model_reqs.get(m_k))
                    if isinstance(old_model_reqs, dict)
                    else 0,
                    rate_limited=_as_int(old_model_rates.get(m_k))
                    if isinstance(old_model_rates, dict)
                    else 0,
                    cooldown_until=_as_float(old_model_cds.get(m_k))
                    if isinstance(old_model_cds, dict)
                    else 0.0,
                    drip_mode=bool(old_model_drips.get(m_k))
                    if isinstance(old_model_drips, dict)
                    else False,
                )
        raw_unsupported = data.get("unsupported_models")
        unsupported_models: dict[str, dict[str, object]] = {}
        now_ts = time.time()
        if isinstance(raw_unsupported, dict):
            for m_k, raw_info in raw_unsupported.items():
                if not isinstance(raw_info, dict):
                    continue
                until_val = _as_float(raw_info.get("until"))
                if until_val > now_ts:
                    unsupported_models[str(m_k)] = {
                        "until": until_val,
                        "reason": str(raw_info.get("reason") or "当前账号不支持该模型")[
                            :180
                        ],
                        "recorded_at": _as_float(raw_info.get("recorded_at")),
                    }
        return cls(
            account_id=str(data.get("account_id") or ""),
            total_requests=tot_req,
            total_success=tot_succ,
            total_rate_limited=tot_limit,
            total_errors=tot_err,
            auth_errors=_as_int(data.get("auth_errors")),
            last_used=_as_float(data.get("last_used")),
            last_rate_limited=_as_float(data.get("last_rate_limited")),
            last_auth_error=_as_float(data.get("last_auth_error")),
            session_expired=bool(data.get("session_expired")),
            last_session_expired=_as_float(data.get("last_session_expired")),
            session_expired_until=_as_float(data.get("session_expired_until")),
            session_expired_count=_as_int(data.get("session_expired_count")),
            network_faults=_as_int(data.get("network_faults")),
            last_network_fault=_as_float(data.get("last_network_fault")),
            network_avoid_until=_as_float(data.get("network_avoid_until")),
            daily_date_la=str(data.get("daily_date_la") or get_pacific_date_key()),
            daily_models=daily_models,
            unsupported_models=unsupported_models,
        )


class AccountRotator:
    """账号调度管理器。

    核心流程：
    1. 候选过滤（使能开关、登录态、分组、订阅要求、429 冷却）；
    2. 基于配额消耗比与订阅保护的打分择优；
    3. 业务分组与方案预设。
    """

    def __init__(self, account_store: AccountStore) -> None:
        self._store = account_store
        self._stats: dict[str, AccountStats] = {}
        self._lock = asyncio.Lock()
        self._last_saved_time: float = 0.0
        self._save_task: asyncio.Task[None] | None = None
        self.load_state()
        self.cleanup_ghost_accounts()
        for account in self._store.list_accounts():
            if account.id not in self._stats:
                self._stats[account.id] = AccountStats(account_id=account.id)

    def load_state(self) -> None:
        """从持久化文件恢复账号统计状态。"""
        if not settings.persist_rotator:
            return
        state_file = resolve_rotator_state_file()
        if not state_file.is_file():
            return
        try:
            raw = state_file.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict):
                for acc_id, item in data.items():
                    if isinstance(item, dict):
                        self._stats[str(acc_id)] = AccountStats.from_dict(item)
                logger.info(
                    "加载账号统计: path=%s, 数量=%d",
                    state_file,
                    len(self._stats),
                )
        except Exception as e:
            logger.warning("读取账号统计失败 (%s): %s", state_file, e)

    def save_state(self) -> None:
        """持久化保存账号调度与统计状态。"""
        if not settings.persist_rotator:
            return
        state_file = resolve_rotator_state_file()
        try:
            payload = {acc_id: stats.to_dict() for acc_id, stats in self._stats.items()}
            atomic_write_json(state_file, payload)
            self._last_saved_time = time.time()
        except Exception as e:
            logger.warning("保存账号统计失败 (%s): %s", state_file, e)

    def _schedule_debounced_save(self, delay: float = 2.0) -> None:
        if not settings.persist_rotator:
            return
        now = time.time()
        if now - self._last_saved_time >= 5.0:
            self.save_state()
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.save_state()
            return

        if self._save_task is not None and not self._save_task.done():
            return

        async def _delayed():
            await asyncio.sleep(delay)
            self.save_state()

        self._save_task = loop.create_task(_delayed())

    def get_account_stats(self, account_id: str) -> AccountStats | None:
        """获取指定账号的统计对象。"""
        stats = self._stats.get(account_id)
        if stats is None and any(
            a.id == account_id for a in self._store.list_accounts()
        ):
            stats = AccountStats(account_id=account_id)
            self._stats[account_id] = stats
        return stats

    def is_account_available(self, account_id: str, model: str | None = None) -> bool:
        """检查指定账号在特定模型下是否可用（遵循使能开关、登录态与真 429 冷却）。"""
        account = self._store.get_account(account_id)
        if not account or not account.enabled:
            return False
        stats = self.get_account_stats(account_id)
        return bool(stats and stats.is_available(model))

    def get_all_stats(self) -> dict[str, dict[str, object]]:
        """获取所有账号的运行透视与配额状态。"""
        from aistudio_api.infrastructure.gateway.model_defaults import (
            resolve_tier_quota_limits,
        )

        result: dict[str, dict[str, object]] = {}
        current_la = get_pacific_date_key()
        exp_cfg = _get_experimental_routing_config()
        exp_account_models = exp_cfg.get("account_models")
        assigned_map: dict[str, list[str]] = (
            exp_account_models if isinstance(exp_account_models, dict) else {}
        )

        for account in self._store.list_accounts():
            stats = self._stats.get(account.id, AccountStats(account_id=account.id))
            stats._check_date_reset(current_la)
            tier_str = getattr(account, "tier", "Free") or "Free"

            today_models_data: dict[str, dict[str, object]] = {}
            model_cooldowns_dict: dict[str, int] = {}
            today_total_requests = 0
            today_total_tokens = 0

            for m_key, m_stats in stats.daily_models.items():
                today_total_requests += m_stats.requests
                today_total_tokens += m_stats.total_tokens
                limits = resolve_tier_quota_limits(tier_str, m_key)
                quota = limits.daily_limit
                token_quota = limits.daily_token_limit
                req_pct = round((m_stats.requests / max(1, quota)) * 100, 1)
                tok_pct = (
                    round((m_stats.total_tokens / token_quota) * 100, 1)
                    if token_quota and token_quota > 0
                    else 0.0
                )
                used_pct = max(req_pct, tok_pct)
                rem_cd = (
                    max(0, int(m_stats.cooldown_until - time.time()))
                    if m_stats.cooldown_until > time.time()
                    else 0
                )
                if rem_cd > 0:
                    model_cooldowns_dict[m_key] = rem_cd

                today_models_data[m_key] = {
                    "requests": m_stats.requests,
                    "success": m_stats.success,
                    "rate_limited": m_stats.rate_limited,
                    "errors": m_stats.errors,
                    "prompt_tokens": m_stats.prompt_tokens,
                    "completion_tokens": m_stats.completion_tokens,
                    "reasoning_tokens": m_stats.reasoning_tokens,
                    "cached_tokens": m_stats.cached_tokens,
                    "total_tokens": m_stats.total_tokens,
                    "configured_quota": quota,
                    "configured_token_quota": token_quota,
                    "quota_used_percent": used_pct,
                    "token_quota_used_percent": tok_pct,
                    "cooldown_remaining": rem_cd,
                    "cooldown_until": (
                        datetime.fromtimestamp(
                            m_stats.cooldown_until, tz=UTC
                        ).isoformat()
                        if rem_cd > 0
                        else None
                    ),
                    "drip_mode": m_stats.drip_mode,
                    "is_available": rem_cd == 0,
                    "last_limit_metric": m_stats.last_limit_metric or None,
                    "last_limit_unit": m_stats.last_limit_unit or None,
                    "last_limit_dimension": m_stats.last_limit_dimension or None,
                    "last_limit_reason": m_stats.last_limit_reason or None,
                    "last_limit_badge": m_stats.limit_badge_label() or None,
                }
            result[account.id] = {
                "name": account.name,
                "email": account.email,
                "auth_user": account.auth_user,
                "tier": tier_str,
                "is_trial": bool(getattr(account, "is_trial", False)),
                "enabled": account.enabled,
                "group": account.group,
                "notes": account.notes,
                "requests": stats.total_requests,
                "success": stats.total_success,
                "rate_limited": stats.total_rate_limited,
                "errors": stats.total_errors,
                "today_total_requests": today_total_requests,
                "today_total_tokens": today_total_tokens,
                "last_used": (
                    datetime.fromtimestamp(stats.last_used, tz=UTC).isoformat()
                    if stats.last_used
                    else None
                ),
                "last_rate_limited": (
                    datetime.fromtimestamp(stats.last_rate_limited, tz=UTC).isoformat()
                    if stats.last_rate_limited
                    else None
                ),
                "is_available": account.enabled and stats.is_available(),
                "needs_verification": bool(
                    getattr(account, "needs_verification", False)
                ),
                "verification_reason": getattr(account, "verification_reason", None),
                "session_expired": stats.is_session_expired_active(),
                "session_expired_remaining": (
                    max(
                        0,
                        int(
                            (
                                stats.session_expired_until
                                if stats.session_expired_until > 0
                                else (stats.last_session_expired + 1800.0)
                            )
                            - time.time()
                        ),
                    )
                    if stats.is_session_expired_active()
                    else 0
                ),
                "auth_errors": stats.auth_errors,
                "network_faults": stats.network_faults,
                "network_avoid_remaining": (
                    max(0, int(stats.network_avoid_until - time.time()))
                    if stats.is_network_avoided()
                    else 0
                ),
                "cooldown_remaining": int(stats.get_cooldown_remaining()),
                "model_cooldowns": model_cooldowns_dict,
                "unsupported_models": stats.get_active_unsupported_models(),
                "today_models": today_models_data,
                "assigned_models": list(assigned_map.get(account.id, [])),
                "tier_default_limit": resolve_tier_quota_limits(
                    tier_str, None
                ).daily_limit,
                # 保持前端现有组件向下读取容错
                "model_requests": {
                    m: s.requests for m, s in stats.daily_models.items()
                },
                "model_rate_limited": {
                    m: s.rate_limited for m, s in stats.daily_models.items()
                },
                "model_drip_mode": {
                    m: s.drip_mode for m, s in stats.daily_models.items()
                },
            }
        return result

    def _get_eligible_candidates(
        self,
        model: str | None = None,
        required_tiers: tuple[str, ...] | list[str] | None = None,
        active_groups: tuple[str, ...] | list[str] | None = None,
    ) -> list[tuple[AccountMeta, AccountStats]]:
        """过滤可用账号候选（使能开关、登录态、分组、订阅准入、429 冷却）。"""
        accounts = self._store.list_accounts()
        candidates: list[tuple[AccountMeta, AccountStats]] = []

        from aistudio_api.infrastructure.account.cookie_parser import (
            normalize_benefit_tier,
        )

        allowed_tier_keys = (
            {normalize_benefit_tier(t).lower() for t in required_tiers}
            if required_tiers
            else set()
        )
        for account in accounts:
            # 1. 主开关门禁
            if not account.enabled:
                continue
            # 2. 业务分组过滤
            if active_groups and account.group not in active_groups:
                continue
            # 3. 目标模型显式要求订阅过滤 (如 Pro/Ultra 抢切)
            if (
                allowed_tier_keys
                and normalize_benefit_tier(account.tier).lower()
                not in allowed_tier_keys
            ):
                continue
            stats = self._stats.setdefault(
                account.id, AccountStats(account_id=account.id)
            )
            # 4. 登录态与真 429 冷却检查
            if not stats.is_available(model):
                continue

            candidates.append((account, stats))

        # 5. 上游模型能力要求过滤 (如果未传 required_tiers，按模型自身 accessModes 过滤)
        if model and candidates and not required_tiers:
            try:
                from aistudio_api.infrastructure.gateway.model_discovery import (
                    model_discovery,
                )

                tier_matched = [
                    (acc, st)
                    for acc, st in candidates
                    if model_discovery.is_model_allowed_for_tier(
                        model, getattr(acc, "tier", "Free")
                    )
                ]
                if tier_matched:
                    return tier_matched
                if model_discovery.is_paid_model(model):
                    return []
            except Exception:
                pass

        return candidates

    def _score_candidate(
        self,
        account: AccountMeta,
        stats: AccountStats,
        model: str | None,
        current_account_id: str | None,
        *,
        has_under_threshold_alt: bool = True,
        rot_cfg: dict[str, object] | None = None,
    ) -> float:
        """评估候选账号权重，综合考虑配额使用率、订阅层级、错误历史与空闲时间，选择成本最低的可用账号。"""
        from aistudio_api.infrastructure.gateway.model_defaults import (
            resolve_tier_quota_limits,
        )

        limits = resolve_tier_quota_limits(account.tier, model)
        m_stats = stats.get_model_daily(model)
        req_today = m_stats.requests

        # 1. 配额消耗比 (请求次数与 Token 数取最大消耗比，超额不禁用，仅增加成本分)
        req_exhaustion = req_today / max(1, limits.daily_limit)
        tok_exhaustion = (
            (m_stats.total_tokens / limits.daily_token_limit)
            if limits.daily_token_limit and limits.daily_token_limit > 0
            else 0.0
        )
        exhaustion_rate = max(req_exhaustion, tok_exhaustion)
        # 2. 调度配置与加权读取 (严格由 config.yaml 驱动，禁止硬编码与 fallback)
        if rot_cfg is None:
            from aistudio_api.infrastructure.gateway.model_defaults import (
                get_configured_rotator_settings,
            )

            rot_cfg = get_configured_rotator_settings()
        raw_weights = rot_cfg["tier_weights"]
        if not isinstance(raw_weights, dict):
            raise RuntimeError("rotator 配置缺少 tier_weights 配置块")
        tier_clean = (account.tier or "Free").strip()
        matched_weight = None
        for k, v in raw_weights.items():
            if str(k).lower() == tier_clean.lower():
                matched_weight = float(str(v))
                break
        if matched_weight is None:
            matched_weight = float(str(raw_weights.get("Free", 0.0)))
        tier_weight = matched_weight

        strategy = str(rot_cfg.get("strategy") or "sticky").strip().lower()
        bonus_val = float(str(rot_cfg["stickiness_bonus"]))
        stick_threshold = float(str(rot_cfg["stickiness_threshold"]))
        drip_val = float(str(rot_cfg["drip_penalty"]))

        # 3. 黏性奖励：若启用 sticky 策略且当前账号为活跃账号，在未达阈值或全员均已超阈值时给予减分奖励
        keep_sticky = (
            strategy == "sticky"
            and account.id == current_account_id
            and (exhaustion_rate < stick_threshold or not has_under_threshold_alt)
        )
        stickiness_bonus = -bonus_val if keep_sticky else 0.0
        drip_penalty = drip_val if m_stats.drip_mode else 0.0

        # 4. 网络类故障惩罚：刚出过 403/5xx 的账号在规避窗口内让位，但不锁死额度（封顶 300 分）
        network_penalty = min(300.0, stats.network_faults * 60.0) + (
            250.0 if stats.is_network_avoided() else 0.0
        )

        # 5. 错误与空闲时间（当日错误扣分封顶 200 分，避免偶发异常让健康号输给已满额度的号）
        now = time.time()
        idle_minutes = max(0.0, (now - stats.last_used) / 60.0)
        daily_error_penalty = min(200.0, m_stats.errors * 20.0)

        # 6. 付费旗舰模型优先调度正式付费 Pro/Ultra，试用/免费赠送 Pro 自动降权（仅作软惩罚，池里只剩试用号时仍可兜底）
        trial_paid_model_penalty = 0.0
        if model and bool(getattr(account, "is_trial", False)):
            try:
                from aistudio_api.infrastructure.gateway.model_discovery import (
                    model_discovery,
                )

                if model_discovery.is_paid_model(model):
                    trial_paid_model_penalty = 600.0
            except Exception:
                pass

        # 综合成本分：得分越低越优先选派
        return (
            (exhaustion_rate * 1000.0)
            + (tier_weight * 150.0)
            + (req_today * 5.0)
            + (stats.auth_errors * 200.0)
            + daily_error_penalty
            + drip_penalty
            + network_penalty
            + trial_paid_model_penalty
            + stickiness_bonus
            - min(100.0, idle_minutes * 0.5)
        )

    def _is_model_quota_exhausted(
        self,
        account: AccountMeta,
        stats: AccountStats,
        model: str | None,
    ) -> bool:
        """判断账号在目标模型上的当日软配额或滴流态是否已耗尽。"""
        from aistudio_api.infrastructure.gateway.model_defaults import (
            resolve_tier_quota_limits,
        )

        limits = resolve_tier_quota_limits(account.tier, model)
        m_stats = stats.get_model_daily(model)
        if m_stats.drip_mode:
            return True
        if limits.daily_limit > 0 and m_stats.requests >= limits.daily_limit:
            return True
        return bool(
            limits.daily_token_limit
            and limits.daily_token_limit > 0
            and m_stats.total_tokens >= limits.daily_token_limit
        )

    def _experimental_sort_key(
        self,
        account: AccountMeta,
        stats: AccountStats,
        model: str,
        current_account_id: str | None,
        exp_cfg: dict[str, object],
        designated_ids: set[str],
        all_assigned_ids: set[str],
        designated_tiers: set[str],
        order_index: dict[str, int],
    ) -> tuple[int, int, int, int, int, int, int, float]:
        """实验性切号优先级排序键（值越小越优先）：

        1. 指定模型请求：
           - Bucket 0: 指定了该模型且额度未耗尽的账号（支持多号指定同一模型）
           - Bucket 1: 同订阅等级的备用账号（开启 same_tier_failover 时，未指定其他专号的同级号优先）
           - Bucket 2: 其他可用等级账号（优先未指定专号、低等级优先）
           - Bucket 3~5: 软配额已耗尽时的兜底顺序（仍按 指定号 -> 同级号 -> 其他号 兜底，单号/单 Pro 时不会报错）
        2. 未指定模型请求：
           - Bucket 0: 未指定专号且额度未耗尽的账号（开启 prefer_free_for_unassigned 时 Free -> Plus -> Pro -> Ultra，
                       Pro 专属模型因 Free 已被前置过滤，自动优先选中未指定的备用 Pro 如 4pro）
           - Bucket 1: 已指定专号但额度未耗尽的账号（例如仅剩 1pro 或 4pro 已耗尽时的兜底）
           - Bucket 2~3: 软配额已耗尽时的兜底顺序（未指定专号 -> 专号）
        """
        from aistudio_api.infrastructure.account.cookie_parser import (
            normalize_benefit_tier,
        )

        prefer_free = bool(exp_cfg.get("prefer_free_for_unassigned", True))
        same_tier_failover = bool(exp_cfg.get("same_tier_failover", True))

        acc_tier = normalize_benefit_tier(account.tier).lower()
        tier_rank = _TIER_RANK_ORDER.get(acc_tier, 99)
        exhausted = self._is_model_quota_exhausted(account, stats, model)
        is_designated = account.id in designated_ids
        is_specialist = account.id in all_assigned_ids

        if designated_ids:
            if not exhausted:
                if is_designated:
                    bucket = 0
                    sub_rank = 0
                    eff_tier_rank = tier_rank
                elif same_tier_failover and acc_tier in designated_tiers:
                    bucket = 1
                    sub_rank = 0 if not is_specialist else 1
                    eff_tier_rank = tier_rank
                else:
                    bucket = 2
                    sub_rank = 0 if not is_specialist else 1
                    eff_tier_rank = tier_rank if prefer_free else 0
            else:
                if is_designated:
                    bucket = 3
                    sub_rank = 0
                    eff_tier_rank = tier_rank
                elif same_tier_failover and acc_tier in designated_tiers:
                    bucket = 4
                    sub_rank = 0 if not is_specialist else 1
                    eff_tier_rank = tier_rank
                else:
                    bucket = 5
                    sub_rank = 0 if not is_specialist else 1
                    eff_tier_rank = tier_rank if prefer_free else 0
        else:
            if not exhausted:
                bucket = 0 if not is_specialist else 1
            else:
                bucket = 2 if not is_specialist else 3
            sub_rank = 0
            eff_tier_rank = tier_rank if prefer_free else 0

        net_rank = 1 if stats.is_network_avoided() else 0
        trial_rank = 0
        if model and bool(getattr(account, "is_trial", False)):
            try:
                from aistudio_api.infrastructure.gateway.model_discovery import (
                    model_discovery,
                )

                if model_discovery.is_paid_model(model):
                    trial_rank = 1
            except Exception:
                pass
        # 同一优先桶内：当前活跃账号未耗尽且健康时保持粘性，避免反复横跳；否则按账号顺序稳定承接直到用完再切下一个
        stick_rank = (
            0
            if (
                current_account_id
                and account.id == current_account_id
                and not exhausted
                and net_rank == 0
                and trial_rank == 0
            )
            else 1
        )
        ord_rank = order_index.get(account.id, 999999)
        score = self._score_candidate(account, stats, model, current_account_id)
        return (
            bucket,
            sub_rank,
            eff_tier_rank,
            trial_rank,
            net_rank,
            stick_rank,
            ord_rank,
            score,
        )

    async def get_next_account(
        self,
        model: str | None = None,
        current_account_id: str | None = None,
        failed_account_id: str | None = None,
        required_tiers: tuple[str, ...] | list[str] | None = None,
        active_groups: tuple[str, ...] | list[str] | None = None,
        *,
        is_session_expired: bool = False,
    ) -> AccountMeta | None:
        """通过硬性过滤与软配额打分挑选最佳就绪账号。"""
        async with self._lock:
            candidates = self._get_eligible_candidates(
                model=model,
                required_tiers=required_tiers,
                active_groups=active_groups,
            )
            if not candidates:
                return None

            # 过滤失败账号
            valid_candidates = [
                (a, s)
                for a, s in candidates
                if not (failed_account_id and a.id == failed_account_id)
            ]
            # 网络故障规避：仅当池里还有别的健康账号时才让位，单账号场景仍然兜底使用
            if len(valid_candidates) > 1:
                healthy = [
                    (a, s) for a, s in valid_candidates if not s.is_network_avoided()
                ]
                if healthy:
                    valid_candidates = healthy
            if not valid_candidates:
                if is_session_expired:
                    return None
                # 单账号重置刷新场景
                if failed_account_id:
                    for a, _ in candidates:
                        if a.id == failed_account_id:
                            return a
                return candidates[0][0]

            # 实验性智能切号路由（显式开启开关后生效；关闭时完全保持原有打分逻辑）
            exp_cfg = _get_experimental_routing_config()
            if exp_cfg.get("enabled") and model:
                from aistudio_api.infrastructure.account.cookie_parser import (
                    normalize_benefit_tier,
                )

                norm_model = normalize_model_key(model)
                raw_am = exp_cfg.get("account_models")
                account_models: dict[str, list[str]] = (
                    raw_am if isinstance(raw_am, dict) else {}
                )
                all_accounts = self._store.list_accounts()
                enabled_accounts = [acc for acc in all_accounts if acc.enabled]
                enabled_ids = {acc.id for acc in enabled_accounts}
                order_index = {acc.id: idx for idx, acc in enumerate(enabled_accounts)}
                # 未开启账号完全不参与实验性切号，也不计入专号/同级参考
                designated_ids = {
                    aid
                    for aid, mlist in account_models.items()
                    if aid in enabled_ids
                    and isinstance(mlist, list)
                    and norm_model in mlist
                }
                all_assigned_ids = {
                    aid
                    for aid, mlist in account_models.items()
                    if aid in enabled_ids and isinstance(mlist, list) and len(mlist) > 0
                }
                # 从已开启账号表解析指定账号的订阅等级，避免指定号刚触发 429 被过滤后丢失同级切换目标
                designated_tiers = {
                    normalize_benefit_tier(acc.tier).lower()
                    for acc in enabled_accounts
                    if acc.id in designated_ids
                }

                best_account, _ = min(
                    valid_candidates,
                    key=lambda item: self._experimental_sort_key(
                        item[0],
                        item[1],
                        norm_model,
                        current_account_id,
                        exp_cfg,
                        designated_ids,
                        all_assigned_ids,
                        designated_tiers,
                        order_index,
                    ),
                )
            else:
                # O(1) 黏性快路径：当策略为 sticky、无失败账号、且当前活跃账号健康且未达阈值时，优先快速复用
                from aistudio_api.infrastructure.gateway.model_defaults import (
                    get_configured_rotator_settings,
                    resolve_tier_quota_limits,
                )

                rot_cfg = get_configured_rotator_settings()
                stick_threshold = float(str(rot_cfg["stickiness_threshold"]))

                def _ex_rate(acc: AccountMeta, st: AccountStats) -> float:
                    lim = resolve_tier_quota_limits(acc.tier, model)
                    ms = st.get_model_daily(model)
                    r_ex = ms.requests / max(1, lim.daily_limit)
                    t_ex = (
                        (ms.total_tokens / lim.daily_token_limit)
                        if lim.daily_token_limit and lim.daily_token_limit > 0
                        else 0.0
                    )
                    return max(r_ex, t_ex)

                has_under_threshold_alt = any(
                    a.id != current_account_id and _ex_rate(a, s) < stick_threshold
                    for a, s in valid_candidates
                )
                # 多维软打分选优（单次读取 rot_cfg 复用，避免 N 次配置查找）
                best_account, _ = min(
                    valid_candidates,
                    key=lambda item: self._score_candidate(
                        item[0],
                        item[1],
                        model,
                        current_account_id,
                        has_under_threshold_alt=has_under_threshold_alt,
                        rot_cfg=rot_cfg,
                    ),
                )
            if current_account_id and best_account.id != current_account_id:
                logger.debug(
                    "调度选中候选账号: %s -> %s, model=%s, tier=%s",
                    current_account_id,
                    best_account.id,
                    model,
                    best_account.tier,
                )
            return best_account

    def record_success(
        self,
        account_id: str,
        model: str | None = None,
        usage: dict[str, object] | None = None,
    ) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_success(model, usage=usage)
        self._schedule_debounced_save()

    def record_rate_limited(
        self,
        account_id: str,
        model: str | None = None,
        *,
        daily: bool = False,
        quota_info: QuotaErrorInfo | None = None,
    ) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_rate_limited(
            model, daily=daily, quota_info=quota_info
        )
        badge = quota_info.badge_label if quota_info is not None else "429"
        retry_hint = (
            f", retry_after={int(quota_info.retry_after_seconds)}s"
            if quota_info is not None
            and quota_info.retry_after_seconds is not None
            and quota_info.retry_after_seconds > 0
            else ""
        )
        logger.warning(
            "账号 %s 触发 429 限流 [%s]: model=%s%s",
            account_id,
            badge,
            model or "all",
            retry_hint,
        )
        self.save_state()

    def record_error(self, account_id: str, model: str | None = None) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_error(model)
        self._schedule_debounced_save()

    def record_auth_error(
        self,
        account_id: str,
        model: str | None = None,
    ) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_auth_error(model)
        logger.warning(
            "账号 %s 触发 HTTP 403",
            account_id,
        )
        self.save_state()

    def record_network_fault(
        self,
        account_id: str,
        model: str | None = None,
    ) -> None:
        """记录网络类故障（403/5xx/传输中断），不消耗模型额度。"""
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_network_fault(model)
        logger.warning(
            "账号 %s 网络类故障计数=%d (model=%s)，未消耗模型额度",
            account_id,
            self._stats[account_id].network_faults,
            model or "all",
        )
        self.save_state()

    def _find_same_session_siblings(self, account_id: str) -> list[str]:
        """找出与指定账号共享同一浏览器会话（相同 cookie_id 或 SAPISID/SID 锚点）的兄弟账号。"""
        primary = self._store.get_account(account_id)
        if primary is None:
            return []
        primary_cid = (primary.cookie_id or "").strip()
        primary_anchor = ""
        try:
            from aistudio_api.infrastructure.account.cookie_parser import (
                compute_session_anchor,
                load_cookies_from_auth_file,
            )

            p_path = self._store.get_auth_path(account_id)
            if p_path:
                primary_anchor = compute_session_anchor(
                    load_cookies_from_auth_file(p_path)
                )
        except Exception:
            primary_anchor = ""
        if not primary_cid and not primary_anchor:
            return []

        siblings: list[str] = []
        for acc in self._store.list_accounts():
            if acc.id == account_id:
                continue
            acc_cid = (acc.cookie_id or "").strip()
            if primary_cid and acc_cid and acc_cid == primary_cid:
                siblings.append(acc.id)
                continue
            if primary_anchor:
                try:
                    a_path = self._store.get_auth_path(acc.id)
                    if a_path:
                        a_anchor = compute_session_anchor(
                            load_cookies_from_auth_file(a_path)
                        )
                        if a_anchor and a_anchor == primary_anchor:
                            siblings.append(acc.id)
                except Exception:
                    continue
        return siblings

    def record_session_expired(
        self,
        account_id: str,
        model: str | None = None,
        *,
        propagate_siblings: bool = True,
    ) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_session_expired(model)
        logger.error("账号 %s 登录态失效，已隔离", account_id)
        if propagate_siblings:
            sibling_ids = self._find_same_session_siblings(account_id)
            marked_siblings: list[str] = []
            now = time.time()
            primary_until = self._stats[account_id].session_expired_until
            sibling_until = max(now + 1800.0, primary_until)
            for sid in sibling_ids:
                st = self._stats.setdefault(sid, AccountStats(account_id=sid))
                if not st.is_session_expired_active(now):
                    st.session_expired = True
                    st.last_session_expired = now
                    st.session_expired_count = max(1, st.session_expired_count)
                    st.session_expired_until = max(
                        st.session_expired_until, sibling_until
                    )
                    marked_siblings.append(sid)
            if marked_siblings:
                logger.warning(
                    "同浏览器会话兄弟账号一并限时隔离（到期自动重试），避免连环 401 重定向: primary=%s, siblings=%s",
                    account_id,
                    marked_siblings,
                )
        self.save_state()

    def record_model_unsupported(
        self,
        account_id: str,
        model: str,
        reason: str = "",
        *,
        duration_seconds: float | None = None,
    ) -> None:
        """记录指定账号暂不支持指定模型（精准隔离该模型，不影响该号其他模型）。"""
        if not account_id or not model:
            return
        stats = self._stats.setdefault(account_id, AccountStats(account_id=account_id))
        until = stats.record_model_unsupported(
            model, reason, duration_seconds=duration_seconds
        )
        rem_hours = max(0.1, (until - time.time()) / 3600.0)
        logger.warning(
            "账号 %s 已自动标记暂不支持模型 %s（隔离约 %.1f 小时，其他模型不受影响；原因：%s）",
            account_id,
            normalize_model_key(model),
            rem_hours,
            reason or "模型权益/权限不足",
        )
        self.save_state()

    def clear_cooldown(
        self,
        account_id: str,
        model: str | None = None,
        *,
        reset_network: bool = False,
        preserve_drip: bool = False,
    ) -> None:
        """清除指定账号的 429 锁定。"""
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].clear_cooldown(
            model, reset_network=reset_network, preserve_drip=preserve_drip
        )
        if not preserve_drip:
            logger.info("清除账号冷却: account=%s, model=%s", account_id, model)
        self.save_state()

    def clear_all_cooldowns(self, *, reset_network: bool = False) -> None:
        """清除全部账号的所有模型 429 锁定。"""
        for stats in self._stats.values():
            stats.clear_cooldown(reset_network=reset_network)
        logger.info("已清除全部账号冷却状态")
        self.save_state()

    def add_account(self, account_id: str) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self.save_state()

    def remove_account(self, account_id: str) -> None:
        self._stats.pop(account_id, None)
        self.save_state()

    def cleanup_ghost_accounts(self) -> list[str]:
        """清理已从 AccountStore 中删除但仍残留在 rotator_state 中的幽灵账号。"""
        existing_ids = {a.id for a in self._store.list_accounts()}
        ghost_ids = [
            acc_id for acc_id in list(self._stats.keys()) if acc_id not in existing_ids
        ]
        for gid in ghost_ids:
            self._stats.pop(gid, None)
        if ghost_ids:
            logger.info(
                "清理已删除账号残留状态: count=%d, ids=%s", len(ghost_ids), ghost_ids
            )
            self.save_state()
        return ghost_ids


_rotator: AccountRotator | None = None


def init_rotator(account_store: AccountStore) -> AccountRotator:
    global _rotator
    _rotator = AccountRotator(account_store)
    return _rotator
