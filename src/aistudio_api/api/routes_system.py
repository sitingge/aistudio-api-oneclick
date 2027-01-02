"""System and metadata routes."""

from __future__ import annotations

import contextlib
import re
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from aistudio_api.api.dependencies import (
    get_runtime_state,
    require_local_extension,
)
from aistudio_api.api.response_models import (
    HealthResponse,
    ModelStatsResponse,
    StatsResponse,
    StatsTotalsResponse,
)
from aistudio_api.infrastructure.gateway.model_defaults import (
    _resolve_config_path,
    describe_yaml_error,
    invalidate_config_cache,
)
from aistudio_api.infrastructure.utils.activity_log import mask_api_key
from aistudio_api.infrastructure.utils.common import atomic_write_text, redact_proxy_url
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("routes.system")

if TYPE_CHECKING:
    from aistudio_api.api.state import RuntimeState

public_router = APIRouter()
protected_router = APIRouter()
_BACKGROUND_TASKS: set[object] = set()
_RESTART_LOCK = threading.Lock()
_restart_scheduled: bool = False

_MAX_CONFIG_YAML_BYTES = 1 * 1024 * 1024
_MAX_YAML_ALIAS_EXPANSIONS = 32
_MAX_YAML_WALK_NODES = 50_000
_MAX_YAML_WALK_DEPTH = 32
_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_SAFE_PROFILE_DIR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._@+\-]{0,127}$")


def _safe_load_bounded_yaml(yaml_content: str) -> Any:
    """安全解析 config.yaml：限制体积 <= 1 MiB、别名展开次数与展开后节点总量（防 Billion Laughs）。"""
    if len(yaml_content.encode("utf-8")) > _MAX_CONFIG_YAML_BYTES:
        raise HTTPException(400, detail="YAML 配置内容超过 1 MiB 安全大小上限，已拒绝")

    class _BoundedSafeLoader(yaml.SafeLoader):
        def __init__(self, stream: Any) -> None:
            super().__init__(stream)
            self._alias_count = 0

        def compose_node(self, parent: Any, index: Any) -> Any:
            if self.check_event(yaml.AliasEvent):
                self._alias_count += 1
                if self._alias_count > _MAX_YAML_ALIAS_EXPANSIONS:
                    raise yaml.YAMLError("YAML 别名展开次数超过安全上限")
            return super().compose_node(parent, index)

    try:
        parsed = yaml.load(yaml_content, Loader=_BoundedSafeLoader)
    except yaml.YAMLError as e:
        raise HTTPException(
            400, detail=f"YAML 语法或安全校验失败: {describe_yaml_error(e)}"
        ) from e

    # 不做对象去重地遍历展开后结构，防嵌套别名放大（如 &a [x,x], &b [*a,*a]...）
    visited = 0
    stack: list[tuple[Any, int]] = [(parsed, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > _MAX_YAML_WALK_DEPTH:
            raise HTTPException(400, detail="YAML 嵌套层级超过安全上限")
        visited += 1
        if visited > _MAX_YAML_WALK_NODES:
            raise HTTPException(
                400, detail="YAML 展开节点总数超过安全上限（疑似别名炸弹）"
            )
        if isinstance(node, dict):
            for k, v in node.items():
                stack.append((k, depth + 1))
                stack.append((v, depth + 1))
        elif isinstance(node, list):
            for item in node:
                stack.append((item, depth + 1))
    return parsed


def _check_duplicate_api_keys_in_parsed(parsed: dict[str, Any]) -> None:
    """校验 api_keys 中不允许出现重复密钥，避免鉴权集合与策略匹配分裂。"""
    raw_keys = parsed.get("api_keys")
    seen: set[str] = set()
    extracted: list[str] = []
    if isinstance(raw_keys, list):
        for item in raw_keys:
            if isinstance(item, str) and item.strip():
                extracted.append(item.strip())
            elif isinstance(item, dict):
                kv = str(item.get("key") or "").strip()
                if kv:
                    extracted.append(kv)
    elif isinstance(raw_keys, str):
        for line in raw_keys.splitlines():
            for part in line.split(","):
                if part.strip():
                    extracted.append(part.strip())
    for k in extracted:
        if k in seen:
            raise HTTPException(
                400,
                detail="配置校验失败: api_keys 中存在重复的 API Key，请去重后再保存",
            )
        seen.add(k)


def _validate_profile_dir_param(
    profile_dir: str | None, *, browser_hint: str | None = None
) -> str | None:
    """显式校验 profile_dir 必须为合法单段目录名且命中已发现的浏览器配置列表，非法返回 400。"""
    if profile_dir is None:
        return None
    cleaned = str(profile_dir).strip()
    if not cleaned:
        return None
    if (
        "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or "\x00" in cleaned
        or cleaned.startswith("-")
        or not _SAFE_PROFILE_DIR_RE.fullmatch(cleaned)
    ):
        raise HTTPException(
            400,
            detail="非法的 profile_dir 参数：仅允许安全的单段配置目录名",
        )
    from aistudio_api.infrastructure.browser import extension_bridge

    discovered = extension_bridge.discover_extension_profiles()
    known_dirs: set[str] = set()
    for p in discovered:
        if not isinstance(p, dict):
            continue
        if browser_hint:
            p_browser = str(p.get("browser") or "").strip().lower()
            if p_browser and p_browser != browser_hint.strip().lower():
                continue
        pdir = str(p.get("profile_dir") or "").strip()
        if pdir:
            known_dirs.add(pdir)
    if cleaned not in known_dirs:
        raise HTTPException(
            400,
            detail="未知或未授权的浏览器配置目录 profile_dir，请先刷新已发现浏览器列表",
        )
    return cleaned


def health_response() -> HealthResponse:
    return HealthResponse(status="ok")


def stats_response() -> StatsResponse:
    from aistudio_api.api.response_models import AccountBreakdownItem
    from aistudio_api.api.state import runtime_state
    from aistudio_api.infrastructure.gateway.model_defaults import (
        resolve_tier_quota_limits,
    )

    stats = dict(runtime_state.model_stats)
    rotator = runtime_state.rotator
    account_svc = runtime_state.account_service
    accounts_list = account_svc.list_accounts() if account_svc else []

    totals = StatsTotalsResponse(
        requests=sum(s.requests for s in stats.values()),
        success=sum(s.success for s in stats.values()),
        rate_limited=sum(s.rate_limited for s in stats.values()),
        errors=sum(s.errors for s in stats.values()),
        prompt_tokens=sum(s.prompt_tokens for s in stats.values()),
        completion_tokens=sum(s.completion_tokens for s in stats.values()),
        reasoning_tokens=sum(s.reasoning_tokens for s in stats.values()),
        cached_tokens=sum(s.cached_tokens for s in stats.values()),
        total_tokens=sum(s.total_tokens for s in stats.values()),
    )

    models = {}
    for name, s in stats.items():
        clean_m = name.removeprefix("models/").lower()
        breakdown: list[AccountBreakdownItem] = []

        if rotator:
            from aistudio_api.application.account_rotator import get_pacific_date_key

            current_la = get_pacific_date_key()
            for acc in accounts_list:
                st = rotator.get_account_stats(acc.id)
                if st:
                    st._check_date_reset(current_la)
                    if clean_m in st.daily_models:
                        m_daily = st.daily_models[clean_m]
                        limits = resolve_tier_quota_limits(acc.tier, clean_m)
                        quota = limits.daily_limit
                        token_quota = limits.daily_token_limit
                        req_pct = round((m_daily.requests / max(1, quota)) * 100, 1)
                        tok_pct = (
                            round((m_daily.total_tokens / token_quota) * 100, 1)
                            if token_quota and token_quota > 0
                            else 0.0
                        )
                        used_pct = max(req_pct, tok_pct)
                        cd_rem = (
                            max(0, int(m_daily.cooldown_until - time.time()))
                            if m_daily.cooldown_until > time.time()
                            else 0
                        )
                        breakdown.append(
                            AccountBreakdownItem(
                                account_id=acc.id,
                                name=acc.name,
                                auth_user=acc.auth_user,
                                email=acc.email,
                                tier=acc.tier,
                                group=acc.group,
                                enabled=acc.enabled,
                                today_requests=m_daily.requests,
                                today_success=m_daily.success,
                                today_rate_limited=m_daily.rate_limited,
                                today_tokens=m_daily.total_tokens,
                                today_reasoning_tokens=m_daily.reasoning_tokens,
                                configured_quota=quota,
                                configured_token_quota=token_quota,
                                quota_used_percent=used_pct,
                                token_quota_used_percent=tok_pct,
                                is_available=acc.enabled
                                and cd_rem == 0
                                and not st.is_session_expired_active(),
                                cooldown_remaining=cd_rem,
                            )
                        )

        models[name] = ModelStatsResponse(
            requests=s.requests,
            success=s.success,
            rate_limited=s.rate_limited,
            errors=s.errors,
            prompt_tokens=s.prompt_tokens,
            completion_tokens=s.completion_tokens,
            reasoning_tokens=s.reasoning_tokens,
            cached_tokens=s.cached_tokens,
            total_tokens=s.total_tokens,
            finish_reasons=dict(s.finish_reasons),
            last_used=s.last_used,
            account_breakdown=breakdown,
        )
    return StatsResponse(models=models, totals=totals)


@public_router.get("/health", response_model=HealthResponse)
async def health():
    return health_response()


@protected_router.get("/stats", response_model=StatsResponse)
async def stats():
    return stats_response()


# ========== 调度与配额管理 API ==========


class ClearCooldownRequest(BaseModel):
    account_id: str | None = None
    model: str | None = None


@protected_router.get("/rotation")
async def get_rotation_status(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """获取账号黏性调度与配额状态。"""
    rotator = runtime_state.rotator
    if rotator is None:
        return {
            "enabled": False,
            "mode": "sticky",
            "message": "调度器未初始化",
            "accounts": {},
        }

    return {
        "enabled": True,
        "mode": "sticky",
        "accounts": rotator.get_all_stats(),
    }


@protected_router.post("/rotation/clear-cooldown")
async def clear_cooldown(
    req: ClearCooldownRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """清除指定账号或全局的 429 锁定状态。"""
    rotator = runtime_state.rotator
    if rotator is None:
        raise HTTPException(503, detail="调度器未初始化")

    from aistudio_api.application.session_recovery import clear_recovery_throttle

    if req.account_id:
        rotator.clear_cooldown(req.account_id, model=req.model, reset_network=True)
        acc_meta = (
            runtime_state.account_service.get_account(req.account_id)
            if runtime_state.account_service is not None
            else None
        )
        clear_recovery_throttle(
            account_id=req.account_id,
            cookie_id=getattr(acc_meta, "cookie_id", None) if acc_meta else None,
        )
    else:
        rotator.clear_all_cooldowns(reset_network=True)
        clear_recovery_throttle()
    logger.info(
        "已清除冷却状态: 账号=%s, 模型=%s",
        req.account_id or "全部",
        req.model or "全部",
    )

    return {"ok": True, "accounts": rotator.get_all_stats()}


@protected_router.post("/rotation/cleanup-ghosts")
async def cleanup_ghosts(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """主动对齐并彻底清除已删除账号在调度器中残留的幽灵状态。"""
    rotator = runtime_state.rotator
    if rotator is None:
        raise HTTPException(503, detail="调度器未初始化")

    cleaned_ids = rotator.cleanup_ghost_accounts()
    return {
        "ok": True,
        "cleaned_count": len(cleaned_ids),
        "cleaned_ids": cleaned_ids,
        "accounts": rotator.get_all_stats(),
    }


@protected_router.get("/rotation/accounts")
async def get_rotation_accounts(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, dict[str, object]]:
    """获取所有账号的调度与配额统计。"""
    rotator = runtime_state.rotator
    if rotator is None:
        raise HTTPException(503, detail="调度器未初始化")

    return rotator.get_all_stats()


@protected_router.post("/rotation/next")
async def force_next_account(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """强制切换到下一个可用账号（持 _switch_lock 互斥）。"""
    from aistudio_api.application.account_orchestrator import activate_account_locked

    rotator = runtime_state.rotator
    if rotator is None:
        raise HTTPException(503, detail="调度器未初始化")

    next_account = await rotator.get_next_account()
    if next_account is None:
        raise HTTPException(404, detail="没有可用的账号")

    account_service = runtime_state.account_service
    client = runtime_state.client

    if account_service is None or client is None or client.session is None:
        raise HTTPException(503, detail="服务未就绪")

    try:
        result = await activate_account_locked(
            next_account.id,
            account_svc=account_service,
            session=client.session,
            require_enabled=True,
        )
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc

    if result is None:
        raise HTTPException(500, detail="切换失败")

    logger.info("手动切换至下一账号: id=%s, name=%s", result.id, result.name)
    return {
        "ok": True,
        "account": {
            "id": result.id,
            "name": result.name,
            "email": result.email,
        },
    }


# ========== 系统与模型配置 API ==========


class ConfigYamlUpdateRequest(BaseModel):
    yaml_content: str
    expected_hash: str | None = None
    base_yaml: str | None = None


@protected_router.get("/config")
async def get_system_config() -> dict[str, object]:
    """获取系统运行配置与 config.yaml 内容。"""
    import hashlib

    from aistudio_api.config import get_proxy_status, settings
    from aistudio_api.infrastructure.utils.logger import (
        get_dump_dir,
        get_log_level,
        is_debug_env_active,
        is_dump_requests_enabled,
        is_dump_to_file_enabled,
    )

    config_yaml_path = _resolve_config_path(None)
    yaml_content = ""
    if config_yaml_path.exists():
        with contextlib.suppress(Exception):
            yaml_content = config_yaml_path.read_text(encoding="utf-8")
    yaml_hash = hashlib.sha256(yaml_content.encode("utf-8")).hexdigest()
    yaml_valid = True
    yaml_error: str | None = None
    if yaml_content.strip():
        try:
            _parsed_check = yaml.safe_load(yaml_content)
            if _parsed_check is not None and not isinstance(_parsed_check, dict):
                yaml_valid = False
                yaml_error = (
                    f"YAML 顶层必须是字典结构（当前为 {type(_parsed_check).__name__}）"
                )
        except yaml.YAMLError as exc:
            yaml_valid = False
            yaml_error = describe_yaml_error(exc)
    from aistudio_api.application.admin_access import get_web_auth_source
    from aistudio_api.infrastructure.waa.daemon import (
        get_signer_process,
        is_signer_binary_ready,
    )

    signer_proc = get_signer_process()
    proxy = get_proxy_status()
    safe_proxy_url = redact_proxy_url(str(proxy["url"])) if proxy.get("url") else None
    safe_proxy = {**proxy, "url": safe_proxy_url}
    return {
        "port": settings.port,
        "signer_mode": "local_ipc",
        "signer_ready": is_signer_binary_ready(),
        "signer_running": signer_proc.is_running,
        "proxy_configured": bool(safe_proxy["configured"]),
        "proxy_url": safe_proxy_url,
        "proxy_source": safe_proxy["source"],
        "proxy_source_label": safe_proxy["source_label"],
        "proxy": safe_proxy,
        "auth_enabled": settings.auth_enabled,
        "auth_source": get_web_auth_source(),
        "yaml_content": yaml_content,
        "yaml_hash": yaml_hash,
        "yaml_valid": yaml_valid,
        "yaml_error": yaml_error,
        "log_level": get_log_level(),
        "dump_requests": is_dump_requests_enabled(),
        "debug_env_active": is_debug_env_active(),
        "dump_to_file": is_dump_to_file_enabled(),
        "dump_dir": str(get_dump_dir()),
    }


class ProxyModeRequest(BaseModel):
    mode: Literal["direct", "auto"]


@protected_router.get("/config/proxy")
async def get_proxy_config() -> dict[str, object]:
    """返回当前生效的上游代理、来源与强直连状态。"""
    from aistudio_api.config import get_proxy_status

    return get_proxy_status()


@protected_router.put("/config/proxy")
async def update_proxy_mode(req: ProxyModeRequest) -> dict[str, object]:
    """切换运行时上游代理模式：强制直连或恢复环境变量/系统代理自动检测。"""
    from aistudio_api.config import set_proxy_mode

    result = set_proxy_mode(req.mode)
    safe_url = redact_proxy_url(str(result["url"])) if result.get("url") else None
    result["url"] = safe_url
    logger.info(
        "代理模式已更新: mode=%s, url=%s, source=%s",
        req.mode,
        safe_url or "直连/TUN",
        result.get("source"),
    )
    return result


@protected_router.get("/config/defaults")
async def get_system_config_defaults() -> dict[str, object]:
    """获取系统内置推荐默认配置（订阅额度、付费准入规则、调度策略、模型规则）。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_default_config_sections,
    )

    return get_default_config_sections()


@protected_router.put("/config/yaml")
async def update_config_yaml(req: ConfigYamlUpdateRequest) -> dict[str, object]:
    """更新 config.yaml 文件内容并热重载默认配置。"""
    import hashlib

    from aistudio_api.infrastructure.gateway.model_defaults import (
        CONFIG_FILE_LOCK,
        validate_config_sections,
    )
    from aistudio_api.infrastructure.utils.logger import validate_safe_dump_dir

    parsed = _safe_load_bounded_yaml(req.yaml_content)
    if parsed is not None and not isinstance(parsed, dict):
        raise HTTPException(400, detail="YAML 顶层必须为字典结构")
    if isinstance(parsed, dict):
        _check_duplicate_api_keys_in_parsed(parsed)
        try:
            validate_config_sections(parsed)
        except ValueError as e:
            raise HTTPException(400, detail=f"配置校验失败: {e}") from e
        raw_logging_pre = (
            parsed["logging"] if isinstance(parsed.get("logging"), dict) else {}
        )
        raw_dump_dir_pre = raw_logging_pre.get("dump_dir")
        if raw_dump_dir_pre is not None and str(raw_dump_dir_pre).strip():
            try:
                validate_safe_dump_dir(str(raw_dump_dir_pre).strip())
            except ValueError as e:
                raise HTTPException(400, detail=str(e)) from e
    config_yaml_path = _resolve_config_path(None)
    with CONFIG_FILE_LOCK:
        current_disk_text = ""
        if config_yaml_path.exists():
            with contextlib.suppress(Exception):
                current_disk_text = config_yaml_path.read_text(encoding="utf-8")

        # 防误清空保护：原磁盘文件非空但已损坏时，禁止用空对象 {} 静默覆写清空整份配置
        if current_disk_text.strip() and (parsed is None or parsed == {}):
            disk_broken = False
            try:
                disk_parsed = yaml.safe_load(current_disk_text)
                if disk_parsed is not None and not isinstance(disk_parsed, dict):
                    disk_broken = True
            except yaml.YAMLError:
                disk_broken = True
            if disk_broken:
                raise HTTPException(
                    400,
                    detail="检测到磁盘上的 config.yaml 存在语法错误，已拦截空配置覆盖。请切换到「YAML 源码」修复错误后再保存。",
                )

        # 乐观锁防并发覆盖：若调用方传入 expected_hash 或 base_yaml，校验磁盘文件是否已被其他操作（如新建 API Key）更新
        if req.expected_hash is not None or req.base_yaml is not None:
            current_disk_hash = hashlib.sha256(
                current_disk_text.encode("utf-8")
            ).hexdigest()
            expected_hash = (
                req.expected_hash.strip()
                if isinstance(req.expected_hash, str) and req.expected_hash.strip()
                else (
                    hashlib.sha256(req.base_yaml.encode("utf-8")).hexdigest()
                    if req.base_yaml is not None
                    else None
                )
            )
            if expected_hash and expected_hash != current_disk_hash:
                raise HTTPException(
                    409,
                    detail="配置文件在您打开后已被其他操作更新（例如新建/修改了 API Key 或开关），请先刷新最新配置再保存。",
                )
        try:
            atomic_write_text(config_yaml_path, req.yaml_content, mode=0o600)
            invalidate_config_cache()
        except Exception as e:
            raise HTTPException(500, detail=f"写入配置文件失败: {e}") from e

    if isinstance(parsed, dict):
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_logging_settings,
        )
        from aistudio_api.infrastructure.utils.logger import (
            set_dump_dir,
            set_dump_requests,
            set_dump_to_file,
            set_log_level,
        )

        log_cfg = get_configured_logging_settings()
        raw_logging = (
            parsed["logging"] if isinstance(parsed.get("logging"), dict) else {}
        )
        set_log_level(str(log_cfg.get("level", "INFO")))
        set_dump_requests(
            bool(raw_logging["dump_requests"])
            if "dump_requests" in raw_logging
            else None
        )
        set_dump_to_file(
            bool(raw_logging["dump_to_file"]) if "dump_to_file" in raw_logging else None
        )
        raw_dump_dir = raw_logging.get("dump_dir")
        clean_dump_dir = (
            str(raw_dump_dir).strip() or None if raw_dump_dir is not None else None
        )
        try:
            set_dump_dir(clean_dump_dir)
        except ValueError as e:
            raise HTTPException(400, detail=str(e)) from e
    logger.info("已更新并重载 config.yaml")
    return {
        "ok": True,
        "message": "配置已保存并重载",
        "yaml_hash": hashlib.sha256(req.yaml_content.encode("utf-8")).hexdigest(),
    }


class LoggingConfigRequest(BaseModel):
    level: str | None = None
    dump_requests: bool | None = None
    dump_to_file: bool | None = None
    dump_dir: str | None = None


@protected_router.put("/config/logging")
async def update_logging_config(req: LoggingConfigRequest) -> dict[str, object]:
    """先完整校验并原子写盘，再更新内存日志状态，防止写盘失败导致内存与磁盘配置失步。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        update_configured_logging_settings,
    )
    from aistudio_api.infrastructure.utils.logger import (
        get_dump_dir,
        get_log_level,
        is_debug_env_active,
        is_dump_requests_enabled,
        is_dump_to_file_enabled,
        set_dump_dir,
        set_dump_requests,
        set_dump_to_file,
        set_log_level,
        validate_safe_dump_dir,
    )

    clean_level: str | None = None
    if req.level is not None:
        clean_level = str(req.level).strip().upper()
        if clean_level not in _VALID_LOG_LEVELS:
            raise HTTPException(
                400,
                detail=f"无效的日志级别: {req.level}（仅支持 DEBUG/INFO/WARNING/ERROR/CRITICAL）",
            )

    clean_dump_dir: str | None = None
    if req.dump_dir is not None:
        stripped = req.dump_dir.strip()
        if stripped:
            try:
                clean_dump_dir = str(validate_safe_dump_dir(stripped))
            except ValueError as e:
                raise HTTPException(400, detail=str(e)) from e
        else:
            clean_dump_dir = ""

    # 先完成磁盘校验与持久化，失败时绝不污染运行态内存开关
    try:
        update_configured_logging_settings(
            level=clean_level,
            dump_requests=req.dump_requests,
            dump_to_file=req.dump_to_file,
            dump_dir=clean_dump_dir,
        )
    except ValueError as e:
        raise HTTPException(400, detail=str(e)) from e

    if clean_level is not None:
        set_log_level(clean_level)
    if req.dump_requests is not None:
        set_dump_requests(req.dump_requests)
    if req.dump_to_file is not None:
        set_dump_to_file(req.dump_to_file)
    if req.dump_dir is not None:
        set_dump_dir(clean_dump_dir or None)

    logger.info(
        "日志配置已更新: 级别=%s, 请求转储=%s, 文件转储=%s, 目录=%s",
        get_log_level(),
        is_dump_requests_enabled(),
        is_dump_to_file_enabled(),
        get_dump_dir(),
    )
    return {
        "ok": True,
        "log_level": get_log_level(),
        "dump_requests": is_dump_requests_enabled(),
        "debug_env_active": is_debug_env_active(),
        "dump_to_file": is_dump_to_file_enabled(),
        "dump_dir": str(get_dump_dir()),
    }


# ========== API Key 备注、权限限额与密钥管理 ==========


class ApiKeyModelLimitConfig(BaseModel):
    rpm_limit: int = Field(default=0, ge=0)
    daily_limit: int = Field(default=0, ge=0)
    total_limit: int = Field(default=0, ge=0)


class ApiKeyModelUsage(BaseModel):
    total: int = 0
    today: int = 0
    rpm_current: int = 0


class ApiKeyUsageSummary(BaseModel):
    date_key: str = ""
    total_requests: int = 0
    today_requests: int = 0
    rpm_current: int = 0
    models: dict[str, ApiKeyModelUsage] = Field(default_factory=dict)


class ApiKeyItemModel(BaseModel):
    name: str = "API Key"
    key: str = ""
    created_at: str | None = None
    created_by_ip: str | None = None
    expires_at: str | None = None
    enabled: bool = True
    allowed_models: list[str] = Field(default_factory=list)
    rpm_limit: int = 0
    daily_limit: int = 0
    total_limit: int = 0
    model_limits: dict[str, ApiKeyModelLimitConfig] = Field(default_factory=dict)
    usage: ApiKeyUsageSummary | None = None


class CreateApiKeyRequest(BaseModel):
    name: str = "API Key"
    key: str | None = None
    template_id: str | None = None
    enabled: bool | None = None
    allowed_models: list[str] | None = None
    rpm_limit: int | None = Field(default=None, ge=0)
    daily_limit: int | None = Field(default=None, ge=0)
    total_limit: int | None = Field(default=None, ge=0)
    model_limits: dict[str, ApiKeyModelLimitConfig] | None = None
    expires_at: str | None = None
    expires_in_minutes: int | None = Field(default=None, ge=0, le=52560000)
    expires_in_hours: int | None = Field(default=None, ge=0, le=876000)
    expires_in_days: int | None = Field(default=None, ge=0, le=36500)
    never_expire: bool = False


class UpdateApiKeyRequest(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    allowed_models: list[str] | None = None
    rpm_limit: int | None = Field(default=None, ge=0)
    daily_limit: int | None = Field(default=None, ge=0)
    total_limit: int | None = Field(default=None, ge=0)
    model_limits: dict[str, ApiKeyModelLimitConfig] | None = None
    expires_at: str | None = None
    expires_in_minutes: int | None = Field(default=None, ge=0, le=52560000)
    expires_in_hours: int | None = Field(default=None, ge=0, le=876000)
    expires_in_days: int | None = Field(default=None, ge=0, le=36500)
    clear_expires_at: bool = False


class ApiKeyTemplateModel(BaseModel):
    id: str
    name: str
    description: str = ""
    key_name_prefix: str = "API Key"
    enabled: bool = True
    allowed_models: list[str] = Field(default_factory=list)
    rpm_limit: int = 0
    daily_limit: int = 0
    total_limit: int = 0
    model_limits: dict[str, ApiKeyModelLimitConfig] = Field(default_factory=dict)
    default_expire_value: int = 0
    default_expire_unit: str = "none"
    created_at: str | None = None
    updated_at: str | None = None


class CreateApiKeyTemplateRequest(BaseModel):
    name: str
    description: str = ""
    key_name_prefix: str = ""
    enabled: bool = True
    allowed_models: list[str] = Field(default_factory=list)
    rpm_limit: int = Field(default=0, ge=0)
    daily_limit: int = Field(default=0, ge=0)
    total_limit: int = Field(default=0, ge=0)
    model_limits: dict[str, ApiKeyModelLimitConfig] = Field(default_factory=dict)
    default_expire_value: int = Field(default=0, ge=0, le=52560000)
    default_expire_unit: str = "none"


class UpdateApiKeyTemplateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    key_name_prefix: str | None = None
    enabled: bool | None = None
    allowed_models: list[str] | None = None
    rpm_limit: int | None = Field(default=None, ge=0)
    daily_limit: int | None = Field(default=None, ge=0)
    total_limit: int | None = Field(default=None, ge=0)
    model_limits: dict[str, ApiKeyModelLimitConfig] | None = None
    default_expire_value: int | None = Field(default=None, ge=0, le=52560000)
    default_expire_unit: str | None = None


class BatchCreateApiKeysRequest(BaseModel):
    count: int = Field(default=5, ge=1, le=200)
    template_id: str | None = None
    name_prefix: str | None = None
    key_prefix: str = "sk-aistudio-"
    enabled: bool | None = None
    allowed_models: list[str] | None = None
    rpm_limit: int | None = Field(default=None, ge=0)
    daily_limit: int | None = Field(default=None, ge=0)
    total_limit: int | None = Field(default=None, ge=0)
    model_limits: dict[str, ApiKeyModelLimitConfig] | None = None
    expires_at: str | None = None
    expires_in_minutes: int | None = Field(default=None, ge=0, le=52560000)
    expires_in_hours: int | None = Field(default=None, ge=0, le=876000)
    expires_in_days: int | None = Field(default=None, ge=0, le=36500)
    never_expire: bool = False


class BatchCreateApiKeysResponse(BaseModel):
    ok: bool = True
    count: int
    items: list[ApiKeyItemModel]


class BatchDeleteApiKeysRequest(BaseModel):
    keys: list[str] = Field(default_factory=list)


class ResetApiKeyUsageRequest(BaseModel):
    key: str
    model_id: str | None = None


def _build_api_key_item_model(record: dict[str, Any]) -> ApiKeyItemModel:
    from aistudio_api.application.api_key_policy import api_key_usage_store

    key_val = str(record.get("key") or "")
    raw_ml = record.get("model_limits")
    ml_models: dict[str, ApiKeyModelLimitConfig] = {}
    if isinstance(raw_ml, dict):
        for m_id, m_cfg in raw_ml.items():
            if isinstance(m_cfg, dict):
                ml_models[str(m_id)] = ApiKeyModelLimitConfig(
                    rpm_limit=int(m_cfg.get("rpm_limit") or 0),
                    daily_limit=int(m_cfg.get("daily_limit") or 0),
                    total_limit=int(m_cfg.get("total_limit") or 0),
                )
    snap = api_key_usage_store.get_usage_snapshot(key_val) if key_val else None
    usage_model = (
        ApiKeyUsageSummary(
            date_key=str(snap.get("date_key") or ""),
            total_requests=int(snap.get("total_requests") or 0),
            today_requests=int(snap.get("today_requests") or 0),
            rpm_current=int(snap.get("rpm_current") or 0),
            models={
                str(mid): ApiKeyModelUsage(
                    total=int(mu.get("total") or 0),
                    today=int(mu.get("today") or 0),
                    rpm_current=int(mu.get("rpm_current") or 0),
                )
                for mid, mu in (snap.get("models") or {}).items()
                if isinstance(mu, dict)
            },
        )
        if snap is not None
        else None
    )
    return ApiKeyItemModel(
        name=str(record.get("name") or "API Key"),
        key=key_val,
        created_at=str(record.get("created_at") or "") or None,
        created_by_ip=str(record.get("created_by_ip") or "") or None,
        expires_at=str(record.get("expires_at") or "") or None,
        enabled=bool(record.get("enabled", True)),
        allowed_models=list(record.get("allowed_models") or []),
        rpm_limit=int(record.get("rpm_limit") or 0),
        daily_limit=int(record.get("daily_limit") or 0),
        total_limit=int(record.get("total_limit") or 0),
        model_limits=ml_models,
        usage=usage_model,
    )


def _build_api_key_template_model(tpl: dict[str, Any]) -> ApiKeyTemplateModel:
    raw_ml = tpl.get("model_limits")
    ml_models: dict[str, ApiKeyModelLimitConfig] = {}
    if isinstance(raw_ml, dict):
        for m_id, m_cfg in raw_ml.items():
            if isinstance(m_cfg, dict):
                ml_models[str(m_id)] = ApiKeyModelLimitConfig(
                    rpm_limit=int(m_cfg.get("rpm_limit") or 0),
                    daily_limit=int(m_cfg.get("daily_limit") or 0),
                    total_limit=int(m_cfg.get("total_limit") or 0),
                )
    return ApiKeyTemplateModel(
        id=str(tpl.get("id") or ""),
        name=str(tpl.get("name") or "未命名模板"),
        description=str(tpl.get("description") or ""),
        key_name_prefix=str(tpl.get("key_name_prefix") or tpl.get("name") or "API Key"),
        enabled=bool(tpl.get("enabled", True)),
        allowed_models=list(tpl.get("allowed_models") or []),
        rpm_limit=int(tpl.get("rpm_limit") or 0),
        daily_limit=int(tpl.get("daily_limit") or 0),
        total_limit=int(tpl.get("total_limit") or 0),
        model_limits=ml_models,
        default_expire_value=int(tpl.get("default_expire_value") or 0),
        default_expire_unit=str(tpl.get("default_expire_unit") or "none"),
        created_at=str(tpl.get("created_at") or "") or None,
        updated_at=str(tpl.get("updated_at") or "") or None,
    )


def _load_normalized_api_keys_from_yaml(
    parsed: dict[str, Any],
) -> list[dict[str, Any]]:
    from aistudio_api.application.api_key_policy import normalize_api_key_record

    raw_keys = parsed.get("api_keys")
    records: list[dict[str, Any]] = []
    if isinstance(raw_keys, list):
        for item in raw_keys:
            norm = normalize_api_key_record(item)
            if norm is not None:
                records.append(norm)
    elif isinstance(raw_keys, str):
        for line in raw_keys.splitlines():
            for part in line.split(","):
                norm = normalize_api_key_record(part)
                if norm is not None:
                    records.append(norm)
    return records


def _load_normalized_api_key_templates_from_yaml(
    parsed: dict[str, Any],
) -> list[dict[str, Any]]:
    from aistudio_api.application.api_key_policy import normalize_api_key_template

    raw_tpls = parsed.get("api_key_templates")
    templates: list[dict[str, Any]] = []
    if isinstance(raw_tpls, list):
        for item in raw_tpls:
            norm = normalize_api_key_template(item)
            if norm is not None:
                templates.append(norm)
    return templates


def _resolve_requested_expires_at(
    *,
    expires_at: str | None,
    expires_in_minutes: int | None,
    expires_in_hours: int | None,
    expires_in_days: int | None,
    never_expire: bool,
    template: dict[str, Any] | None = None,
) -> str | None:
    from aistudio_api.application.api_key_policy import (
        compute_expires_at,
        compute_expires_at_from_template,
    )

    if never_expire:
        return None
    has_explicit_time = bool(expires_at and expires_at.strip())
    has_relative = any(
        v is not None and int(v) > 0
        for v in (expires_in_minutes, expires_in_hours, expires_in_days)
    )
    if has_explicit_time or has_relative:
        try:
            resolved = compute_expires_at(
                expires_at=expires_at if has_explicit_time else None,
                expires_in_minutes=expires_in_minutes,
                expires_in_hours=expires_in_hours,
                expires_in_days=expires_in_days,
            )
        except ValueError as exc:
            raise HTTPException(400, detail=str(exc)) from exc
        if resolved is None:
            raise HTTPException(400, detail="过期时间格式无效，请重新选择")
        return resolved
    if template is not None:
        try:
            return compute_expires_at_from_template(template)
        except ValueError as exc:
            raise HTTPException(400, detail=str(exc)) from exc
    return None


class AdminAccessSettingsRequest(BaseModel):
    mode: Literal["off", "whitelist", "blacklist"] | None = None
    always_allow_localhost: bool | None = None


class AdminAccessRuleRequest(BaseModel):
    list_type: Literal["whitelist", "blacklist"]
    ip: str
    note: str = ""


class AdminAccessPendingDecideRequest(BaseModel):
    ip: str
    action: Literal["approve", "blacklist", "dismiss"]
    note: str | None = None


class AdminPasswordUpdateRequest(BaseModel):
    new_password: str = ""
    current_password: str | None = None


@protected_router.put("/admin/access/password")
async def update_admin_password(
    req: AdminPasswordUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    """在网页端设置、修改或清除后台登录密码（new_password 为空表示清除并恢复免密）。"""
    from aistudio_api.application.admin_access import admin_access_store
    from aistudio_api.infrastructure.utils.activity_log import (
        is_direct_local_request,
        resolve_access_ip,
    )

    if not req.new_password.strip() and not is_direct_local_request(request):
        raise HTTPException(
            400,
            detail="您正在远程访问后台，清除密码后会立刻把自己锁在外面。请改为修改密码，或在运行本服务的电脑上操作。",
        )
    try:
        status = admin_access_store.set_ui_password(
            new_password=req.new_password,
            current_password=req.current_password,
            operator_ip=resolve_access_ip(request),
        )
        # 扩展已改为仅限本机直连免密通信，不再需要且不再同步后台管理密码
        return {
            "ok": True,
            "password_status": status,
            "extension_synced_count": 0,
            "snapshot": admin_access_store.get_snapshot(
                current_ip=resolve_access_ip(request)
            ),
        }
    except PermissionError as exc:
        raise HTTPException(403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@protected_router.get("/admin/access")
async def get_admin_access(request: Request) -> dict[str, Any]:
    """读取后台访问黑白名单、模式与待审批访客列表。"""
    from aistudio_api.application.admin_access import admin_access_store
    from aistudio_api.infrastructure.utils.activity_log import resolve_access_ip

    return admin_access_store.get_snapshot(current_ip=resolve_access_ip(request))


@protected_router.put("/admin/access/settings")
async def update_admin_access_settings(
    req: AdminAccessSettingsRequest,
    request: Request,
) -> dict[str, Any]:
    """切换后台 IP 访问控制模式（关闭 / 仅白名单 / 黑名单拦截）及本机防锁死保护。"""
    from aistudio_api.application.admin_access import admin_access_store
    from aistudio_api.infrastructure.utils.activity_log import resolve_access_ip

    try:
        return admin_access_store.update_settings(
            mode=req.mode,
            always_allow_localhost=req.always_allow_localhost,
            operator_ip=resolve_access_ip(request),
        )
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@protected_router.post("/admin/access/rules")
async def add_admin_access_rule(
    req: AdminAccessRuleRequest,
    request: Request,
) -> dict[str, Any]:
    """向后台白名单或黑名单添加精确 IP 或 CIDR 网段。"""
    from aistudio_api.application.admin_access import admin_access_store
    from aistudio_api.infrastructure.utils.activity_log import resolve_access_ip

    try:
        return admin_access_store.add_rule(
            list_type=req.list_type,
            ip_or_cidr=req.ip,
            note=req.note,
            operator_ip=resolve_access_ip(request),
        )
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@protected_router.post("/admin/access/rules/remove")
@protected_router.delete("/admin/access/rules")
async def remove_admin_access_rule(
    request: Request,
    req: AdminAccessRuleRequest = Body(...),
) -> dict[str, Any]:
    """从后台白名单或黑名单移除指定 IP 或网段。"""
    from aistudio_api.application.admin_access import admin_access_store
    from aistudio_api.infrastructure.utils.activity_log import resolve_access_ip

    try:
        return admin_access_store.remove_rule(
            list_type=req.list_type,
            ip_or_cidr=req.ip,
            operator_ip=resolve_access_ip(request),
        )
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@protected_router.post("/admin/access/pending/decide")
async def decide_admin_access_pending(
    req: AdminAccessPendingDecideRequest,
    request: Request,
) -> dict[str, Any]:
    """审批待处理访客 IP：同意进白名单 / 拒绝并拉黑 / 忽略。"""
    from aistudio_api.application.admin_access import admin_access_store
    from aistudio_api.infrastructure.utils.activity_log import resolve_access_ip

    try:
        return admin_access_store.decide_pending(
            ip=req.ip,
            action=req.action,
            note=req.note,
            operator_ip=resolve_access_ip(request),
        )
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@protected_router.get("/api-keys", response_model=list[ApiKeyItemModel])
async def list_api_keys() -> list[ApiKeyItemModel]:
    """获取 config.yaml 中配置的 API Keys 列表（先自动清理已过期 Key，返回含权限、限额、过期时间与实时用量）。"""
    from aistudio_api.application.api_key_policy import purge_expired_api_keys
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_api_key_items,
    )

    purge_expired_api_keys()
    items = get_configured_api_key_items()
    return [_build_api_key_item_model(item) for item in items]


def _load_config_dict_for_write_http(config_path: Path) -> dict[str, Any]:
    """在持有 CONFIG_FILE_LOCK 时严格读取 config.yaml，防止损坏文件被静默清空覆盖。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        load_yaml_dict_for_write,
    )

    try:
        return load_yaml_dict_for_write(config_path)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@protected_router.get("/api-keys/templates", response_model=list[ApiKeyTemplateModel])
async def list_api_key_templates() -> list[ApiKeyTemplateModel]:
    """列出 config.yaml 中保存的 API Key 配置模板。"""
    config_path = _resolve_config_path(None)
    content = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    try:
        parsed = yaml.safe_load(content) or {}
    except yaml.YAMLError:
        return []
    if not isinstance(parsed, dict):
        return []
    templates = _load_normalized_api_key_templates_from_yaml(parsed)
    return [_build_api_key_template_model(t) for t in templates]


@protected_router.post("/api-keys/templates", response_model=ApiKeyTemplateModel)
async def create_api_key_template(
    req: CreateApiKeyTemplateRequest,
) -> ApiKeyTemplateModel:
    """新建一条 API Key 配置设定模板。"""
    import secrets
    from datetime import UTC, datetime

    from aistudio_api.application.api_key_policy import (
        normalize_api_key_template,
        serialize_api_key_template_for_yaml,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import CONFIG_FILE_LOCK

    tpl_name = req.name.strip()
    if not tpl_name:
        raise HTTPException(400, detail="模板名称不能为空")

    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    config_path = _resolve_config_path(None)
    with CONFIG_FILE_LOCK:
        parsed = _load_config_dict_for_write_http(config_path)

        templates = _load_normalized_api_key_templates_from_yaml(parsed)
        raw_new: dict[str, Any] = {
            "id": f"tpl_{secrets.token_hex(6)}",
            "name": tpl_name,
            "description": req.description.strip(),
            "key_name_prefix": req.key_name_prefix.strip() or tpl_name,
            "enabled": req.enabled,
            "allowed_models": list(req.allowed_models or []),
            "rpm_limit": req.rpm_limit,
            "daily_limit": req.daily_limit,
            "total_limit": req.total_limit,
            "model_limits": {
                k: v.model_dump() for k, v in (req.model_limits or {}).items()
            },
            "default_expire_value": req.default_expire_value,
            "default_expire_unit": req.default_expire_unit,
            "created_at": now_str,
            "updated_at": now_str,
        }
        norm_tpl = normalize_api_key_template(raw_new)
        if norm_tpl is None:
            raise HTTPException(400, detail="模板参数无效")
        templates.append(norm_tpl)

        parsed["api_key_templates"] = [
            serialize_api_key_template_for_yaml(t) for t in templates
        ]
        atomic_write_text(
            config_path,
            yaml.dump(parsed, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
        invalidate_config_cache()
    logger.info(
        "创建 API Key 配置模板: id=%s, name=%s", norm_tpl["id"], norm_tpl["name"]
    )
    return _build_api_key_template_model(norm_tpl)


@protected_router.put(
    "/api-keys/templates/{template_id}", response_model=ApiKeyTemplateModel
)
async def update_api_key_template(
    template_id: str, req: UpdateApiKeyTemplateRequest
) -> ApiKeyTemplateModel:
    """更新指定 API Key 配置模板。"""
    from datetime import UTC, datetime

    from aistudio_api.application.api_key_policy import (
        normalize_api_key_template,
        serialize_api_key_template_for_yaml,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import CONFIG_FILE_LOCK

    config_path = _resolve_config_path(None)
    with CONFIG_FILE_LOCK:
        parsed = _load_config_dict_for_write_http(config_path)

        templates = _load_normalized_api_key_templates_from_yaml(parsed)
        updated_tpl: dict[str, Any] | None = None
        new_templates: list[dict[str, Any]] = []
        now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")

        for tpl in templates:
            if tpl["id"] == template_id:
                merged = dict(tpl)
                if req.name is not None:
                    cleaned = req.name.strip()
                    if not cleaned:
                        raise HTTPException(400, detail="模板名称不能为空")
                    merged["name"] = cleaned
                if req.description is not None:
                    merged["description"] = req.description.strip()
                if req.key_name_prefix is not None:
                    merged["key_name_prefix"] = (
                        req.key_name_prefix.strip() or merged["name"]
                    )
                if req.enabled is not None:
                    merged["enabled"] = bool(req.enabled)
                if req.allowed_models is not None:
                    merged["allowed_models"] = list(req.allowed_models)
                if req.rpm_limit is not None:
                    merged["rpm_limit"] = int(req.rpm_limit)
                if req.daily_limit is not None:
                    merged["daily_limit"] = int(req.daily_limit)
                if req.total_limit is not None:
                    merged["total_limit"] = int(req.total_limit)
                if req.model_limits is not None:
                    merged["model_limits"] = {
                        k: v.model_dump() for k, v in req.model_limits.items()
                    }
                if req.default_expire_value is not None:
                    merged["default_expire_value"] = int(req.default_expire_value)
                if req.default_expire_unit is not None:
                    merged["default_expire_unit"] = req.default_expire_unit
                merged["updated_at"] = now_str
                norm = normalize_api_key_template(merged)
                if norm is None:
                    raise HTTPException(400, detail="模板配置校验失败")
                updated_tpl = norm
                new_templates.append(norm)
            else:
                new_templates.append(tpl)

        if updated_tpl is None:
            raise HTTPException(404, detail="未找到该配置模板")

        parsed["api_key_templates"] = [
            serialize_api_key_template_for_yaml(t) for t in new_templates
        ]
        atomic_write_text(
            config_path,
            yaml.dump(parsed, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
        invalidate_config_cache()
    logger.info(
        "更新 API Key 配置模板: id=%s, name=%s", template_id, updated_tpl["name"]
    )
    return _build_api_key_template_model(updated_tpl)


@protected_router.delete("/api-keys/templates/{template_id}")
async def delete_api_key_template(template_id: str) -> dict[str, bool]:
    """删除指定 API Key 配置模板（不影响已创建的 Key）。"""
    from aistudio_api.application.api_key_policy import (
        serialize_api_key_template_for_yaml,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import CONFIG_FILE_LOCK

    config_path = _resolve_config_path(None)
    with CONFIG_FILE_LOCK:
        parsed = _load_config_dict_for_write_http(config_path)

        templates = _load_normalized_api_key_templates_from_yaml(parsed)
        remaining = [t for t in templates if t["id"] != template_id]
        if len(remaining) == len(templates):
            raise HTTPException(404, detail="未找到该配置模板")

        parsed["api_key_templates"] = [
            serialize_api_key_template_for_yaml(t) for t in remaining
        ]
        atomic_write_text(
            config_path,
            yaml.dump(parsed, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
        invalidate_config_cache()
    logger.info("删除 API Key 配置模板: id=%s", template_id)
    return {"ok": True}


@protected_router.post("/api-keys/batch", response_model=BatchCreateApiKeysResponse)
async def batch_create_api_keys(
    req: BatchCreateApiKeysRequest,
    request: Request,
) -> BatchCreateApiKeysResponse:
    """按配置模板或自定义规则一次性批量创建多把同配置 API Key（支持统一设置过期时间）。"""
    import re
    import secrets
    from datetime import UTC, datetime

    from aistudio_api.application.api_key_policy import (
        is_api_key_expired,
        normalize_api_key_record,
        purge_expired_api_keys,
        serialize_api_key_record_for_yaml,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import CONFIG_FILE_LOCK
    from aistudio_api.infrastructure.utils.activity_log import extract_client_ip

    creator_ip = extract_client_ip(request) or ""

    config_path = _resolve_config_path(None)
    with CONFIG_FILE_LOCK:
        purge_expired_api_keys()
        parsed = _load_config_dict_for_write_http(config_path)

        tpl: dict[str, Any] | None = None
        if req.template_id:
            templates = _load_normalized_api_key_templates_from_yaml(parsed)
            tpl = next((t for t in templates if t["id"] == req.template_id), None)
            if tpl is None:
                raise HTTPException(404, detail="指定的配置模板不存在")

        expires_at_val = _resolve_requested_expires_at(
            expires_at=req.expires_at,
            expires_in_minutes=req.expires_in_minutes,
            expires_in_hours=req.expires_in_hours,
            expires_in_days=req.expires_in_days,
            never_expire=req.never_expire,
            template=tpl,
        )
        if expires_at_val and is_api_key_expired({"expires_at": expires_at_val}):
            raise HTTPException(400, detail="过期时间不能早于当前时间")

        raw_prefix = (req.key_prefix or "sk-aistudio-").strip()
        safe_prefix = re.sub(r"[^a-zA-Z0-9_\-]", "", raw_prefix) or "sk-aistudio-"
        if len(safe_prefix) > 32:
            safe_prefix = safe_prefix[:32]

        name_prefix = (
            req.name_prefix.strip()
            if req.name_prefix and req.name_prefix.strip()
            else (
                str(tpl.get("key_name_prefix") or tpl.get("name")) if tpl else "API Key"
            )
        )
        enabled_val = (
            bool(req.enabled)
            if req.enabled is not None
            else (bool(tpl.get("enabled", True)) if tpl else True)
        )
        allowed_models_val = (
            list(req.allowed_models)
            if req.allowed_models is not None
            else (list(tpl.get("allowed_models") or []) if tpl else [])
        )
        rpm_val = (
            int(req.rpm_limit)
            if req.rpm_limit is not None
            else (int(tpl.get("rpm_limit") or 0) if tpl else 0)
        )
        daily_val = (
            int(req.daily_limit)
            if req.daily_limit is not None
            else (int(tpl.get("daily_limit") or 0) if tpl else 0)
        )
        total_val = (
            int(req.total_limit)
            if req.total_limit is not None
            else (int(tpl.get("total_limit") or 0) if tpl else 0)
        )
        model_limits_val = (
            {k: v.model_dump() for k, v in req.model_limits.items()}
            if req.model_limits is not None
            else (dict(tpl.get("model_limits") or {}) if tpl else {})
        )

        records = _load_normalized_api_keys_from_yaml(parsed)
        existing_keys = {r["key"] for r in records}
        created_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        created_records: list[dict[str, Any]] = []

        for idx in range(1, req.count + 1):
            new_key = f"{safe_prefix}{secrets.token_hex(16)}"
            while new_key in existing_keys:
                new_key = f"{safe_prefix}{secrets.token_hex(16)}"
            existing_keys.add(new_key)

            item_name = f"{name_prefix} #{idx}" if req.count > 1 else name_prefix
            norm = normalize_api_key_record(
                {
                    "name": item_name,
                    "key": new_key,
                    "created_at": created_at,
                    "created_by_ip": creator_ip,
                    "expires_at": expires_at_val,
                    "enabled": enabled_val,
                    "allowed_models": allowed_models_val,
                    "rpm_limit": rpm_val,
                    "daily_limit": daily_val,
                    "total_limit": total_val,
                    "model_limits": model_limits_val,
                }
            )
            if norm is not None:
                records.append(norm)
                created_records.append(norm)

        parsed["api_keys"] = [serialize_api_key_record_for_yaml(r) for r in records]
        atomic_write_text(
            config_path,
            yaml.dump(parsed, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
        invalidate_config_cache()
    logger.info(
        "批量创建 API Key: count=%d, prefix=%s, template=%s, expires_at=%s, creator_ip=%s",
        len(created_records),
        name_prefix,
        tpl["name"] if tpl else "自定义",
        expires_at_val or "永不过期",
        creator_ip or "-",
    )
    return BatchCreateApiKeysResponse(
        ok=True,
        count=len(created_records),
        items=[_build_api_key_item_model(r) for r in created_records],
    )


@protected_router.post("/api-keys/batch-delete")
async def batch_delete_api_keys(req: BatchDeleteApiKeysRequest) -> dict[str, object]:
    """批量删除选中的 API Key。"""
    from aistudio_api.application.api_key_policy import (
        api_key_usage_store,
        serialize_api_key_record_for_yaml,
    )

    target_set = {str(k).strip() for k in (req.keys or []) if str(k).strip()}
    if not target_set:
        return {"ok": True, "deleted_count": 0}

    from aistudio_api.infrastructure.gateway.model_defaults import CONFIG_FILE_LOCK

    config_path = _resolve_config_path(None)
    with CONFIG_FILE_LOCK:
        parsed = _load_config_dict_for_write_http(config_path)

        records = _load_normalized_api_keys_from_yaml(parsed)
        remaining = [r for r in records if r["key"] not in target_set]
        deleted_keys = [r["key"] for r in records if r["key"] in target_set]
        if deleted_keys:
            parsed["api_keys"] = [
                serialize_api_key_record_for_yaml(r) for r in remaining
            ]
            atomic_write_text(
                config_path,
                yaml.dump(parsed, allow_unicode=True, sort_keys=False),
                mode=0o600,
            )
            invalidate_config_cache()
    if deleted_keys:
        for k_val in deleted_keys:
            api_key_usage_store.reset_usage(k_val)
        logger.info("批量删除 API Key: count=%d", len(deleted_keys))
    return {"ok": True, "deleted_count": len(deleted_keys)}


@protected_router.post("/api-keys/purge-expired")
async def purge_expired_api_keys_endpoint() -> dict[str, object]:
    """立即清理所有已过期的 API Key。"""
    from aistudio_api.application.api_key_policy import purge_expired_api_keys

    removed = purge_expired_api_keys()
    return {"ok": True, "removed_count": len(removed)}


@protected_router.post("/api-keys", response_model=ApiKeyItemModel)
async def create_api_key(
    req: CreateApiKeyRequest,
    request: Request,
) -> ApiKeyItemModel:
    """在 config.yaml 中添加新的 API Key（支持可选模板、规则与过期时间，默认不限制且永不过期）。"""
    import secrets
    from datetime import UTC, datetime

    from aistudio_api.application.api_key_policy import (
        is_api_key_expired,
        normalize_api_key_record,
        purge_expired_api_keys,
        serialize_api_key_record_for_yaml,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import CONFIG_FILE_LOCK
    from aistudio_api.infrastructure.utils.activity_log import extract_client_ip

    creator_ip = extract_client_ip(request) or ""

    new_key = (
        req.key.strip()
        if req.key and req.key.strip()
        else f"sk-aistudio-{secrets.token_hex(16)}"
    )
    created_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")

    config_path = _resolve_config_path(None)
    with CONFIG_FILE_LOCK:
        purge_expired_api_keys()
        parsed = _load_config_dict_for_write_http(config_path)

        tpl: dict[str, Any] | None = None
        if req.template_id:
            templates = _load_normalized_api_key_templates_from_yaml(parsed)
            tpl = next((t for t in templates if t["id"] == req.template_id), None)
            if tpl is None:
                raise HTTPException(404, detail="指定的配置模板不存在")

        expires_at_val = _resolve_requested_expires_at(
            expires_at=req.expires_at,
            expires_in_minutes=req.expires_in_minutes,
            expires_in_hours=req.expires_in_hours,
            expires_in_days=req.expires_in_days,
            never_expire=req.never_expire,
            template=tpl,
        )
        if expires_at_val and is_api_key_expired({"expires_at": expires_at_val}):
            raise HTTPException(400, detail="过期时间不能早于当前时间")

        name = (
            req.name.strip()
            if req.name and req.name.strip() and req.name.strip() != "API Key"
            else (
                str(tpl.get("key_name_prefix") or tpl.get("name"))
                if tpl
                else (req.name.strip() or "API Key")
            )
        )

        records = _load_normalized_api_keys_from_yaml(parsed)
        if any(r["key"] == new_key for r in records):
            raise HTTPException(409, detail="该 API Key 已存在，请更换自定义密钥")

        raw_new: dict[str, Any] = {
            "name": name,
            "key": new_key,
            "created_at": created_at,
            "created_by_ip": creator_ip,
            "expires_at": expires_at_val,
            "enabled": (
                bool(req.enabled)
                if req.enabled is not None
                else (bool(tpl.get("enabled", True)) if tpl else True)
            ),
            "allowed_models": (
                list(req.allowed_models)
                if req.allowed_models is not None
                else (list(tpl.get("allowed_models") or []) if tpl else [])
            ),
            "rpm_limit": (
                int(req.rpm_limit)
                if req.rpm_limit is not None
                else (int(tpl.get("rpm_limit") or 0) if tpl else 0)
            ),
            "daily_limit": (
                int(req.daily_limit)
                if req.daily_limit is not None
                else (int(tpl.get("daily_limit") or 0) if tpl else 0)
            ),
            "total_limit": (
                int(req.total_limit)
                if req.total_limit is not None
                else (int(tpl.get("total_limit") or 0) if tpl else 0)
            ),
            "model_limits": (
                {k: v.model_dump() for k, v in req.model_limits.items()}
                if req.model_limits is not None
                else (dict(tpl.get("model_limits") or {}) if tpl else {})
            ),
        }
        norm_new = normalize_api_key_record(raw_new)
        if norm_new is None:
            raise HTTPException(400, detail="API Key 不能为空")
        records.append(norm_new)

        parsed["api_keys"] = [serialize_api_key_record_for_yaml(r) for r in records]
        atomic_write_text(
            config_path,
            yaml.dump(parsed, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
        invalidate_config_cache()

    logger.info(
        "创建 API Key: 备注=%s, 前缀=%s, 过期=%s, 创建者IP=%s",
        name,
        mask_api_key(new_key),
        expires_at_val or "永不过期",
        creator_ip or "-",
    )
    return _build_api_key_item_model(norm_new)


@protected_router.post("/api-keys/reset-usage")
async def reset_api_key_usage(req: ResetApiKeyUsageRequest) -> dict[str, object]:
    """重置指定 API Key 的调用次数与每分钟计数（可选仅重置单个模型，支持停用或过期 Key）。"""
    from aistudio_api.application.api_key_policy import api_key_usage_store
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_api_key_items,
    )

    key_val = req.key.strip()
    all_keys = {
        str(item.get("key") or "").strip()
        for item in get_configured_api_key_items()
        if isinstance(item, dict)
    } | {str(k).strip() for k in (settings.api_keys or []) if str(k).strip()}
    all_keys.discard("")
    if not key_val or key_val not in all_keys:
        raise HTTPException(404, detail="未找到该 API Key")
    usage = api_key_usage_store.reset_usage(key_val, model_id=req.model_id)
    logger.info(
        "重置 API Key 用量: 前缀=%s, model=%s",
        mask_api_key(key_val),
        req.model_id or "全部",
    )
    return {"ok": True, "usage": usage}


@protected_router.delete("/api-keys/{key_value:path}")
async def delete_api_key(key_value: str) -> dict[str, bool]:
    """在 config.yaml 中删除指定 API Key（完整保留其余 Key 的权限与限额规则）。"""
    from aistudio_api.application.api_key_policy import (
        api_key_usage_store,
        serialize_api_key_record_for_yaml,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import CONFIG_FILE_LOCK

    config_path = _resolve_config_path(None)
    with CONFIG_FILE_LOCK:
        parsed = _load_config_dict_for_write_http(config_path)

        records = _load_normalized_api_keys_from_yaml(parsed)
        remaining = [r for r in records if r["key"] != key_value]
        if len(remaining) == len(records):
            raise HTTPException(404, detail="未找到该 API Key")

        parsed["api_keys"] = [serialize_api_key_record_for_yaml(r) for r in remaining]
        atomic_write_text(
            config_path,
            yaml.dump(parsed, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
        invalidate_config_cache()
    api_key_usage_store.reset_usage(key_value)

    logger.info("删除 API Key: 前缀=%s", mask_api_key(key_value))
    return {"ok": True}


@protected_router.put("/api-keys/{key_value:path}", response_model=ApiKeyItemModel)
async def update_api_key_name(
    key_value: str, req: UpdateApiKeyRequest
) -> ApiKeyItemModel:
    """更新指定 API Key 的备注名、启用状态、允许模型列表、次数限额、每分钟速率限制与过期时间。"""
    from aistudio_api.application.api_key_policy import (
        compute_expires_at,
        is_api_key_expired,
        normalize_api_key_record,
        serialize_api_key_record_for_yaml,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import CONFIG_FILE_LOCK

    config_path = _resolve_config_path(None)
    with CONFIG_FILE_LOCK:
        parsed = _load_config_dict_for_write_http(config_path)

        records = _load_normalized_api_keys_from_yaml(parsed)
        updated_record: dict[str, Any] | None = None
        new_records: list[dict[str, Any]] = []

        for rec in records:
            if rec["key"] == key_value:
                was_expired = bool(rec.get("expired")) or is_api_key_expired(rec)
                merged = dict(rec)
                if req.name is not None:
                    merged["name"] = req.name.strip() or "API Key"
                if req.enabled is not None:
                    merged["enabled"] = bool(req.enabled)
                if req.allowed_models is not None:
                    merged["allowed_models"] = list(req.allowed_models)
                if req.rpm_limit is not None:
                    merged["rpm_limit"] = int(req.rpm_limit)
                if req.daily_limit is not None:
                    merged["daily_limit"] = int(req.daily_limit)
                if req.total_limit is not None:
                    merged["total_limit"] = int(req.total_limit)
                if req.model_limits is not None:
                    merged["model_limits"] = {
                        k: v.model_dump() for k, v in req.model_limits.items()
                    }
                renewed_expiry = False
                if req.clear_expires_at or (
                    req.expires_at is not None and not req.expires_at.strip()
                ):
                    merged["expires_at"] = None
                    renewed_expiry = True
                elif (req.expires_at is not None and req.expires_at.strip()) or any(
                    v is not None and int(v) > 0
                    for v in (
                        req.expires_in_minutes,
                        req.expires_in_hours,
                        req.expires_in_days,
                    )
                ):
                    try:
                        resolved_exp = compute_expires_at(
                            expires_at=req.expires_at,
                            expires_in_minutes=req.expires_in_minutes,
                            expires_in_hours=req.expires_in_hours,
                            expires_in_days=req.expires_in_days,
                        )
                    except ValueError as exc:
                        raise HTTPException(400, detail=str(exc)) from exc
                    if resolved_exp is None:
                        raise HTTPException(400, detail="过期时间格式无效")
                    if is_api_key_expired({"expires_at": resolved_exp}):
                        raise HTTPException(400, detail="过期时间不能早于当前时间")
                    merged["expires_at"] = resolved_exp
                    renewed_expiry = True

                if renewed_expiry:
                    merged["expired"] = False
                    if was_expired and req.enabled is None:
                        merged["enabled"] = True

                norm = normalize_api_key_record(merged)
                if norm is None:
                    raise HTTPException(400, detail="API Key 规则校验失败")
                updated_record = norm
                new_records.append(norm)
            else:
                new_records.append(rec)

        if updated_record is None:
            raise HTTPException(404, detail="未找到该 API Key")

        parsed["api_keys"] = [serialize_api_key_record_for_yaml(r) for r in new_records]
        atomic_write_text(
            config_path,
            yaml.dump(parsed, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
        invalidate_config_cache()
    logger.info(
        "更新 API Key 配置: 前缀=%s, 备注=%s, enabled=%s, allowed_models=%d, rpm=%d, daily=%d, total=%d, model_limits=%d, expires_at=%s",
        mask_api_key(key_value),
        updated_record["name"],
        updated_record["enabled"],
        len(updated_record["allowed_models"]),
        updated_record["rpm_limit"],
        updated_record["daily_limit"],
        updated_record["total_limit"],
        len(updated_record["model_limits"]),
        updated_record.get("expires_at") or "永不过期",
    )

    return _build_api_key_item_model(updated_record)


# ========== 号池（账号池）与额度刷新管理 API ==========


class QuotaResetUpdateRequest(BaseModel):
    timezone: str | None = None
    hour: int | None = None
    minute: int | None = None


class PoolBulkRequest(BaseModel):
    action: str
    account_ids: list[str] = []
    model: str | None = None


class PoolImportRequest(BaseModel):
    content: str
    name_prefix: str = "Google Account"
    group: str = "default"
    verify: bool = True  # 导入时顺便探活，直接告诉这套 Cookie 还能不能用
    dedupe: bool = (
        True  # 同一登录会话只更新 Cookie，不重复建号（浏览器扩展定时推送时必需）
    )


def _extract_json_blocks(text: str) -> list[str]:
    """从任意文本中扫描出所有顶层 JSON 值（字符串感知的括号配对）。"""
    blocks: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] not in "{[":
            i += 1
            continue
        start = i
        depth = 0
        in_str = False
        escaped = False
        while i < n:
            ch = text[i]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch in "{[":
                    depth += 1
                elif ch in "}]":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
            i += 1
        blocks.append(text[start:i])
    return blocks


def _is_comment_only_cookie_block(block: str) -> bool:
    """判断分段是否仅含 Netscape/普通注释行（不含 #HttpOnly_ 有效 Cookie 行）。"""
    non_empty = [ln.strip() for ln in block.splitlines() if ln.strip()]
    if not non_empty:
        return True
    return all(
        ln.startswith("#") and not ln.lower().startswith("#httponly_")
        for ln in non_empty
    )


def split_cookie_blocks(text: str) -> list[str]:
    """把用户粘贴的文本拆成若干个独立 Cookie 块。

    支持：
    1. 单个 Cookie-Editor JSON 数组 / storage_state 对象；
    2. ``{"accounts": [...]}`` 或 ``[{"cookies": ...}]`` 形式的凭据包；
    3. 多段 Cookie 直接首尾相接（比 ${...}{...}）粘贴；
    4. 用 ``###`` / ``---`` / ``===`` 或空行分隔的多段文本。
    """
    import json
    import re

    raw = (text or "").strip()
    if not raw:
        return []

    with contextlib.suppress(Exception):
        parsed = json.loads(raw)
        if (
            isinstance(parsed, list)
            and parsed
            and all(isinstance(x, dict) for x in parsed)
        ):
            if any("cookies" in x for x in parsed):
                blocks: list[str] = []
                for item in parsed:
                    cookie_val = item.get("cookies")
                    if isinstance(cookie_val, str) and cookie_val.strip():
                        blocks.append(cookie_val)
                    elif cookie_val is not None:
                        blocks.append(json.dumps(cookie_val, ensure_ascii=False))
                if blocks:
                    return blocks
            # 普通 Cookie-Editor 导出：整段就是一个账号
            return [raw]
        if isinstance(parsed, dict):
            if isinstance(parsed.get("accounts"), list):
                blocks = []
                for item in parsed["accounts"]:
                    if not isinstance(item, dict):
                        continue
                    cookie_val = item.get("cookies")
                    if isinstance(cookie_val, str) and cookie_val.strip():
                        blocks.append(cookie_val)
                    elif cookie_val is not None:
                        blocks.append(json.dumps(cookie_val, ensure_ascii=False))
                if blocks:
                    return blocks
            return [raw]

    separated = re.split(r"\n\s*(?:#{3,}|={3,}|[-*]{3,})\s*\n", raw)
    chunks = [
        c.strip()
        for c in separated
        if c.strip() and not _is_comment_only_cookie_block(c)
    ]
    if len(separated) > 1 and chunks:
        return chunks

    json_blocks = _extract_json_blocks(raw)
    if len(json_blocks) >= 2 and sum(len(b) for b in json_blocks) >= len(raw) * 0.8:
        expanded: list[str] = []
        for block in json_blocks:
            handled = False
            with contextlib.suppress(Exception):
                sub = json.loads(block)
                if (
                    isinstance(sub, list)
                    and sub
                    and all(isinstance(x, dict) for x in sub)
                    and any("cookies" in x for x in sub)
                ):
                    handled = True
                    for item in sub:
                        cookie_val = item.get("cookies")
                        if isinstance(cookie_val, str):
                            expanded.append(cookie_val)
                        elif cookie_val is not None:
                            expanded.append(json.dumps(cookie_val, ensure_ascii=False))
            if not handled:
                expanded.append(block)
        return expanded

    by_blank = [
        c.strip()
        for c in re.split(r"\n\s*\n", raw)
        if c.strip() and not _is_comment_only_cookie_block(c)
    ]
    if by_blank:
        return by_blank
    return [] if _is_comment_only_cookie_block(raw) else [raw]


@protected_router.get("/pool/overview")
async def pool_overview(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """号池总览：账号规模、可用性分布、各模型冷却压力、额度刷新时刻与协议入口。"""
    from aistudio_api.application import cookie_keepalive
    from aistudio_api.application.account_rotator import (
        get_network_policy,
        get_quota_reset_info,
    )
    from aistudio_api.domain.errors import is_captcha_challenge_payload
    from aistudio_api.infrastructure.browser.extension_bridge import (
        build_account_pg_url,
    )
    from aistudio_api.infrastructure.utils import activity_log, error_log

    rotator = runtime_state.rotator
    service = runtime_state.account_service
    accounts = service.list_accounts() if service is not None else []
    needing_verification = (
        service.list_needing_verification() if service is not None else []
    )
    stats = rotator.get_all_stats() if rotator is not None else {}

    total = len(accounts)
    enabled = sum(1 for a in accounts if a.enabled)
    available = 0
    cooling = 0
    expired = 0
    network_hold = 0
    model_cooling: dict[str, int] = {}
    for acc in accounts:
        st = stats.get(acc.id)
        if st is None or not acc.enabled:
            continue
        if st.get("session_expired"):
            expired += 1
            continue
        if int(str(st.get("cooldown_remaining") or 0)) > 0:
            cooling += 1
        else:
            available += 1
        if int(str(st.get("network_avoid_remaining") or 0)) > 0:
            network_hold += 1
        raw_cooling = st.get("model_cooldowns")
        if isinstance(raw_cooling, dict):
            for model_key in raw_cooling:
                model_cooling[str(model_key)] = model_cooling.get(str(model_key), 0) + 1

    quota = get_quota_reset_info()
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_enhancements,
        get_configured_model_aliases,
    )

    return {
        "pool": {
            "total": total,
            "enabled": enabled,
            "disabled": total - enabled,
            "available": available,
            "cooling": cooling,
            "session_expired": expired,
            "network_hold": network_hold,
            "needs_verification": len(needing_verification),
        },
        "quota_reset": quota,
        "network_policy": get_network_policy(),
        "enhancements": get_configured_enhancements(),
        "verification": {
            "count": len(needing_verification),
            "accounts": [
                {
                    "id": acc.id,
                    "name": acc.name,
                    "email": acc.email,
                    "auth_user": acc.auth_user,
                    "tier": acc.tier,
                    "enabled": acc.enabled,
                    "reason": acc.verification_reason,
                    "kind": "captcha"
                    if is_captcha_challenge_payload(str(acc.verification_reason or ""))
                    else "account",
                    "verify_url": build_account_pg_url(acc.auth_user),
                }
                for acc in needing_verification
            ],
        },
        "errors": error_log.summary(),
        "cookies": cookie_keepalive.snapshot(accounts),
        "activity": {
            "active": activity_log.active_count(),
        },
        "model_aliases": get_configured_model_aliases(),
        "models_cooling": model_cooling,
        "protocols": {
            "google": {
                "base_url": "/v1beta",
                "example_path": "/v1beta/models/{model}:generateContent",
                "auth_headers": ["x-goog-api-key", "key query"],
            },
            "openai": {
                "base_url": "/v1",
                "example_path": "/v1/chat/completions",
                "auth_headers": ["Authorization: Bearer <api_key>"],
            },
        },
        "server_time": time.time(),
    }


@protected_router.post("/pool/models/live")
async def pool_models_live(
    runtime_state: RuntimeState = Depends(get_runtime_state),
    probe: bool = False,
    refresh: bool = True,
) -> dict[str, object]:
    """实时向 Google 拉取「当前账号此刻能调用」的模型清单。

    - ``refresh=true``：跳过缓存，直接打上游 ``/models``；
    - ``probe=true``：对每个模型再发一次 ``countTokens`` 探活（慢，但能确认真的可调用）。
    返回的每个模型都附带 ``-流式`` / ``-假流式`` / ``-抗截断`` 三个可用名字。
    """
    from aistudio_api.application.enhancements import (
        is_chat_model,
        supported_channels_for_model,
    )
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    client = getattr(runtime_state, "client", None)
    session = client.session if client is not None else None
    started = time.perf_counter()
    models = await model_discovery.get_models(
        session=session, force_refresh=bool(refresh)
    )
    warnings: list[str] = []
    if model_discovery.is_fallback:
        reason = model_discovery.last_error or "上游不可达或暂无有效登录态"
        warnings.append(
            f"上游实时拉取失败（{reason}），已尝试扩展自动续票；如浏览器尚未登录或扩展离线，请在浏览器刷新 Google AI Studio 后重试"
        )
    elif model_discovery.failed_tiers:
        failed_label = ", ".join(model_discovery.failed_tiers)
        reason = model_discovery.last_error or "Cookie 失效或网络异常"
        warnings.append(
            f"部分订阅等级账号拉取模型失败（{failed_label}: {reason}），对应等级新增模型可能未完全同步"
        )
    replies: dict[str, str] = {}
    if probe and client is not None:
        import asyncio

        from aistudio_api.infrastructure.gateway.wire_types import AistudioContent

        probe_sem = asyncio.Semaphore(4)
        probe_contents = [AistudioContent.from_user_prompt("ping")]

        async def _ping(model_id: str) -> tuple[str, str]:
            async with probe_sem:
                try:
                    await client.count_tokens(
                        model=f"models/{model_id}",
                        contents=probe_contents,
                    )
                    return model_id, "ok"
                except Exception as exc:
                    return model_id, f"{type(exc).__name__}: {exc}"[:200]

        probe_ids: list[str] = []
        seen_probe_ids: set[str] = set()
        for m in models:
            mid = (
                str(m.get("id") or m.get("name") or "").removeprefix("models/").strip()
            )
            if mid and mid not in seen_probe_ids:
                seen_probe_ids.add(mid)
                probe_ids.append(mid)

        results = await asyncio.gather(*[_ping(mid) for mid in probe_ids])
        replies = dict(results)
        failed = [k for k, v in replies.items() if v != "ok"]
        if failed:
            warnings.append(
                f"{len(failed)} 个模型探活失败（可能是该账号不可用/额度不足）"
            )

    from aistudio_api.infrastructure.gateway.model_defaults import (
        resolve_model_token_limits,
    )

    rows: list[dict[str, object]] = []
    for item in models:
        model_id = str(item.get("id") or item.get("name") or "").removeprefix("models/")
        if not model_id:
            continue
        def_in, def_out = resolve_model_token_limits(model_id)
        raw_in = item.get("inputTokenLimit")
        raw_out = item.get("outputTokenLimit")
        in_limit = (
            int(raw_in)
            if isinstance(raw_in, (int, float))
            and not isinstance(raw_in, bool)
            and int(raw_in) > 0
            else def_in
        )
        out_limit = (
            int(raw_out)
            if isinstance(raw_out, (int, float))
            and not isinstance(raw_out, bool)
            and int(raw_out) > 0
            else def_out
        )
        variants_list = [
            f"{model_id}-{suffix}"
            for suffix, _, _ in supported_channels_for_model(model_id)
        ]
        supported_t_levels, default_t_level, t_source = (
            model_discovery.get_supported_thinking_levels(model_id, model_info=item)
        )
        rows.append(
            {
                "id": model_id,
                "displayName": item.get("displayName") or model_id,
                "chat": is_chat_model(model_id),
                "input_limit": in_limit,
                "output_limit": out_limit,
                "tier": item.get("tier") or item.get("requiredTier"),
                "probe": replies.get(model_id) if probe else None,
                "variants": variants_list,
                "thinking_levels": supported_t_levels,
                "default_thinking_level": default_t_level,
                "thinking_levels_source": t_source,
            }
        )
    account = (
        runtime_state.account_service.get_active_account()
        if runtime_state.account_service is not None
        else None
    )
    return {
        "ok": True,
        "count": len(rows),
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        "source": "fallback"
        if model_discovery.is_fallback
        else ("upstream" if refresh else "cache"),
        "probed": bool(probe),
        "account": {
            "id": getattr(account, "id", None),
            "email": getattr(account, "email", None),
            "auth_user": getattr(account, "auth_user", None),
            "tier": getattr(account, "tier", None),
        },
        "warnings": warnings,
        "models": rows,
    }


@protected_router.get("/pool/cookies")
async def pool_cookies(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """Cookie 保活状态：上次续期时间、每个账号 Cookie 年龄与最近结果。"""
    from aistudio_api.application import cookie_keepalive
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cookie_keepalive,
    )

    service = runtime_state.account_service
    accounts = service.list_accounts() if service is not None else []
    snap = cookie_keepalive.snapshot(accounts)
    return {"config": get_configured_cookie_keepalive(), **snap}


@protected_router.put("/pool/cookies")
async def pool_cookies_update(
    payload: dict[str, object] = Body(default_factory=dict),
) -> dict[str, object]:
    """自由修改 Cookie 续期参数：enabled / interval_minutes（1-240）/ refresh_on_expired / allow_direct_rotate。"""
    from aistudio_api.application import cookie_keepalive
    from aistudio_api.infrastructure.gateway.model_defaults import (
        set_cookie_keepalive,
    )

    allowed = {
        "enabled",
        "interval_minutes",
        "refresh_on_expired",
        "allow_direct_rotate",
        "browser_mode",
        "browser_interval_minutes",
        "extension_interval_minutes",
    }
    unknown = set(payload) - allowed
    if unknown:
        raise HTTPException(400, detail=f"不支持的字段: {', '.join(sorted(unknown))}")
    if "allow_direct_rotate" in payload and not isinstance(
        payload.get("allow_direct_rotate"), bool
    ):
        raise HTTPException(400, detail="allow_direct_rotate 必须是布尔值 (true / false)")
    interval = payload.get("interval_minutes")
    if interval is not None and (
        not isinstance(interval, (int, float))
        or isinstance(interval, bool)
        or not 1 <= float(interval) <= 240
    ):
        raise HTTPException(400, detail="interval_minutes 必须是 1~240 的数字（分钟）")
    b_interval = payload.get("browser_interval_minutes")
    if b_interval is not None and (
        not isinstance(b_interval, (int, float))
        or isinstance(b_interval, bool)
        or not 3 <= float(b_interval) <= 720
    ):
        raise HTTPException(
            400, detail="browser_interval_minutes 必须是 3~720 的数字（分钟）"
        )
    mode = payload.get("browser_mode")
    if mode is not None and str(mode) not in ("hidden", "headless", "off"):
        raise HTTPException(400, detail="browser_mode 只能是 hidden / headless / off")

    effective_payload = dict(payload)
    extension_disabled = False
    if payload.get("allow_direct_rotate") is True:
        # 开启纯 VPS 无人值守直连续期：自动禁用扩展保活，防止双端同时轮换触发风控登出
        effective_payload["browser_mode"] = "off"
        extension_disabled = True

    cfg = set_cookie_keepalive(effective_payload)
    from aistudio_api.infrastructure.browser import extension_bridge

    if extension_disabled:
        with contextlib.suppress(Exception):
            extension_bridge.set_extension_consent("declined")

    cookie_keepalive.notify_config_changed()
    extension_bridge.notify_config_changed()
    logger.info(
        "Cookie 续期参数已更新: enabled=%s, interval=%s 分钟, ext_interval=%s 分钟, allow_direct_rotate=%s, extension_disabled=%s",
        cfg.get("enabled"),
        cfg.get("interval_minutes"),
        cfg.get("extension_interval_minutes"),
        cfg.get("allow_direct_rotate"),
        extension_disabled,
    )
    return {
        "ok": True,
        "config": cfg,
        "extension_disabled": extension_disabled,
        "status": cookie_keepalive.snapshot(),
    }


@protected_router.post("/pool/cookies/refresh")
async def pool_cookies_refresh(
    account_ids: list[str] | None = Body(default=None),
) -> dict[str, object]:
    """立刻给所有（或指定）账号续期一次 Cookie。"""
    from aistudio_api.application import cookie_keepalive

    return await cookie_keepalive.refresh_all(
        reason="manual",
        only_ids=account_ids or None,
        force=bool(account_ids),
    )


@protected_router.get("/pool/activity")
async def pool_activity(limit: int = 100) -> dict[str, object]:
    """实时调用活动：进行中数量 + 最近记录（时间/模型/方式/结果/token/耗时）。"""
    from aistudio_api.infrastructure.utils import activity_log

    return activity_log.snapshot(limit=limit)


@protected_router.delete("/pool/activity")
async def pool_activity_clear() -> dict[str, object]:
    from aistudio_api.infrastructure.utils import activity_log

    cleared = activity_log.clear()
    logger.info("已清空调用活动记录: count=%d", cleared)
    return {"ok": True, "cleared": cleared}


@protected_router.get("/pool/logs")
async def pool_logs(limit: int = 200, level: str | None = None) -> dict[str, object]:
    """实时后端运行日志（含启动、请求、Cookie 同步、告警与错误）。"""
    from aistudio_api.infrastructure.utils.logger import (
        get_log_level,
        get_recent_logs,
    )

    items = get_recent_logs(limit=limit, level=level)
    return {
        "level": get_log_level(),
        "count": len(items),
        "items": items,
    }


@protected_router.delete("/pool/logs")
async def pool_logs_clear() -> dict[str, object]:
    from aistudio_api.infrastructure.utils.logger import clear_recent_logs

    cleared = clear_recent_logs()
    return {"ok": True, "cleared": cleared}


@protected_router.get("/pool/access-audit")
async def pool_access_audit(
    limit: int = 150,
    decision: str | None = None,
    scope: str | None = None,
    q: str | None = None,
) -> dict[str, object]:
    """返回最近访问拦截与通过记录（含来源 IP、精确拦截/通过时间、范围与原因）。"""
    from aistudio_api.infrastructure.utils import access_audit

    items = access_audit.list_access_events(
        limit=limit,
        decision=decision,
        scope=scope,
        query=q,
    )
    return {
        "items": items,
        **access_audit.summary(),
    }


@protected_router.delete("/pool/access-audit")
async def pool_access_audit_clear() -> dict[str, object]:
    """清空访问拦截/通过审计记录。"""
    from aistudio_api.infrastructure.utils import access_audit

    cleared = access_audit.clear_access_events()
    logger.info("已清空访问拦截/通过记录: count=%d", cleared)
    return {"ok": True, "cleared": cleared}


@protected_router.get("/pool/model-quotas")
async def pool_model_quotas(
    runtime_state: RuntimeState = Depends(get_runtime_state),
    chat_only: bool = False,
) -> dict[str, object]:
    """汇总号池内所有可用模型（按原名模型聚合）今日的剩余次数 / 总额度进度条数据（供首页直接展示）。"""
    from aistudio_api.application.account_rotator import get_quota_reset_info
    from aistudio_api.application.enhancements import (
        MODEL_CATEGORIES,
        MODEL_CATEGORY_LABELS,
        classify_model_category,
        is_chat_model,
        split_model_flags,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_model_catalog,
        resolve_tier_quota_limits,
    )
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    model_catalog = get_configured_model_catalog()
    raw_dis_cats = model_catalog.get("disabled_categories")
    disabled_categories = {
        str(x).strip().lower()
        for x in (raw_dis_cats if isinstance(raw_dis_cats, list) else ())
    }
    raw_dis_models = model_catalog.get("disabled_models")
    disabled_models = {
        str(x).strip().lower()
        for x in (raw_dis_models if isinstance(raw_dis_models, list) else ())
    }
    raw_dis_vars = model_catalog.get("disabled_variants")
    disabled_variants_map = raw_dis_vars if isinstance(raw_dis_vars, dict) else {}
    raw_thinking_vars = model_catalog.get("enabled_thinking_variants")
    enabled_thinking_map = (
        raw_thinking_vars if isinstance(raw_thinking_vars, dict) else {}
    )
    raw_image_defaults = model_catalog.get("image_defaults")
    image_defaults_map = (
        raw_image_defaults if isinstance(raw_image_defaults, dict) else {}
    )
    raw_image_vars = model_catalog.get("enabled_image_variants")
    enabled_image_map = raw_image_vars if isinstance(raw_image_vars, dict) else {}

    service = runtime_state.account_service
    rotator = runtime_state.rotator
    client = getattr(runtime_state, "client", None)
    session = client.session if client is not None else None

    accounts = service.list_accounts() if service is not None else []
    all_stats = rotator.get_all_stats() if rotator is not None else {}

    discovered = await model_discovery.get_models(session=session, force_refresh=False)
    model_entries: list[dict[str, object]] = []
    seen_ids: set[str] = set()
    for item in discovered:
        raw_mid = str(item.get("id") or item.get("name") or "").removeprefix("models/")
        mid, _, _ = split_model_flags(raw_mid)
        mid = mid or raw_mid
        if not mid or mid in seen_ids:
            continue
        is_chat = is_chat_model(mid)
        if chat_only and not is_chat:
            continue
        seen_ids.add(mid)
        model_entries.append(
            {
                "id": mid,
                "displayName": str(item.get("displayName") or mid),
                "chat": is_chat,
                "_raw_item": item,
            }
        )

    # 若上游列表尚未拉取到，兜底展示号池已发生过调用的原名模型
    if not model_entries:
        for st in all_stats.values():
            today_models = st.get("today_models")
            if not isinstance(today_models, dict):
                continue
            for raw_mid in today_models:
                mid, _, _ = split_model_flags(str(raw_mid).removeprefix("models/"))
                mid = mid or str(raw_mid).removeprefix("models/")
                if not mid or mid in seen_ids:
                    continue
                is_chat = is_chat_model(mid)
                if chat_only and not is_chat:
                    continue
                seen_ids.add(mid)
                model_entries.append({"id": mid, "displayName": mid, "chat": is_chat})

    active_accounts = [
        acc
        for acc in accounts
        if acc.enabled and not getattr(acc, "needs_verification", False)
    ]

    cards: list[dict[str, object]] = []
    for m in model_entries:
        mid = str(m["id"])
        req_tiers = sorted(model_discovery.get_required_tiers(mid))
        total_quota = 0
        used_requests = 0
        remaining_requests = 0
        total_tokens = 0
        eligible_count = 0
        available_count = 0
        cooling_count = 0
        account_details: list[dict[str, object]] = []

        for acc in active_accounts:
            st = all_stats.get(acc.id, {})
            if st.get("session_expired"):
                continue
            tier = getattr(acc, "tier", "Free") or "Free"
            if not model_discovery.is_model_allowed_for_tier(mid, tier):
                continue
            eligible_count += 1
            limits = resolve_tier_quota_limits(tier, mid)
            acc_quota = max(1, int(limits.daily_limit))

            today_models = st.get("today_models")
            m_usage = (
                today_models.get(mid)
                if isinstance(today_models, dict)
                and isinstance(today_models.get(mid), dict)
                else {}
            )
            acc_used = int(m_usage.get("requests") or 0)
            acc_tokens = int(m_usage.get("total_tokens") or 0)
            acc_cd = int(m_usage.get("cooldown_remaining") or 0)
            acc_rem = 0 if acc_cd > 0 else max(0, acc_quota - acc_used)

            total_quota += acc_quota
            used_requests += acc_used
            total_tokens += acc_tokens
            if acc_cd > 0 or acc_rem <= 0:
                cooling_count += 1
            else:
                available_count += 1
                remaining_requests += acc_rem

            account_details.append(
                {
                    "id": acc.id,
                    "email": acc.email or acc.name,
                    "auth_user": acc.auth_user,
                    "tier": tier,
                    "used": acc_used,
                    "quota": acc_quota,
                    "remaining": acc_rem,
                    "cooldown": acc_cd,
                }
            )

        remain_pct = (
            round((remaining_requests / max(1, total_quota)) * 100, 1)
            if total_quota > 0
            else 0.0
        )
        if eligible_count == 0:
            status = "locked" if req_tiers else "unavailable"
        elif available_count == 0 or remaining_requests <= 0:
            status = "cooling"
        elif remain_pct <= 20:
            status = "low"
        else:
            status = "available"

        from aistudio_api.application.enhancements import (
            get_image_model_capabilities,
            supported_channels_for_model,
            supports_anti_truncation,
        )

        category = classify_model_category(mid)
        category_label = MODEL_CATEGORY_LABELS.get(category, category)
        lower_mid = mid.lower()
        supports_at = supports_anti_truncation(mid)
        channel_keys = [suffix for suffix, _, _ in supported_channels_for_model(mid)]
        img_caps = get_image_model_capabilities(mid)
        is_image = bool(img_caps.get("is_image"))
        raw_model_item = (
            m.get("_raw_item") if isinstance(m.get("_raw_item"), dict) else None
        )
        supported_t_levels, default_t_level, t_source = (
            model_discovery.get_supported_thinking_levels(
                mid, model_info=raw_model_item
            )
        )
        supported_t_set = set(supported_t_levels)

        raw_model_dis_vars = disabled_variants_map.get(lower_mid)
        model_dis_vars = {
            str(x).strip()
            for x in (
                raw_model_dis_vars if isinstance(raw_model_dis_vars, list) else ()
            )
        }
        raw_model_thinking = enabled_thinking_map.get(lower_mid)
        model_thinking = (
            raw_model_thinking if isinstance(raw_model_thinking, dict) else {}
        )
        raw_model_img_def = image_defaults_map.get(lower_mid)
        model_img_def = raw_model_img_def if isinstance(raw_model_img_def, dict) else {}
        raw_model_img_vars = enabled_image_map.get(lower_mid)
        model_img_vars = (
            raw_model_img_vars if isinstance(raw_model_img_vars, dict) else {}
        )
        variants_enabled = {v: (v not in model_dis_vars) for v in channel_keys}
        thinking_enabled = {
            v: [
                lv
                for lv in (model_thinking.get(v) or [])
                if str(lv).strip().lower() in supported_t_set
            ]
            if isinstance(model_thinking.get(v), list)
            else []
            for v in channel_keys
        }
        image_variants_enabled = {
            v: list(model_img_vars.get(v) or [])
            if isinstance(model_img_vars.get(v), list)
            else []
            for v in channel_keys
        }

        cards.append(
            {
                "id": mid,
                "displayName": m["displayName"],
                "chat": bool(m["chat"]),
                "is_image": is_image,
                "supports_anti_truncation": supports_at,
                "image_capabilities": img_caps if is_image else None,
                "thinking_levels": supported_t_levels,
                "default_thinking_level": default_t_level,
                "thinking_levels_source": t_source,
                "category": category,
                "category_label": category_label,
                "is_4n": "neon" in lower_mid,
                "status": status,
                "total_quota": total_quota,
                "used_requests": used_requests,
                "remaining_requests": remaining_requests,
                "remain_pct": remain_pct,
                "eligible_accounts": eligible_count,
                "available_accounts": available_count,
                "cooling_accounts": cooling_count,
                "total_tokens": total_tokens,
                "required_tiers": req_tiers,
                "variants": [f"{mid}-{v}" for v in channel_keys],
                "catalog": {
                    "category_enabled": category not in disabled_categories,
                    "model_enabled": lower_mid not in disabled_models,
                    "variants_enabled": variants_enabled,
                    "thinking_enabled": thinking_enabled,
                    "image_default": {
                        "aspect_ratio": str(
                            model_img_def.get("aspect_ratio") or "auto"
                        ),
                        "image_size": str(model_img_def.get("image_size") or "auto"),
                    }
                    if is_image
                    else None,
                    "image_variants_enabled": image_variants_enabled
                    if is_image
                    else None,
                },
                "accounts": account_details,
            }
        )

    # 可用模型优先排在前面，按剩余次数/名称排序
    status_order = {
        "available": 0,
        "low": 1,
        "cooling": 2,
        "locked": 3,
        "unavailable": 4,
    }
    cards.sort(
        key=lambda c: (
            status_order.get(str(c["status"]), 9),
            -int(str(c["remaining_requests"])),
            str(c["id"]),
        )
    )

    cat_counts: dict[str, int] = {}
    cat_avail: dict[str, int] = {}
    for card in cards:
        ckey = str(card["category"])
        cat_counts[ckey] = cat_counts.get(ckey, 0) + 1
        if card["status"] in ("available", "low"):
            cat_avail[ckey] = cat_avail.get(ckey, 0) + 1

    categories = [
        {
            "key": cat["key"],
            "label": cat["label"],
            "description": cat["description"],
            "enabled": cat["key"] not in disabled_categories,
            "model_count": cat_counts.get(cat["key"], 0),
            "available_count": cat_avail.get(cat["key"], 0),
        }
        for cat in MODEL_CATEGORIES
        if cat_counts.get(cat["key"], 0) > 0
    ]

    return {
        "ok": True,
        "count": len(cards),
        "quota_reset": get_quota_reset_info(),
        "categories": categories,
        "model_catalog": model_catalog,
        "models": cards,
    }


@protected_router.get("/pool/errors")
async def pool_errors(limit: int = 100, status: int | None = None) -> dict[str, object]:
    """最近报错记录：完整保留状态码、上游原始消息、账号、路径、堆栈片段。"""
    from aistudio_api.infrastructure.utils import error_log

    return {
        "items": error_log.list_errors(limit=limit, status=status),
        **error_log.summary(),
    }


@protected_router.get("/pool/errors/{error_id}")
async def pool_error_detail(error_id: str) -> dict[str, object]:
    from aistudio_api.infrastructure.utils import error_log

    item = error_log.get_error(error_id)
    if item is None:
        raise HTTPException(404, detail=f"未找到报错记录: {error_id}")
    return item


@protected_router.delete("/pool/errors")
async def pool_errors_clear() -> dict[str, object]:
    from aistudio_api.infrastructure.utils import error_log

    cleared = error_log.clear_errors()
    logger.info("已清空报错记录: count=%d", cleared)
    return {"ok": True, "cleared": cleared}


@protected_router.get("/pool/quota-reset")
async def get_pool_quota_reset() -> dict[str, object]:
    """读取每日额度刷新时刻配置。"""
    from aistudio_api.application.account_rotator import get_quota_reset_info

    return get_quota_reset_info()


class EnhancementsUpdateRequest(BaseModel):
    anti_truncation: dict[str, object] | None = None
    fake_stream: dict[str, object] | None = None
    auto_retry: dict[str, object] | None = None
    cache_replay: dict[str, object] | None = None
    hide_native_thinking: dict[str, object] | None = None


class ExperimentalRoutingUpdateRequest(BaseModel):
    enabled: bool | None = None
    prefer_free_for_unassigned: bool | None = None
    same_tier_failover: bool | None = None
    independent_model_quotas: bool | None = None
    account_models: dict[str, list[str]] | None = None


class ModelCatalogUpdateRequest(BaseModel):
    disabled_categories: list[str] | None = None
    disabled_models: list[str] | None = None
    disabled_variants: dict[str, list[str]] | None = None
    enabled_thinking_variants: dict[str, dict[str, list[str]]] | None = None
    image_defaults: dict[str, dict[str, str]] | None = None
    enabled_image_variants: dict[str, dict[str, list[str]]] | None = None


@protected_router.put("/pool/model-catalog")
async def update_pool_model_catalog(
    req: ModelCatalogUpdateRequest,
) -> dict[str, object]:
    """修改客户端模型列表拉取开关配置（按分类/模型/变体/强制思考强度/图片参数），持久化到 config.yaml 并热重载。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        update_configured_model_catalog,
    )

    payload: dict[str, object] = {}
    if req.disabled_categories is not None:
        payload["disabled_categories"] = req.disabled_categories
    if req.disabled_models is not None:
        payload["disabled_models"] = req.disabled_models
    if req.disabled_variants is not None:
        payload["disabled_variants"] = req.disabled_variants
    if req.enabled_thinking_variants is not None:
        payload["enabled_thinking_variants"] = req.enabled_thinking_variants
    if req.image_defaults is not None:
        payload["image_defaults"] = req.image_defaults
    if req.enabled_image_variants is not None:
        payload["enabled_image_variants"] = req.enabled_image_variants
    try:
        updated = update_configured_model_catalog(payload)
    except ValueError as e:
        raise HTTPException(400, detail=f"配置校验失败: {e}") from e
    logger.info(
        "已更新客户端模型拉取控制: disabled_categories=%d, disabled_models=%d, thinking_models=%d",
        len(updated.get("disabled_categories", [])),  # type: ignore[arg-type]
        len(updated.get("disabled_models", [])),  # type: ignore[arg-type]
        len(updated.get("enabled_thinking_variants", {})),  # type: ignore[arg-type]
    )
    return {"ok": True, "model_catalog": updated}


@protected_router.get("/pool/enhancements")
async def get_pool_enhancements() -> dict[str, object]:
    """读取网关增强能力配置（抗截断 / 假流式 / 自动重试 / 断连缓存回放）与模型名兼容表。"""
    from aistudio_api.application.cache_replay import get_replay_cache_stats
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_enhancements,
        get_configured_model_aliases,
    )

    return {
        "enhancements": get_configured_enhancements(),
        "model_aliases": get_configured_model_aliases(),
        "cache_replay_stats": get_replay_cache_stats(),
    }


@protected_router.put("/pool/enhancements")
async def update_pool_enhancements(
    req: EnhancementsUpdateRequest,
) -> dict[str, object]:
    """修改网关增强能力配置并热重载（写入 config.yaml）。"""
    from aistudio_api.application.cache_replay import (
        clear_all_replay_caches,
        get_replay_cache_stats,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import (
        CONFIG_FILE_LOCK,
        get_configured_enhancements,
        validate_config_sections,
    )

    config_path = _resolve_config_path(None)
    with CONFIG_FILE_LOCK:
        parsed = _load_config_dict_for_write_http(config_path)
        current = get_configured_enhancements()
        enh: dict[str, object] = {}
        for section, base in current.items():
            enh[section] = dict(base) if isinstance(base, dict) else base
        if req.anti_truncation:
            at = enh.get("anti_truncation")
            at_dict = dict(at) if isinstance(at, dict) else {}
            at_dict.update(req.anti_truncation)
            enh["anti_truncation"] = at_dict
        if req.fake_stream:
            fs = enh.get("fake_stream")
            fs_dict = dict(fs) if isinstance(fs, dict) else {}
            fs_dict.update(req.fake_stream)
            enh["fake_stream"] = fs_dict
        if req.auto_retry is not None:
            ar = enh.get("auto_retry")
            ar_dict = dict(ar) if isinstance(ar, dict) else {}
            ar_dict.update(req.auto_retry)
            enh["auto_retry"] = ar_dict
        if req.cache_replay is not None:
            cr = enh.get("cache_replay")
            cr_dict = dict(cr) if isinstance(cr, dict) else {}
            cr_dict.update(req.cache_replay)
            enh["cache_replay"] = cr_dict
        if req.hide_native_thinking is not None:
            hnt = enh.get("hide_native_thinking")
            hnt_dict = dict(hnt) if isinstance(hnt, dict) else {}
            hnt_dict.update(req.hide_native_thinking)
            enh["hide_native_thinking"] = hnt_dict
        parsed["enhancements"] = enh
        try:
            validate_config_sections(parsed)
        except ValueError as e:
            raise HTTPException(400, detail=f"配置校验失败: {e}") from e

        atomic_write_text(
            config_path,
            yaml.safe_dump(parsed, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
        invalidate_config_cache()
    at_cfg = enh.get("anti_truncation")
    fs_cfg = enh.get("fake_stream")
    ar_cfg = enh.get("auto_retry")
    cr_cfg = enh.get("cache_replay")
    hnt_cfg = enh.get("hide_native_thinking")
    if isinstance(cr_cfg, dict) and not cr_cfg.get("enabled", False):
        clear_all_replay_caches()
    logger.info(
        "已更新增强配置: anti_truncation=%s, fake_stream=%s, auto_retry=%s(%s), cache_replay=%s(ttl=%ss,max=%s), hide_native_thinking=%s",
        at_cfg.get("enabled") if isinstance(at_cfg, dict) else "?",
        fs_cfg.get("enabled") if isinstance(fs_cfg, dict) else "?",
        ar_cfg.get("enabled") if isinstance(ar_cfg, dict) else "?",
        ar_cfg.get("max_retries") if isinstance(ar_cfg, dict) else "?",
        cr_cfg.get("enabled") if isinstance(cr_cfg, dict) else "?",
        cr_cfg.get("ttl_seconds") if isinstance(cr_cfg, dict) else "?",
        cr_cfg.get("max_entries") if isinstance(cr_cfg, dict) else "?",
        hnt_cfg.get("enabled") if isinstance(hnt_cfg, dict) else "?",
    )
    return {
        "ok": True,
        "enhancements": enh,
        "cache_replay_stats": get_replay_cache_stats(),
    }


@protected_router.get("/pool/experimental-routing")
async def get_pool_experimental_routing(
    refresh: bool = False,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """读取实验性智能切号与模型专号路由配置、账号清单与直接拉取的模型本名列表（不含变体）。"""
    from aistudio_api.application.enhancements import is_chat_model, split_model_flags
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_experimental_routing,
        normalize_model_name,
    )
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    routing = get_configured_experimental_routing()
    raw_am = routing.get("account_models")
    account_models: dict[str, list[str]] = raw_am if isinstance(raw_am, dict) else {}

    rotator_stats: dict[str, dict[str, object]] = (
        runtime_state.rotator.get_all_stats() if runtime_state.rotator else {}
    )
    accounts_list: list[dict[str, object]] = []
    hidden_disabled_count = 0
    if runtime_state.account_service is not None:
        for acc in runtime_state.account_service.list_accounts():
            if not acc.enabled:
                hidden_disabled_count += 1
                continue
            st = rotator_stats.get(acc.id, {})
            today_models = st.get("today_models") if isinstance(st, dict) else {}
            accounts_list.append(
                {
                    "id": acc.id,
                    "name": acc.name,
                    "email": acc.email,
                    "auth_user": acc.auth_user,
                    "tier": acc.tier,
                    "enabled": acc.enabled,
                    "assigned_models": list(account_models.get(acc.id, [])),
                    "today_models": (
                        today_models if isinstance(today_models, dict) else {}
                    ),
                }
            )

    seen_models: set[str] = set()
    available_models: list[dict[str, object]] = []
    client = getattr(runtime_state, "client", None)
    session = client.session if client is not None else None
    try:
        discovered = await model_discovery.get_models(
            session=session, force_refresh=refresh
        )
    except Exception:
        discovered = []

    def _add_base_model(raw_mid: str, display_name: str | None = None) -> None:
        cleaned = str(raw_mid or "").strip().removeprefix("models/")
        base_id, _, _ = split_model_flags(cleaned)
        norm_id = normalize_model_name(base_id or cleaned)
        if not norm_id or norm_id in seen_models:
            return
        seen_models.add(norm_id)
        req_tiers = sorted(model_discovery.get_required_tiers(norm_id) or ())
        available_models.append(
            {
                "id": norm_id,
                "displayName": str(display_name or norm_id),
                "chat": is_chat_model(norm_id),
                "required_tiers": req_tiers,
            }
        )

    for item in discovered:
        if not isinstance(item, dict):
            continue
        raw_id = str(item.get("id") or item.get("name") or "")
        disp = str(item.get("displayName") or "").strip() or None
        _add_base_model(raw_id, disp)

    # 兜底补齐号池今日已调用过的原名模型
    for st in rotator_stats.values():
        today_models = st.get("today_models") if isinstance(st, dict) else None
        if isinstance(today_models, dict):
            for raw_mid in today_models:
                _add_base_model(str(raw_mid))

    # 补齐已分配但暂未出现在发现列表中的模型本名
    for mlist in account_models.values():
        for mid in mlist:
            _add_base_model(mid)

    return {
        "routing": routing,
        "accounts": accounts_list,
        "hidden_disabled_count": hidden_disabled_count,
        "available_models": available_models,
    }


@protected_router.put("/pool/experimental-routing")
async def update_pool_experimental_routing(
    req: ExperimentalRoutingUpdateRequest,
) -> dict[str, object]:
    """保存实验性智能切号与模型专号路由配置（写入 config.yaml 的 rotator.experimental_routing 并热重载）。"""
    from aistudio_api.application.enhancements import split_model_flags
    from aistudio_api.infrastructure.gateway.model_defaults import (
        CONFIG_FILE_LOCK,
        get_configured_experimental_routing,
        normalize_model_name,
        validate_config_sections,
    )

    config_path = _resolve_config_path(None)
    with CONFIG_FILE_LOCK:
        parsed = _load_config_dict_for_write_http(config_path)

        rot = parsed.get("rotator")
        if not isinstance(rot, dict):
            rot = {}
            parsed["rotator"] = rot

        current = get_configured_experimental_routing()
        merged: dict[str, object] = {
            "enabled": bool(current.get("enabled", False))
            if req.enabled is None
            else bool(req.enabled),
            "prefer_free_for_unassigned": bool(
                current.get("prefer_free_for_unassigned", True)
            )
            if req.prefer_free_for_unassigned is None
            else bool(req.prefer_free_for_unassigned),
            "same_tier_failover": bool(current.get("same_tier_failover", True))
            if req.same_tier_failover is None
            else bool(req.same_tier_failover),
            "independent_model_quotas": bool(
                current.get("independent_model_quotas", True)
            )
            if req.independent_model_quotas is None
            else bool(req.independent_model_quotas),
        }
        raw_am = (
            current.get("account_models", {})
            if req.account_models is None
            else req.account_models
        )
        cleaned_am: dict[str, list[str]] = {}
        if isinstance(raw_am, dict):
            for aid, mlist in raw_am.items():
                clean_aid = str(aid or "").strip()
                if not clean_aid or not isinstance(mlist, list):
                    continue
                deduped: list[str] = []
                seen: set[str] = set()
                for item in mlist:
                    cleaned = str(item or "").strip().removeprefix("models/")
                    base_id, _, _ = split_model_flags(cleaned)
                    norm = normalize_model_name(base_id or cleaned)
                    if norm and norm not in seen:
                        seen.add(norm)
                        deduped.append(norm)
                if deduped:
                    cleaned_am[clean_aid] = deduped
        merged["account_models"] = cleaned_am
        rot["experimental_routing"] = merged

        try:
            validate_config_sections(parsed)
        except ValueError as e:
            raise HTTPException(400, detail=f"配置校验失败: {e}") from e

        atomic_write_text(
            config_path,
            yaml.safe_dump(parsed, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
        invalidate_config_cache()
    saved = get_configured_experimental_routing()
    logger.info(
        "已更新实验性切号配置: enabled=%s, prefer_free=%s, same_tier=%s, independent=%s, assigned_accounts=%d",
        saved.get("enabled"),
        saved.get("prefer_free_for_unassigned"),
        saved.get("same_tier_failover"),
        saved.get("independent_model_quotas"),
        len(cleaned_am),
    )
    return {"ok": True, "routing": saved}


@protected_router.put("/pool/quota-reset")
async def update_pool_quota_reset(req: QuotaResetUpdateRequest) -> dict[str, object]:
    """修改每日额度刷新时刻（写入 config.yaml 的 rotator.quota_reset 并热重载）。"""
    from zoneinfo import ZoneInfo

    from aistudio_api.application.account_rotator import get_quota_reset_info
    from aistudio_api.infrastructure.gateway.model_defaults import (
        CONFIG_FILE_LOCK,
        get_configured_quota_reset,
        validate_config_sections,
    )

    current = get_configured_quota_reset()
    tz_name = (req.timezone or str(current.get("timezone") or "Asia/Shanghai")).strip()
    hour = int(current.get("hour", 16) if req.hour is None else req.hour)
    minute = int(current.get("minute", 0) if req.minute is None else req.minute)

    try:
        ZoneInfo(tz_name)
    except Exception as e:
        raise HTTPException(400, detail=f"无效的 IANA 时区: {tz_name}") from e
    if not 0 <= hour <= 23:
        raise HTTPException(400, detail="hour 必须在 0~23 之间")
    if not 0 <= minute <= 59:
        raise HTTPException(400, detail="minute 必须在 0~59 之间")

    config_path = _resolve_config_path(None)
    with CONFIG_FILE_LOCK:
        parsed = _load_config_dict_for_write_http(config_path)
        rotator_cfg = parsed.get("rotator")
        if not isinstance(rotator_cfg, dict):
            rotator_cfg = {}
        rotator_cfg["quota_reset"] = {
            "timezone": tz_name,
            "hour": hour,
            "minute": minute,
        }
        parsed["rotator"] = rotator_cfg
        try:
            validate_config_sections(parsed)
        except ValueError as e:
            raise HTTPException(400, detail=f"配置校验失败: {e}") from e

        atomic_write_text(
            config_path,
            yaml.safe_dump(parsed, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
        invalidate_config_cache()
    logger.info("已更新每日额度刷新时刻: timezone=%s, %02d:%02d", tz_name, hour, minute)
    return {"ok": True, **get_quota_reset_info()}


@protected_router.post("/pool/bulk")
async def pool_bulk_action(
    req: PoolBulkRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """号池批量操作：启用 / 停用 / 删除 / 清除冷却。"""
    rotator = runtime_state.rotator
    service = runtime_state.account_service
    if rotator is None or service is None:
        raise HTTPException(503, detail="账号服务未初始化")

    action = (req.action or "").strip().lower()
    ids = [a for a in req.account_ids if a]
    if action in ("enable", "disable", "delete") and not ids:
        raise HTTPException(400, detail="该操作需要提供 account_ids")

    affected: list[str] = []
    if action in ("enable", "disable"):
        enabled = action == "enable"
        for acc_id in ids:
            updated = service.toggle_account_enabled(acc_id, enabled)
            if updated is not None:
                affected.append(acc_id)
                if enabled:
                    rotator.clear_cooldown(acc_id, preserve_drip=True)
    elif action == "delete":
        active_before = service.get_active_account()
        active_before_id = active_before.id if active_before is not None else None
        active_deleted = False
        for acc_id in ids:
            if service.delete_account(acc_id):
                if acc_id == active_before_id:
                    active_deleted = True
                rotator.remove_account(acc_id)
                affected.append(acc_id)
        if active_deleted:
            gateway_session = (
                runtime_state.client.session if runtime_state.client else None
            )
            if gateway_session is not None:
                from aistudio_api.application.account_orchestrator import (
                    failover_after_delete_locked,
                )

                await failover_after_delete_locked(
                    account_svc=service,
                    session=gateway_session,
                )
            else:
                healthy = next(
                    (
                        a
                        for a in service.list_accounts()
                        if a.enabled and not getattr(a, "needs_verification", False)
                    ),
                    None,
                )
                if healthy is not None:
                    service.set_active_account(healthy.id)
    elif action in ("clear_cooldown", "reset"):
        if ids:
            for acc_id in ids:
                rotator.clear_cooldown(acc_id, model=req.model, reset_network=True)
                affected.append(acc_id)
        else:
            rotator.clear_all_cooldowns(reset_network=True)
            affected = [a.id for a in service.list_accounts()]
    else:
        raise HTTPException(
            400, detail="不支持的操作，仅支持 enable/disable/delete/clear_cooldown"
        )

    return {
        "ok": True,
        "action": action,
        "affected": len(affected),
        "account_ids": affected,
        "accounts": rotator.get_all_stats(),
    }


@protected_router.post("/pool/import")
async def pool_import(
    req: PoolImportRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """号池批量导入：一次粘贴多段 Google Cookie，每段建成一个账号。"""
    import secrets

    from aistudio_api.infrastructure.account.cookie_parser import (
        check_login_cookies,
        parse_cookie_string,
    )

    service = runtime_state.account_service
    if service is None:
        raise HTTPException(503, detail="账号服务未初始化")

    blocks = split_cookie_blocks(req.content)
    if not blocks:
        raise HTTPException(400, detail="未解析到任何 Cookie 内容")

    prefix = (req.name_prefix or "Google Account").strip() or "Google Account"
    group = (req.group or "default").strip() or "default"
    created: list[dict[str, object]] = []
    failed: list[dict[str, object]] = []
    warnings: list[dict[str, object]] = []
    had_active = service.get_active_account() is not None

    for index, block in enumerate(blocks, start=1):
        storage_state = parse_cookie_string(block)
        cookie_list = storage_state.get("cookies")
        if not isinstance(cookie_list, list) or not cookie_list:
            failed.append({"index": index, "reason": "未解析到有效 cookie 字段"})
            continue
        cookie_dict = {
            str(item.get("name") or ""): str(item.get("value") or "")
            for item in cookie_list
            if isinstance(item, dict) and item.get("name")
        }
        # 去重：同一登录会话（SAPISID/SID 锚点相同）只更新，不重复建号
        if req.dedupe and cookie_dict:
            from aistudio_api.infrastructure.account.cookie_parser import (
                compute_session_anchor,
                load_cookies_from_auth_file,
                probe_google_accounts_infinite,
            )

            anchor = compute_session_anchor(cookie_dict)
            if anchor:
                matched_existing = [
                    existing
                    for existing in service.list_accounts()
                    if (
                        (path := service.get_account_auth_path(existing.id)) is not None
                        and compute_session_anchor(load_cookies_from_auth_file(path))
                        == anchor
                    )
                ]
                if matched_existing:
                    # 优先选一个已启用的账号做锚点回写；update_account_cookies 会把同源兄弟全部同步更新
                    target_acc = next(
                        (a for a in matched_existing if a.enabled), matched_existing[0]
                    )
                    synced_ids = service.update_account_cookies(
                        account_id=target_acc.id,
                        new_cookies=cookie_dict,
                        rotated_at=time.time(),
                    )
                    # 同步解除登录态失效锁定并保留已有 429 额度冷却
                    if runtime_state.rotator is not None:
                        for sid in {target_acc.id, *synced_ids}:
                            runtime_state.rotator.clear_cooldown(
                                sid, preserve_drip=True
                            )
                    created.append(
                        {
                            "id": target_acc.id,
                            "name": target_acc.name,
                            "index": index,
                            "verdict": "updated",
                            "verdict_note": f"同一登录会话，已同步更新 {len({target_acc.id, *synced_ids})} 个账号 Cookie",
                        }
                    )
                    continue

            # 首次由浏览器扩展/单块导入且带 dedupe 时：先尝试自动探活多账号 (u/0..u/N)
            # 这样新导入的号也能自动带上邮箱、订阅等级和全部多登子账号，而不是建出 email=null 的单号
            try:
                probed = await probe_google_accounts_infinite(cookie_dict)
            except Exception:
                probed = []
            if probed:
                import secrets as _secrets

                cid = f"cookie_{_secrets.token_hex(4)}"
                metas = service.batch_import_accounts(
                    probed_list=probed,
                    storage_state=storage_state,
                    prefix=prefix,
                    cookie_id=cid,
                )
                for meta in metas:
                    if group and meta.group != group:
                        service.update_account_group(meta.id, group)
                    if runtime_state.rotator is not None:
                        runtime_state.rotator.add_account(meta.id)
                        runtime_state.rotator.clear_cooldown(
                            meta.id, preserve_drip=True
                        )
                    created.append(
                        {
                            "id": meta.id,
                            "name": meta.name,
                            "index": index,
                            "verdict": "alive",
                            "verdict_note": f"自动识别 u/{meta.auth_user} ({meta.email or '未知邮箱'}, {meta.tier})",
                        }
                    )
                continue
        check = check_login_cookies(cookie_dict)
        if not check["ok"]:
            warnings.append(
                {
                    "index": index,
                    "missing": check["missing"],
                    "recommended": check["recommended"],
                    "message": "缺少核心登录 Cookie: " + "、".join(check["missing"]),
                }
            )
        # 导入前先探活：区分「Cookie 有效」和「导进来了但这套已经废了」
        verdict = "unknown"
        verdict_note = None
        if req.verify and cookie_dict:
            from aistudio_api.infrastructure.account.cookie_parser import (
                probe_aistudio_session,
            )

            try:
                alive, note = await probe_aistudio_session(cookie_dict)
                verdict = "alive" if alive else "dead"
                verdict_note = note
            except Exception as exc:
                verdict_note = str(exc)
        try:
            account = service.save_account_from_cookies(
                name=f"{prefix} #{index}",
                email=None,
                storage_state=storage_state,
                auth_user="0",
                cookie_id=f"cookie_{secrets.token_hex(4)}",
                tier="Free",
                group=group,
            )
        except Exception as e:  # 单个账号失败不影响整批导入
            failed.append({"index": index, "reason": str(e)})
            continue
        rotator = runtime_state.rotator
        if rotator is not None:
            rotator.add_account(account.id)
        created.append(
            {
                "id": account.id,
                "name": account.name,
                "index": index,
                "verdict": verdict,
                "verdict_note": verdict_note,
            }
        )
        if verdict == "dead":
            warnings.append(
                {
                    "index": index,
                    "missing": [],
                    "recommended": [],
                    "message": (
                        "这套 Cookie 当前已失效（Google 侧会话判废）。"
                        "请在该浏览器里打开 AI Studio 刷新一下，用 Cookie-Editor 重新导出后再导入。"
                    ),
                }
            )

    client = runtime_state.client
    if created and not had_active and client is not None and client.session is not None:
        from aistudio_api.application.account_orchestrator import (
            activate_account_locked,
        )

        first_id = str(created[0]["id"])
        try:
            await activate_account_locked(
                first_id,
                account_svc=service,
                session=client.session,
                require_enabled=True,
            )
        except Exception as e:
            logger.warning("号池导入后激活首个账号失败: %s", e)

    # 后台补齐新导入账号的邮箱与订阅等级（不阻塞响应）
    new_ids = [
        str(item["id"])
        for item in created
        if item.get("verdict") not in ("updated",) and item.get("id")
    ]
    if new_ids:
        import asyncio as _asyncio

        async def _enrich_imported(ids: list[str]) -> None:
            from aistudio_api.infrastructure.account.cookie_parser import (
                load_cookies_from_auth_file as _load_c,
                probe_account_benefit_details as _probe_tier_details,
                probe_account_email as _probe_email,
            )

            for aid in ids:
                acc_obj = service.get_account(aid)
                apath = service.get_account_auth_path(aid)
                if not acc_obj or not apath:
                    continue
                cdict = _load_c(apath)
                if not cdict:
                    continue
                if not acc_obj.email:
                    with contextlib.suppress(Exception):
                        em = await _probe_email(
                            cdict, auth_user=acc_obj.auth_user or "0"
                        )
                        if em:
                            service.update_account_email(aid, em)
                with contextlib.suppress(Exception):
                    details = await _probe_tier_details(
                        cdict, auth_user=acc_obj.auth_user or "0", default=None
                    )
                    tier = details.get("tier")
                    if isinstance(tier, str) and tier:
                        service.update_account_tier(
                            aid,
                            tier,
                            is_trial=(
                                bool(details.get("is_trial"))
                                if details.get("is_trial") is not None
                                else None
                            ),
                        )

        enrich_task = _asyncio.create_task(_enrich_imported(new_ids))
        _BACKGROUND_TASKS.add(enrich_task)
        enrich_task.add_done_callback(_BACKGROUND_TASKS.discard)

    logger.info(
        "号池批量导入完成: 成功=%d, 失败=%d, 识别块数=%d, 缺 Cookie 提示=%d",
        len(created),
        len(failed),
        len(blocks),
        len(warnings),
    )
    return {
        "ok": True,
        "imported_count": len(created),
        "failed_count": len(failed),
        "accounts": created,
        "failed": failed,
        "warnings": warnings,
        "warning_count": len(warnings),
        "total_blocks": len(blocks),
        "pairing_note": "账号邮箱与订阅等级会在后台自动探活补齐",
    }


class ExtensionSyncRequest(BaseModel):
    cookies: list[dict[str, object]] | str | None = None
    content: str | None = None
    source_url: str | None = None
    reason: str = "extension"
    request_id: str | None = None
    extension_version: str | None = None
    browser_hint: str | None = None
    instance_id: str | None = None
    browser_label: str | None = None
    emails_map: dict[str, str] | None = None


class ExtensionReportRequest(BaseModel):
    request_id: str | None = None
    ok: bool = False
    logged_in: bool = False
    message: str | None = None
    extension_version: str | None = None
    browser_hint: str | None = None
    instance_id: str | None = None
    browser_label: str | None = None


class ExtensionImportAllRequest(BaseModel):
    stores: list[list[dict[str, object]]] | None = None
    cookies: list[dict[str, object]] | str | None = None
    name_prefix: str = "Google Account"
    group: str = "default"
    reason: str = "import_all"
    request_id: str | None = None
    extension_version: str | None = None
    browser_hint: str | None = None
    instance_id: str | None = None
    browser_label: str | None = None
    emails_map: dict[str, str] | None = None
    emails_map_store_index: int | None = None


class ExtensionTriggerRequest(BaseModel):
    account_id: str | None = None
    instance_id: str | None = None
    force_tab: bool = True
    open_browser: bool = False
    mode: str = "update_only"
    name_prefix: str = "Google Account"
    group: str = "default"
    reason: str = "manual_ui"


class BrowserProfileSettingRequest(BaseModel):
    profile_key: str
    auto_launch: bool | None = None
    display_name: str | None = None


class BrowserLaunchRequest(BaseModel):
    profile_key: str | None = None
    url: str | None = None


@public_router.post(
    "/pool/extension/sync",
    dependencies=[Depends(require_local_extension)],
)
async def pool_extension_sync(
    req: ExtensionSyncRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """接收本机浏览器扩展推送的 Google PG Cookie，严格仅更新号池已有账号（免管理密码，仅限本机直连）。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    payload: object = req.cookies if req.cookies is not None else (req.content or "")
    return await extension_bridge.sync_pool_cookies_only(
        payload,
        runtime_state=runtime_state,
        reason=req.reason,
        request_id=req.request_id,
        version=req.extension_version,
        browser_hint=req.browser_hint,
        instance_id=req.instance_id,
        browser_label=req.browser_label,
        emails_map=req.emails_map,
    )


@public_router.post(
    "/pool/extension/import-all",
    dependencies=[Depends(require_local_extension)],
)
async def pool_extension_import_all(
    req: ExtensionImportAllRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """接收本机扩展采集的全部 Cookie，自动探活并一键导入/更新全部 Google 账号（免管理密码，仅限本机直连）。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    payload: object = req.stores if req.stores is not None else (req.cookies or [])
    return await extension_bridge.import_all_from_extension(
        payload,
        runtime_state=runtime_state,
        name_prefix=req.name_prefix,
        group=req.group,
        reason=req.reason,
        request_id=req.request_id,
        version=req.extension_version,
        browser_hint=req.browser_hint,
        instance_id=req.instance_id,
        browser_label=req.browser_label,
        emails_map=req.emails_map,
        emails_map_store_index=req.emails_map_store_index,
    )


class ExtensionReloadRequest(BaseModel):
    instance_id: str | None = None
    only_mismatched: bool = True


class ExtensionRestartBrowserRequest(BaseModel):
    browser_hint: Literal["edge", "chrome", "chromium", "firefox"]
    profile_dir: str | None = None


class ExtensionConsentRequest(BaseModel):
    consent: Literal["accepted", "declined"]


@public_router.get(
    "/pool/extension/config",
    dependencies=[Depends(require_local_extension)],
)
async def pool_extension_config() -> dict[str, object]:
    """供本机扩展读取定时同步间隔与保活开关（最小信息面，不暴露任何账号或 Cookie 数据）。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cookie_keepalive,
    )

    cfg = get_configured_cookie_keepalive()
    direct_active = bool(cfg.get("allow_direct_rotate", False))
    return {
        "ok": True,
        "config": {
            "enabled": bool(cfg.get("enabled", True)) and (not direct_active),
            "direct_rotate_active": direct_active,
            "extension_interval_minutes": int(
                cfg.get("extension_interval_minutes", 30) or 30
            ),
        },
    }


@public_router.get(
    "/pool/extension/wait",
    dependencies=[Depends(require_local_extension)],
)
async def pool_extension_wait(
    request: Request,
    timeout: float = 25.0,
    version: str | None = None,
    browser: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
) -> dict[str, object]:
    """扩展后台长轮询等待热重载/配置变更/刷新指令（本机直连免密；远程须密码）。"""
    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.utils.activity_log import is_direct_local_request

    return await extension_bridge.wait_for_command(
        timeout=timeout,
        version=version,
        browser_hint=browser,
        instance_id=instance_id,
        browser_label=browser_label,
        is_local=is_direct_local_request(request),
    )


@protected_router.post("/pool/extension/reload")
async def pool_extension_reload(
    req: ExtensionReloadRequest | None = Body(default=None),
) -> dict[str, object]:
    """向在线的浏览器扩展（Chrome / Edge / Firefox）下发一键热重载指令。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    payload = req or ExtensionReloadRequest()
    return extension_bridge.request_extension_reload(
        instance_id=payload.instance_id,
        only_mismatched=payload.only_mismatched,
    )


@protected_router.post("/pool/extension/restart-browser")
async def pool_extension_restart_browser(
    req: ExtensionRestartBrowserRequest,
    request: Request,
) -> dict[str, object]:
    """为 v2.3.4 及以下旧版 Chrome / Edge / Firefox（永久安装版）执行本机温和重启（保留标签页）以加载最新扩展。"""
    import asyncio

    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.utils.activity_log import is_direct_local_request

    if not is_direct_local_request(request):
        raise HTTPException(
            403,
            detail="仅允许在本机（127.0.0.1）控制台触发浏览器安全重启",
        )
    safe_profile_dir = _validate_profile_dir_param(
        req.profile_dir, browser_hint=req.browser_hint
    )
    return await asyncio.to_thread(
        extension_bridge.restart_browser_for_legacy_extension,
        browser_hint=req.browser_hint,
        profile_dir=safe_profile_dir,
    )


@protected_router.post("/pool/extension/open-firefox-debug")
async def pool_extension_open_firefox_debug(
    request: Request,
    profile_dir: str | None = Body(default=None, embed=True),
) -> dict[str, object]:
    """仅限本机：在 Firefox 中打开 about:debugging#/runtime/this-firefox 方便标准版火狐用户点「重新载入」。"""
    import asyncio

    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.utils.activity_log import is_direct_local_request

    if not is_direct_local_request(request):
        raise HTTPException(
            403,
            detail="仅允许在本机（127.0.0.1）控制台打开本机 Firefox 调试页",
        )
    safe_profile_dir = _validate_profile_dir_param(profile_dir, browser_hint="firefox")
    return await asyncio.to_thread(
        extension_bridge.open_firefox_debug_page,
        profile_dir=safe_profile_dir,
    )


@protected_router.put("/pool/extension/consent")
async def pool_extension_consent(
    req: ExtensionConsentRequest,
) -> dict[str, object]:
    """切换扩展同步模式（accepted）与手动导入模式（declined）。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    try:
        status = extension_bridge.set_extension_consent(req.consent)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    return {"ok": True, "status": status}


@public_router.post(
    "/pool/extension/report",
    dependencies=[Depends(require_local_extension)],
)
async def pool_extension_report(
    req: ExtensionReportRequest,
) -> dict[str, object]:
    """扩展回报无法获取登录态或刷新异常（本机直连免密；远程须密码）。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    return extension_bridge.report_from_extension(
        request_id=req.request_id,
        ok=req.ok,
        logged_in=req.logged_in,
        message=req.message,
        version=req.extension_version,
        browser_hint=req.browser_hint,
        instance_id=req.instance_id,
        browser_label=req.browser_label,
    )


@protected_router.get("/pool/extension/status")
async def pool_extension_status() -> dict[str, object]:
    """查询浏览器扩展连接状态、上次同步结果与启动偏好。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    return extension_bridge.get_status()


@protected_router.get("/pool/extension/browsers")
async def pool_extension_browsers(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """列出本机所有安装了本扩展的浏览器配置文件、在线实例及名下账号。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    return extension_bridge.get_browsers_overview(runtime_state)


@protected_router.put("/pool/extension/browsers/settings")
async def pool_extension_browser_settings(
    req: BrowserProfileSettingRequest,
) -> dict[str, object]:
    """开启/关闭指定已装扩展浏览器的自动启动，或设置显示别名。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    return extension_bridge.update_browser_profile_setting(
        req.profile_key,
        auto_launch=req.auto_launch,
        display_name=req.display_name,
    )


@protected_router.post("/pool/extension/browsers/launch")
async def pool_extension_browser_launch(
    request: Request,
    req: BrowserLaunchRequest = Body(default_factory=BrowserLaunchRequest),
) -> dict[str, object]:
    """仅限本机：启动单个指定浏览器配置或全部未禁用的已装扩展浏览器打开 PG。"""
    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.utils.activity_log import is_direct_local_request

    if not is_direct_local_request(request):
        raise HTTPException(
            403,
            detail="仅允许在本机（127.0.0.1）控制台拉起宿主机浏览器",
        )

    target_url = req.url or extension_bridge.PG_URL
    try:
        target_url = extension_bridge._validate_safe_pg_url(target_url)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    if req.profile_key:
        # 白名单校验 profile_key，防止伪造 CLI 标志参数注入
        known_keys = {
            str(p.get("profile_key") or "")
            for p in extension_bridge.discover_extension_profiles()
            if isinstance(p, dict)
        }
        if req.profile_key not in known_keys:
            raise HTTPException(
                400,
                detail="未知或未授权的浏览器配置 profile_key，请先刷新已安装扩展浏览器列表",
            )
        browser, _, pdir = req.profile_key.partition(":")
        res = extension_bridge.open_pg_in_real_browser(
            target_url,
            preferred_browser=browser or None,
            profile_dir=pdir or None,
        )
        if not res.get("ok") and "非法" in str(res.get("error") or ""):
            raise HTTPException(400, detail=str(res.get("error")))
        return res
    res = extension_bridge.launch_enabled_extension_browsers(target_url)
    if not res.get("ok") and "非法" in str(res.get("error") or ""):
        raise HTTPException(400, detail=str(res.get("error")))
    return res


@protected_router.post("/pool/extension/trigger")
async def pool_extension_trigger(
    request: Request,
    req: ExtensionTriggerRequest = Body(default_factory=ExtensionTriggerRequest),
) -> dict[str, object]:
    """触发真实浏览器扩展无感知刷新或打开真实浏览器 PG 页（open_browser=True 仅限本机）。"""
    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.utils.activity_log import is_direct_local_request

    if req.open_browser:
        if not is_direct_local_request(request):
            raise HTTPException(
                403,
                detail="仅允许在本机（127.0.0.1）控制台拉起宿主机浏览器",
            )
        opened = extension_bridge.launch_enabled_extension_browsers()
        if not opened.get("launched"):
            opened = extension_bridge.open_pg_in_real_browser()
        if extension_bridge.is_connected():
            res = await extension_bridge.request_refresh(
                account_id=req.account_id,
                force_tab=False,
                reason=req.reason,
                timeout=15.0,
            )
            return {**res, "opened_browser": opened}
        return {
            "ok": True,
            "opened_browser": opened,
            "message": "已在已启用的真实浏览器打开 Google AI Studio PG，请确认已登录并开启同步扩展",
        }
    return await extension_bridge.request_refresh(
        account_id=req.account_id,
        instance_id=req.instance_id,
        force_tab=req.force_tab,
        mode=req.mode,
        name_prefix=req.name_prefix,
        group=req.group,
        reason=req.reason,
        timeout=25.0 if req.mode == "import_all" else 20.0,
    )


def _detect_lan_ipv4_addresses() -> list[str]:
    """探测本机非回环、非虚拟链路本地 (169.254.x.x) 的 IPv4 地址，优先列出内网私有网段。"""
    import ipaddress
    import socket

    ips: list[str] = []
    seen: set[str] = set()

    def _add(ip: str) -> None:
        ip = ip.strip()
        if not ip or ip in seen or ip.startswith(("127.", "169.254.")):
            return
        try:
            addr = ipaddress.IPv4Address(ip)
        except ValueError:
            return
        if addr.is_loopback or addr.is_link_local or addr.is_multicast:
            return
        seen.add(ip)
        ips.append(ip)

    # 1. 通过 UDP connect 探测默认出网网卡对应的本机 IP（不发送任何数据包）
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("223.5.5.5", 80))
            _add(str(s.getsockname()[0]))
    except OSError:
        pass

    # 2. 补充主机名解析到的其他网卡 IPv4（如多网卡/Wi-Fi + 有线）
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(str(info[4][0]))
    except OSError:
        pass

    # 将常见真实局域网 IP（192.168/10/172.16-31）排在 198.18.x.x（TUN 代理虚拟网卡）和 .56.1 之前
    def _ip_priority(ip: str) -> tuple[int, int]:
        if ip.startswith(("198.18.", "198.19.")):
            return (2, 0)
        if ip.endswith(".56.1"):
            return (1, 0)
        return (0, 0)

    ips.sort(key=_ip_priority)
    return ips


@protected_router.get("/pool/network-info")
async def pool_network_info(request: Request) -> dict[str, object]:
    """返回局域网/公网/域名调用所需的本机网络信息与安全配置检查结果。"""
    import os

    from aistudio_api.api.state import runtime_state
    from aistudio_api.config import resolve_server_host, settings
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_api_keys,
        get_configured_network_access,
        get_configured_server_settings,
    )
    from aistudio_api.infrastructure.utils.activity_log import (
        _is_trusted_proxy_ip,
        normalize_client_ip,
    )

    lan_ips = _detect_lan_ipv4_addresses()
    port = int(getattr(runtime_state, "listen_port", None) or settings.port)
    listen_host = str(
        getattr(runtime_state, "listen_host", None)
        or settings.host
        or resolve_server_host()
    )
    server_cfg = get_configured_server_settings()
    configured_port = int(server_cfg.get("port") or port)
    configured_host = str(server_cfg.get("host") or listen_host)
    env_port_override = bool((os.getenv("AISTUDIO_PORT") or "").strip())
    env_host_override = bool(
        (os.getenv("AISTUDIO_HOST") or os.getenv("AISTUDIO_BIND_IP") or "").strip()
    )
    configured_keys = get_configured_api_keys() | settings.api_keys

    # 仅在可信代理下才采信 X-Forwarded-Proto / X-Forwarded-Host，且协议严格限制为 http/https
    raw_peer = request.client.host if request.client else None
    peer_ip = normalize_client_ip(str(raw_peer)) if raw_peer else None
    trust_fwd = _is_trusted_proxy_ip(peer_ip)

    raw_host = (
        (
            (request.headers.get("x-forwarded-host") if trust_fwd else None)
            or request.headers.get("host")
            or ""
        )
        .split(",")[0]
        .strip()
    )
    if any(ch in raw_host for ch in ("/", "\\", "@", " ", "\t", "\r", "\n")):
        raw_host = (request.headers.get("host") or "").strip()
        if any(ch in raw_host for ch in ("/", "\\", "@", " ", "\t", "\r", "\n")):
            raw_host = ""

    raw_scheme = (
        (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        if trust_fwd
        else ""
    ) or (request.url.scheme or "http").strip().lower()
    scheme = raw_scheme if raw_scheme in ("http", "https") else "http"

    from aistudio_api.application.admin_access import get_web_auth_source

    return {
        "port": port,
        "listen_host": listen_host,
        "configured_port": configured_port,
        "configured_host": configured_host,
        "env_port_override": env_port_override,
        "env_host_override": env_host_override,
        "lan_ips": lan_ips,
        "primary_lan_ip": lan_ips[0] if lan_ips else None,
        "current_origin": f"{scheme}://{raw_host}"
        if raw_host
        else f"http://127.0.0.1:{port}",
        "api_key_configured": bool(configured_keys),
        "api_key_count": len(configured_keys),
        "web_password_configured": bool(settings.auth_enabled),
        "web_password_source": get_web_auth_source(),
        "network_access": get_configured_network_access(),
        "firewall_cmd_ps": (
            f'New-NetFirewallRule -DisplayName "aistudio-api-{port}" '
            f"-Direction Inbound -Protocol TCP -LocalPort {port} -Action Allow -Profile Private"
        ),
    }


class ServerListenConfigRequest(BaseModel):
    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    restart: bool = False


@protected_router.get("/config/server")
async def get_server_listen_config() -> dict[str, object]:
    """获取当前运行中与已持久化的服务监听地址和端口设置。"""
    import os
    import sys

    from aistudio_api.api.state import runtime_state
    from aistudio_api.config import resolve_server_host, settings
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_server_settings,
    )

    default_host = resolve_server_host()
    active_port = int(getattr(runtime_state, "listen_port", None) or settings.port)
    active_host = str(
        getattr(runtime_state, "listen_host", None) or settings.host or default_host
    )
    cfg = get_configured_server_settings()
    cfg_port = int(cfg.get("port") or 8080)
    cfg_host = str(cfg.get("host") or default_host)
    can_auto_restart = bool(
        getattr(runtime_state, "uvicorn_server", None) is not None
        and (
            not (sys.platform != "win32" and os.getpid() == 1)
            or os.getenv("AISTUDIO_DOCKER_SUPERVISED") == "1"
        )
    )
    return {
        "listen_host": active_host,
        "listen_port": active_port,
        "configured_host": cfg_host,
        "configured_port": cfg_port,
        "env_port_override": bool((os.getenv("AISTUDIO_PORT") or "").strip()),
        "env_host_override": bool(
            (os.getenv("AISTUDIO_HOST") or os.getenv("AISTUDIO_BIND_IP") or "").strip()
        ),
        "restart_required": (active_port != cfg_port or active_host != cfg_host),
        "can_auto_restart": can_auto_restart,
    }


@protected_router.put("/config/server")
async def update_server_listen_config(
    req: ServerListenConfigRequest,
) -> dict[str, object]:
    """自定义服务监听地址与端口（写入 config.yaml 的 server 段），可选立即平滑重启生效。"""
    import os
    from pathlib import Path

    from aistudio_api.api.state import runtime_state
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.gateway.model_defaults import (
        update_configured_server_settings,
    )

    try:
        saved = update_configured_server_settings(host=req.host, port=req.port)
    except ValueError as e:
        raise HTTPException(400, detail=str(e)) from e

    new_host = str(saved["host"])
    new_port = int(saved["port"])
    settings.host = new_host
    settings.port = new_port

    active_port = int(getattr(runtime_state, "listen_port", None) or new_port)
    active_host = str(getattr(runtime_state, "listen_host", None) or new_host)
    restarting = False
    if req.restart:
        project_root = Path(__file__).resolve().parents[3]
        restarting = _schedule_gateway_restart(
            project_root, port=new_port, host=new_host, clear_env_listen=True
        )

    logger.info(
        "服务监听配置已保存: host=%s, port=%d, restart=%s, restarting=%s",
        new_host,
        new_port,
        req.restart,
        restarting,
    )
    return {
        "ok": True,
        "configured_host": new_host,
        "configured_port": new_port,
        "listen_host": active_host,
        "listen_port": active_port,
        "env_port_override": bool((os.getenv("AISTUDIO_PORT") or "").strip()),
        "env_host_override": bool((os.getenv("AISTUDIO_HOST") or "").strip()),
        "restart_required": (active_port != new_port or active_host != new_host),
        "restarting": restarting,
        "message": (
            f"已保存监听配置 ({new_host}:{new_port})，正在按新端口重启服务..."
            if restarting
            else f"已保存监听配置 ({new_host}:{new_port})，重启网关服务后生效"
        ),
    }


class NetworkAccessUpdateRequest(BaseModel):
    mode: str | None = None
    public_host: str | None = None
    custom_domain: str | None = None


@protected_router.put("/pool/network-access")
async def update_pool_network_access(
    req: NetworkAccessUpdateRequest,
) -> dict[str, object]:
    """自动保存用户的局域网/公网 IP/域名调用偏好到 config.yaml。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        update_configured_network_access,
    )

    saved = update_configured_network_access(req.model_dump(exclude_none=True))
    return {"ok": True, "network_access": saved}


_update_apply_lock: Any = None


def _get_update_apply_lock() -> Any:
    import asyncio

    global _update_apply_lock
    if _update_apply_lock is None:
        _update_apply_lock = asyncio.Lock()
    return _update_apply_lock


def _load_updater_module() -> tuple[Any, Any]:
    """动态加载项目根目录下的 scripts/updater.py（与启动菜单 10 复用同一套更新逻辑）。"""
    import importlib.util
    from pathlib import Path

    project_root = Path(__file__).resolve().parents[3]
    updater_path = project_root / "scripts" / "updater.py"
    if not updater_path.is_file():
        raise FileNotFoundError(f"未找到更新脚本: {updater_path}")
    spec = importlib.util.spec_from_file_location("aistudio_updater", updater_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载更新脚本: {updater_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, project_root


def _call_updater_fn(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """兼容不同版本的 updater.py 函数签名（热更新覆盖磁盘后未重启时也不会因多传参数报 500）。"""
    import inspect

    try:
        sig = inspect.signature(fn)
        has_varkw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if not has_varkw:
            kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
    except (TypeError, ValueError):
        pass
    return fn(*args, **kwargs)


@protected_router.get("/system/update/check")
async def check_system_update(
    fast: bool = False,
    channel: str | None = None,
) -> dict[str, object]:
    """检查上游 GitHub Releases 是否有新版本（支持 stable / beta 双通道）。"""
    import asyncio

    from aistudio_api.config import settings

    try:
        updater, project_root = _load_updater_module()
    except Exception as exc:
        raise HTTPException(500, detail=f"加载更新模块失败: {exc}") from exc

    proxy_url = settings.proxy_url or ""
    result = await asyncio.to_thread(
        _call_updater_fn,
        updater.check_upstream_update,
        project_root,
        channel=channel or None,
        timeout=8.0,
        include_files=not fast,
        proxy_url=proxy_url,
    )
    if not isinstance(result, dict):
        raise HTTPException(502, detail="检查更新返回格式异常")
    return result


def _spawn_restart_helper(
    *,
    old_pid: int,
    project_root: Any,
    port: int,
    host: str = "0.0.0.0",
    old_port: int | None = None,
    clear_env_listen: bool = False,
) -> bool:
    """拉起独立脱离父进程的重启接力脚本：等旧进程释放端口后拉起新版网关。"""
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(project_root)
    main_py = root / "main.py"
    if not main_py.is_file():
        return False

    wait_port = int(old_port or port)
    helper_code = (
        "import os, socket, subprocess, sys, time\n"
        "old_pid, root, port, host, wait_port, clear_env = int(sys.argv[1]), sys.argv[2], int(sys.argv[3]), sys.argv[4], int(sys.argv[5]), sys.argv[6] == '1'\n"
        "def port_open(p):\n"
        "    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:\n"
        "        s.settimeout(0.3)\n"
        "        return s.connect_ex(('127.0.0.1', p)) == 0\n"
        "def pid_alive(pid):\n"
        "    if os.name == 'nt':\n"
        "        import ctypes\n"
        "        h = ctypes.windll.kernel32.OpenProcess(0x00100000, False, pid)\n"
        "        if not h:\n"
        "            return False\n"
        "        res = ctypes.windll.kernel32.WaitForSingleObject(h, 0)\n"
        "        ctypes.windll.kernel32.CloseHandle(h)\n"
        "        return res == 0x00000102\n"
        "    try:\n"
        "        os.kill(pid, 0)\n"
        "        return True\n"
        "    except OSError:\n"
        "        return False\n"
        "deadline = time.time() + 18.0\n"
        "while time.time() < deadline:\n"
        "    if not pid_alive(old_pid) and not port_open(wait_port):\n"
        "        break\n"
        "    time.sleep(0.25)\n"
        "time.sleep(0.3)\n"
        "bin_dir = os.path.join(root, 'waa-signer', 'bin')\n"
        "if os.path.isdir(bin_dir):\n"
        "    for fn in os.listdir(bin_dir):\n"
        "        if fn.endswith('.old'):\n"
        "            try:\n"
        "                os.remove(os.path.join(bin_dir, fn))\n"
        "            except OSError:\n"
        "                pass\n"
        "env = os.environ.copy()\n"
        "if clear_env:\n"
        "    env.pop('AISTUDIO_PORT', None)\n"
        "    env.pop('AISTUDIO_HOST', None)\n"
        "src_path = os.path.join(root, 'src')\n"
        "env['PYTHONPATH'] = src_path\n"
        "cmd = [sys.executable, 'main.py', 'server', '--host', host, '--port', str(port)]\n"
        "if os.name == 'nt':\n"
        "    si = subprocess.STARTUPINFO()\n"
        "    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW\n"
        "    si.wShowWindow = 7\n"
        "    flags = getattr(subprocess, 'CREATE_NEW_CONSOLE', 0x10) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x200)\n"
        "    subprocess.Popen(cmd, cwd=root, env=env, startupinfo=si, creationflags=flags)\n"
        "else:\n"
        "    subprocess.Popen(cmd, cwd=root, env=env, start_new_session=True)\n"
    )

    kwargs: dict[str, Any] = {
        "cwd": str(root),
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    else:
        kwargs["start_new_session"] = True

    subprocess.Popen(
        [
            sys.executable,
            "-c",
            helper_code,
            str(old_pid),
            str(root),
            str(port),
            str(host or "0.0.0.0"),
            str(wait_port),
            "1" if clear_env_listen else "0",
        ],
        **kwargs,
    )
    return True


def _schedule_gateway_restart(
    project_root: Any,
    *,
    port: int,
    host: str | None = None,
    delay_seconds: float = 0.8,
    clear_env_listen: bool = False,
) -> bool:
    """延迟触发优雅退出并由独立接力子进程拉起新版网关（带互斥防重入锁与任务回收回调）。"""
    global _restart_scheduled
    import asyncio
    import os
    import sys

    from aistudio_api.api.state import runtime_state
    from aistudio_api.config import resolve_server_host, settings

    server = getattr(runtime_state, "uvicorn_server", None)
    if server is None or os.getenv("PYTEST_CURRENT_TEST"):
        return False

    docker_supervised = os.getenv("AISTUDIO_DOCKER_SUPERVISED") == "1"
    if sys.platform != "win32" and os.getpid() == 1 and not docker_supervised:
        logger.warning("当前进程为容器 PID 1，跳过进程内接力重启（请通过容器编排重启）")
        return False

    with _RESTART_LOCK:
        if _restart_scheduled:
            logger.info("已有网关重启任务在排队中，跳过重复调度")
            return False
        _restart_scheduled = True

    target_host = str(
        host
        or getattr(runtime_state, "listen_host", None)
        or settings.host
        or resolve_server_host()
    )
    old_port = int(getattr(runtime_state, "listen_port", None) or port)

    if docker_supervised:
        try:
            restart_exit_code = int(os.getenv("AISTUDIO_RESTART_EXIT_CODE") or "42")
        except ValueError:
            restart_exit_code = 42

        async def _do_docker_supervised_restart() -> None:
            await asyncio.sleep(delay_seconds)
            logger.info(
                "Docker 守护模式：正在优雅停止当前进程并以退出码 %d 触发原地热重启...",
                restart_exit_code,
            )
            runtime_state.requested_exit_code = restart_exit_code
            with contextlib.suppress(Exception):
                server.should_exit = True
            # 兜底：若优雅关闭超过 6 秒仍未退出，直接以约定退出码交由 docker-entrypoint.sh 原地拉起新版
            await asyncio.sleep(6.0)
            os._exit(restart_exit_code)

        task = asyncio.create_task(_do_docker_supervised_restart())
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)
        return True

    async def _do_restart() -> None:
        global _restart_scheduled
        await asyncio.sleep(delay_seconds)
        logger.info("正在自动重启网关服务（监听 %s:%d）...", target_host, port)
        try:
            spawned = _spawn_restart_helper(
                old_pid=os.getpid(),
                project_root=project_root,
                port=port,
                host=target_host,
                old_port=old_port,
                clear_env_listen=clear_env_listen,
            )
        except Exception as exc:
            with _RESTART_LOCK:
                _restart_scheduled = False
            logger.error("启动自动重启接力进程失败: %s", exc)
            return
        if not spawned:
            with _RESTART_LOCK:
                _restart_scheduled = False
            logger.warning("未找到 main.py，跳过自动重启")
            return
        # 通知 uvicorn 走完整优雅关闭（停止 WAA 签名器、清理后台任务、释放端口）
        with contextlib.suppress(Exception):
            server.should_exit = True
        # 兜底：若优雅退出超时，强制退出让接力进程拉起新版
        await asyncio.sleep(6.0)
        os._exit(0)

    # 事件循环只弱引用任务，必须保留强引用并挂载 discard 回调避免内存泄漏
    task = asyncio.create_task(_do_restart())
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return True


@protected_router.post("/system/update/apply")
async def apply_system_update(
    auto_restart: bool = True,
    channel: str | None = None,
) -> dict[str, object]:
    """从上游 GitHub Release 下载最新压缩包并安全覆盖更新（保留 data/、config.yaml、.venv/），更新期间开启签名器维护排水态。"""
    import asyncio

    from aistudio_api.config import settings
    from aistudio_api.infrastructure.waa import daemon as waa_daemon

    lock = _get_update_apply_lock()
    if lock.locked():
        raise HTTPException(409, detail="正在执行更新，请稍候完成后再试")

    try:
        updater, project_root = _load_updater_module()
    except Exception as exc:
        raise HTTPException(500, detail=f"加载更新模块失败: {exc}") from exc

    proxy_url = settings.proxy_url or ""
    set_maint_fn = getattr(waa_daemon, "set_signer_maintenance_mode", None)
    maint_enabled = False
    restarting = False

    async with lock:
        logger.info(
            "收到 Web 控制台在线更新请求（通道=%s），先执行更新前置检查...",
            channel or "默认",
        )
        # 1) 前置检查：上游元数据不可达或 Docker 内跨通道切换时直接报错，不中断当前运行中的 waa-signer 与请求
        in_docker_fn = getattr(updater, "_is_running_in_docker", None) or getattr(
            updater, "is_running_in_docker", None
        )
        in_docker_runtime = bool(callable(in_docker_fn) and in_docker_fn())

        preflight_remote: dict[str, Any] | None = None
        check_fn = getattr(updater, "check_upstream_update", None)
        if callable(check_fn):
            try:
                check_res = await asyncio.to_thread(
                    _call_updater_fn,
                    check_fn,
                    project_root,
                    channel=channel or None,
                    timeout=10.0,
                    include_files=False,
                    proxy_url=proxy_url,
                )
            except Exception as exc:
                logger.warning("Web 控制台在线更新预检失败: %s", exc)
                raise HTTPException(502, detail=f"检查上游更新失败: {exc}") from exc
            if not isinstance(check_res, dict):
                raise HTTPException(502, detail="检查上游更新返回格式异常")
            if not check_res.get("ok"):
                raise HTTPException(
                    502,
                    detail=str(check_res.get("error") or "检查上游更新失败"),
                )
            if in_docker_runtime and check_res.get("is_channel_switch"):
                raise HTTPException(
                    400,
                    detail=(
                        "Docker 容器内不支持直接跨通道切换（稳定版 ↔ 测试版需要重编底层签名器）。"
                        "请在宿主机切换对应代码包后执行 `docker compose build --no-cache && docker compose up -d`。"
                    ),
                )
            raw_remote = check_res.get("remote")
            if isinstance(raw_remote, dict) and raw_remote:
                preflight_remote = raw_remote

        # 2) 前置检查通过后再进入维护态（阻止新请求复活 waa-signer.exe）并优雅释放文件锁；失败时 finally 复位维护态
        try:
            if not in_docker_runtime:
                if callable(set_maint_fn):
                    set_maint_fn(True)
                    maint_enabled = True
                with contextlib.suppress(Exception):
                    await waa_daemon.stop_signer_daemon()
            try:
                apply_kwargs: dict[str, Any] = {
                    "channel": channel or None,
                    "proxy_url": proxy_url,
                }
                if preflight_remote is not None:
                    apply_kwargs["remote_override"] = preflight_remote
                result = await asyncio.to_thread(
                    _call_updater_fn,
                    updater.apply_upstream_update,
                    project_root,
                    **apply_kwargs,
                )
            except Exception as exc:
                logger.warning("Web 控制台执行更新失败: %s", exc)
                raise HTTPException(502, detail=f"执行更新失败: {exc}") from exc

            if not isinstance(result, dict):
                raise HTTPException(502, detail="执行更新返回格式异常")
            if not result.get("ok"):
                status = 400 if result.get("in_docker") else 502
                raise HTTPException(
                    status, detail=str(result.get("error") or "执行更新失败")
                )

            if result.get("extension_updated"):
                with contextlib.suppress(Exception):
                    from aistudio_api.infrastructure.browser import extension_bridge

                    extension_bridge.mark_pending_post_update_reload()

            # 更新完成后仅重检一次浏览器环境（供顶栏安装浏览器按钮状态刷新）
            with contextlib.suppress(Exception):
                from aistudio_api.infrastructure.browser import linux_browser_installer

                linux_browser_installer.detect_browser_env(
                    trigger="post-update", force=True
                )

            if auto_restart:
                from aistudio_api.api.state import runtime_state

                listen_port = (
                    getattr(runtime_state, "listen_port", None) or settings.port
                )
                restarting = _schedule_gateway_restart(
                    project_root, port=int(listen_port)
                )
        finally:
            if maint_enabled and not restarting and callable(set_maint_fn):
                with contextlib.suppress(Exception):
                    set_maint_fn(False)

    result["restarting"] = restarting
    logger.info(
        "Web 控制台更新完成: updated=%s, unchanged=%s, skipped=%s, ext=%s, deps=%s, restarting=%s",
        result.get("updated_count"),
        result.get("unchanged_count"),
        result.get("skipped_count"),
        result.get("extension_updated"),
        result.get("deps_updated"),
        restarting,
    )
    return result


class BrowserInstallRequest(BaseModel):
    browser: Literal["chrome", "chromium", "firefox"] = "chrome"
    install_dir: str | None = None
    install_desktop: bool = False


@protected_router.get("/system/browser-env")
async def system_browser_env() -> dict[str, object]:
    """返回缓存的浏览器环境检测结果（仅启动/更新/手动刷新时重检，绝不轮询扫描）。"""
    from aistudio_api.infrastructure.browser import linux_browser_installer
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cookie_keepalive,
    )

    env = linux_browser_installer.detect_browser_env(trigger="startup", force=False)
    env["direct_rotate_active"] = bool(
        get_configured_cookie_keepalive().get("allow_direct_rotate", False)
    )
    return env


@protected_router.post("/system/browser-env/refresh")
async def system_browser_env_refresh() -> dict[str, object]:
    """手动重新检测当前机器是否安装了可用浏览器。"""
    from aistudio_api.infrastructure.browser import linux_browser_installer
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cookie_keepalive,
    )

    env = linux_browser_installer.detect_browser_env(trigger="manual", force=True)
    env["direct_rotate_active"] = bool(
        get_configured_cookie_keepalive().get("allow_direct_rotate", False)
    )
    return env


@protected_router.post("/system/browser-env/install")
async def system_browser_env_install(
    req: BrowserInstallRequest,
) -> dict[str, object]:
    """按用户选择与自定义安装位置在 Linux 环境安装独立版浏览器。"""
    from aistudio_api.infrastructure.browser import linux_browser_installer

    res = await linux_browser_installer.install_linux_browser(
        browser=req.browser,
        install_dir=req.install_dir,
        install_desktop=req.install_desktop,
    )
    return res


class StorageCleanupRequest(BaseModel):
    categories: list[str] | None = None


@protected_router.get("/system/storage")
async def system_storage_inspect() -> dict[str, object]:
    """统计项目与运行数据的磁盘占用明细及可安全回收空间（仅按需触发，不轮询）。"""
    import asyncio

    from aistudio_api.infrastructure.utils.storage_cleanup import inspect_storage

    return await asyncio.to_thread(inspect_storage)


@protected_router.post("/system/storage/cleanup")
async def system_storage_cleanup(
    req: StorageCleanupRequest,
) -> dict[str, object]:
    """按白名单分类一键清理临时文件、构建残留与浏览器缓存（绝不删除账号凭据与配置）。"""
    import asyncio

    from aistudio_api.infrastructure.utils.storage_cleanup import cleanup_storage

    try:
        res = await asyncio.to_thread(cleanup_storage, req.categories)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    logger.info(
        "存储一键清理完成: categories=%s, freed=%s, items=%d",
        res.get("categories"),
        res.get("freed_text"),
        int(res.get("deleted_items") or 0),
    )
    return res


class AutostartToggleRequest(BaseModel):
    enabled: bool


@protected_router.get("/system/autostart")
async def system_autostart_status() -> dict[str, object]:
    """查询当前系统开机自启动状态（与引导控制台及 Windows 批处理状态实时互通）。"""
    import asyncio

    from aistudio_api.infrastructure.utils.autostart import get_autostart_status

    return await asyncio.to_thread(get_autostart_status)


@protected_router.post("/system/autostart")
async def system_autostart_toggle(req: AutostartToggleRequest) -> dict[str, object]:
    """一键开启或关闭当前系统的开机自启动。"""
    import asyncio

    from aistudio_api.infrastructure.utils.autostart import set_autostart

    res = await asyncio.to_thread(set_autostart, req.enabled)
    if not res.get("ok"):
        raise HTTPException(
            400, detail=str(res.get("error") or "设置开机自启动失败")
        )
    logger.info(
        "开机自启动状态已变更: enabled=%s, method=%s",
        bool(res.get("enabled")),
        res.get("method"),
    )
    return res
