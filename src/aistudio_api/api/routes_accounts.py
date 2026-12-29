"""账号管理路由。"""

from __future__ import annotations

import contextlib
import json
from typing import TYPE_CHECKING

from fastapi import (
    APIRouter,
    Body,
    Depends,
    HTTPException,
    Path as FastApiPath,
    Request,
)
from pydantic import BaseModel, Field

from aistudio_api.api.dependencies import (
    get_account_service,
    get_runtime_state,
    require_direct_local_admin,
)
from aistudio_api.infrastructure.account.account_store import AccountMeta
from aistudio_api.infrastructure.account.cookie_parser import (
    load_cookies_from_auth_file,
    parse_cookie_string,
    probe_account_benefit_details,
    probe_account_email,
)
from aistudio_api.infrastructure.utils.common import mask_email

if TYPE_CHECKING:
    from aistudio_api.api.state import RuntimeState
    from aistudio_api.application.account_service import AccountService
from aistudio_api.infrastructure.utils.logger import get_logger

log = get_logger("accounts")

router = APIRouter(prefix="/accounts")


class AccountResponse(BaseModel):
    id: str
    name: str
    email: str | None
    created_at: str
    last_used: str | None
    auth_user: str = "0"
    cookie_id: str | None = None
    tier: str = "Free"
    is_trial: bool = False
    enabled: bool = True
    group: str = "default"
    notes: str = ""
    needs_verification: bool = False
    verification_reason: str | None = None


def to_account_response(account: AccountMeta) -> AccountResponse:
    cid = getattr(account, "cookie_id", None) or (
        f"cookie_{account.created_at[:16]}"
        if getattr(account, "created_at", None)
        else f"cookie_{account.id}"
    )
    return AccountResponse(
        id=account.id,
        name=account.name,
        email=account.email,
        created_at=account.created_at or "",
        last_used=account.last_used,
        auth_user=getattr(account, "auth_user", "0") or "0",
        cookie_id=cid,
        tier=getattr(account, "tier", "Free") or "Free",
        is_trial=bool(getattr(account, "is_trial", False)),
        enabled=getattr(account, "enabled", True),
        group=getattr(account, "group", "default") or "default",
        notes=getattr(account, "notes", "") or "",
        needs_verification=bool(getattr(account, "needs_verification", False)),
        verification_reason=getattr(account, "verification_reason", None),
    )


class UpdateAccountRequest(BaseModel):
    name: str


class UpdateGroupRequest(BaseModel):
    group: str


class UpdateNotesRequest(BaseModel):
    notes: str


class ToggleAccountRequest(BaseModel):
    enabled: bool | None = None


class PresetResponse(BaseModel):
    id: str
    name: str
    description: str = ""
    action: str = "snapshot"
    account_ids: list[str] = []
    target_tiers: list[str] = []
    target_groups: list[str] = []
    is_system: bool = False
    created_at: str = ""
    updated_at: str = ""


class CreatePresetRequest(BaseModel):
    name: str
    description: str = ""
    action: str = "snapshot"
    account_ids: list[str] = []
    target_tiers: list[str] = []
    target_groups: list[str] = []


class SnapshotPresetRequest(BaseModel):
    name: str
    description: str = ""


class ApplyPresetResponse(BaseModel):
    ok: bool = True
    preset_id: str
    preset_name: str
    enabled_count: int
    disabled_count: int
    enabled_account_ids: list[str]
    disabled_account_ids: list[str]


class ImportCookiesRequest(BaseModel):
    cookies: str
    name: str | None = None
    email: str | None = None
    account_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_\-\.@]+$")
    auth_user: str = "0"
    tier: str | None = None


class ImportCookiesResponse(BaseModel):
    account_id: str
    name: str
    cookie_count: int
    auth_user: str = "0"
    tier: str = "Free"


class ProbeAndImportRequest(BaseModel):
    cookies: str
    name_prefix: str | None = None


class ProbeAndImportResponse(BaseModel):
    imported_count: int
    accounts: list[AccountResponse]


class BundleAccountItem(BaseModel):
    id: str | None = None
    name: str | None = None
    email: str | None = None
    cookies: str | list[object] | dict[str, object]
    auth_user: str = "0"
    tier: str | None = None


class ImportBundleRequest(BaseModel):
    file_path: str | None = None
    content: str | None = None
    accounts: list[BundleAccountItem] | None = None


class ImportBundleResponse(BaseModel):
    imported_count: int
    accounts: list[AccountResponse]


@router.get("", response_model=list[AccountResponse])
@router.get("/", response_model=list[AccountResponse])
async def list_accounts(
    account_service: AccountService = Depends(get_account_service),
) -> list[AccountResponse]:
    """列出所有账号。"""
    accounts = account_service.list_accounts()
    return [to_account_response(a) for a in accounts]


@router.get("/active", response_model=AccountResponse)
async def get_active_account(
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """获取当前活跃账号。"""
    account = account_service.get_active_account()
    if account is None:
        raise HTTPException(status_code=404, detail="没有活跃账号")
    return to_account_response(account)


@router.post("/{account_id}/activate", response_model=AccountResponse)
async def activate_account(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> AccountResponse:
    """切换到指定账号（持 _switch_lock 互斥，禁止激活已停用或需验证账号）。"""
    from aistudio_api.application.account_orchestrator import activate_account_locked

    gateway_session = runtime_state.client.session if runtime_state.client else None

    if gateway_session is None:
        raise HTTPException(status_code=503, detail="服务未就绪")

    if account_service.get_account(account_id) is None:
        raise HTTPException(status_code=404, detail="账号不存在")

    try:
        account = await activate_account_locked(
            account_id,
            account_svc=account_service,
            session=gateway_session,
            require_enabled=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在或切换失败")
    if runtime_state.rotator:
        runtime_state.rotator.add_account(account.id)
        runtime_state.rotator.clear_cooldown(account.id, preserve_drip=True)
    log.info("激活账号: id=%s, name=%s", account.id, account.name)
    return to_account_response(account)


@router.post("/{account_id}/detect-email", response_model=AccountResponse)
async def detect_account_email(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """自动获取并更新指定账号的真实邮箱与订阅等级。"""
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")

    target_auth = account_service.get_account_auth_path(account_id)
    email: str | None = None
    detected_tier: str | None = None
    detected_is_trial: bool | None = None

    if target_auth:
        try:
            cookie_dict = load_cookies_from_auth_file(target_auth)
            if cookie_dict:
                email = await probe_account_email(
                    cookie_dict, auth_user=acc.auth_user or "0"
                )
                tier_details = await probe_account_benefit_details(
                    cookie_dict, auth_user=acc.auth_user or "0", default=None
                )
                http_tier = tier_details.get("tier")
                if isinstance(http_tier, str) and http_tier:
                    detected_tier = (
                        "Ultra_20X"
                        if acc.tier == "Ultra_20X" and http_tier == "Ultra"
                        else http_tier
                    )
                    if tier_details.get("is_trial") is not None:
                        detected_is_trial = bool(tier_details.get("is_trial"))
        except Exception as e:
            log.debug("探测账号 %s 邮箱/等级失败: %s", account_id, e)
    if email:
        account_service.update_account_email(account_id, email)
        log.info("更新账号邮箱: id=%s, email=%s", account_id, mask_email(email))

    if detected_tier:
        account_service.update_account_tier(
            account_id, detected_tier, is_trial=detected_is_trial
        )
        log.info(
            "更新账号订阅等级: id=%s, tier=%s%s",
            account_id,
            detected_tier,
            " (试用)" if detected_is_trial else "",
        )
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")
    return to_account_response(acc)


@router.post("/{account_id}/detect-tier", response_model=AccountResponse)
async def detect_account_tier(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """探测并更新指定账号的订阅权益等级 (Free / Pro / Ultra / Plus) 与试用标记。"""
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")

    detected_tier: str | None = None
    detected_is_trial: bool | None = None
    target_auth = account_service.get_account_auth_path(account_id)
    if target_auth:
        try:
            cookie_dict = load_cookies_from_auth_file(target_auth)
            if cookie_dict:
                tier_details = await probe_account_benefit_details(
                    cookie_dict, auth_user=acc.auth_user or "0", default=None
                )
                probed_tier = tier_details.get("tier")
                if isinstance(probed_tier, str) and probed_tier:
                    detected_tier = (
                        "Ultra_20X"
                        if acc.tier == "Ultra_20X" and probed_tier == "Ultra"
                        else probed_tier
                    )
                    if tier_details.get("is_trial") is not None:
                        detected_is_trial = bool(tier_details.get("is_trial"))
        except Exception as e:
            log.debug("探测账号 %s 订阅等级失败: %s", account_id, e)

    if detected_tier:
        account_service.update_account_tier(
            account_id, detected_tier, is_trial=detected_is_trial
        )
        log.info(
            "更新账号订阅等级: id=%s, tier=%s%s",
            account_id,
            detected_tier,
            " (试用)" if detected_is_trial else "",
        )
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")
    return to_account_response(acc)


@router.post("/{account_id}/rotate-cookies")
async def rotate_account_cookies(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """手动触发指定账号及其同源子账号的 Google Cookie 轮换续期。"""
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")
    gateway_session = runtime_state.client.session if runtime_state.client else None
    res = await account_service.rotate_account_cookies(account_id, gateway_session)
    ok = bool(res.get("ok"))
    if ok and runtime_state.rotator:
        runtime_state.rotator.clear_cooldown(account_id, preserve_drip=True)
    return {
        "ok": ok,
        "account_id": account_id,
        "status": res.get("status", 0),
        "updated": res.get("updated", []),
        "skipped": res.get("skipped"),
        "error": res.get("error"),
    }


@router.delete("/{account_id}")
async def delete_account(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, bool]:
    """删除账号。"""
    active_account = account_service.get_active_account()
    is_active = active_account is not None and active_account.id == account_id

    success = account_service.delete_account(account_id)
    if not success:
        raise HTTPException(status_code=404, detail="账号不存在")

    if runtime_state.rotator:
        runtime_state.rotator.remove_account(account_id)
    if is_active:
        gateway_session = runtime_state.client.session if runtime_state.client else None
        if gateway_session is not None:
            from aistudio_api.application.account_orchestrator import (
                failover_after_delete_locked,
            )

            await failover_after_delete_locked(
                account_svc=account_service,
                session=gateway_session,
            )
        else:
            healthy = next(
                (
                    a
                    for a in account_service.list_accounts()
                    if a.enabled and not getattr(a, "needs_verification", False)
                ),
                None,
            )
            if healthy is not None:
                account_service.set_active_account(healthy.id)

    log.info("已删除账号: id=%s", account_id)
    return {"ok": True}


@router.delete("/group/{cookie_id}")
async def delete_cookie_group(
    cookie_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, int]:
    """按 Cookie 组批量删除该 Cookie 下的所有子账号。"""
    active_account = account_service.get_active_account()
    active_id = active_account.id if active_account is not None else None
    active_deleted = False

    accounts = account_service.list_accounts()
    deleted_count = 0
    rotator = runtime_state.rotator
    for a in accounts:
        acc_cid = getattr(a, "cookie_id", None) or f"cookie_{a.created_at[:16]}"
        if acc_cid == cookie_id:
            if a.id == active_id:
                active_deleted = True
            if account_service.delete_account(a.id):
                deleted_count += 1
                if rotator:
                    rotator.remove_account(a.id)
                log.info("已删除子账号: cookie_id=%s, id=%s", cookie_id, a.id)

    if active_deleted:
        gateway_session = runtime_state.client.session if runtime_state.client else None
        if gateway_session is not None:
            from aistudio_api.application.account_orchestrator import (
                failover_after_delete_locked,
            )

            await failover_after_delete_locked(
                account_svc=account_service,
                session=gateway_session,
            )
        else:
            healthy = next(
                (
                    a
                    for a in account_service.list_accounts()
                    if a.enabled and not getattr(a, "needs_verification", False)
                ),
                None,
            )
            if healthy is not None:
                account_service.set_active_account(healthy.id)

    return {"deleted": deleted_count}


@router.put("/{account_id}", response_model=AccountResponse)
async def update_account(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: UpdateAccountRequest = Body(...),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """更新账号名称。"""
    account = account_service.update_account(account_id, req.name)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    log.info("账号名称已更新: id=%s, name=%s", account.id, req.name)
    return to_account_response(account)


@router.post("/{account_id}/verify", response_model=AccountResponse)
async def mark_account_verified(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """用户确认已完成 Google 身份验证：清掉标记并重新启用账号。"""
    account = account_service.clear_needs_verification(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    log.info(
        "账号验证已确认: id=%s, enabled=%s, needs_verification=%s",
        account.id,
        account.enabled,
        account.needs_verification,
    )
    return to_account_response(account)


_REAL_LOGIN_TASKS: dict[str, dict[str, object]] = {}
_REAL_LOGIN_WATCHERS: set[object] = set()


@router.post(
    "/{account_id}/open-browser",
    dependencies=[Depends(require_direct_local_admin)],
)
async def open_account_browser(
    request: Request,
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """仅限本机：在账号绑定的浏览器配置中打开它自己的 u/索引页面。"""
    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.utils.activity_log import is_direct_local_request

    if not is_direct_local_request(request):
        raise HTTPException(
            status_code=403,
            detail="仅允许在本机（127.0.0.1）控制台拉起宿主机浏览器",
        )

    account = account_service.get_account(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")

    opened = extension_bridge.open_account_in_bound_browser(
        account_id=account.id,
        auth_user=account.auth_user,
        runtime_state=runtime_state,
    )
    if not opened.get("ok"):
        raise HTTPException(
            status_code=400,
            detail=str(opened.get("error") or "打开账号所属浏览器失败"),
        )
    log.info(
        "按账号绑定打开浏览器: account=%s, u/%s, browser=%s, profile=%s",
        account.id,
        account.auth_user,
        opened.get("browser_label") or opened.get("browser_exe"),
        opened.get("profile_key") or opened.get("profile_dir"),
    )
    return opened


@router.post(
    "/{account_id}/browser-login",
    dependencies=[Depends(require_direct_local_admin)],
)
async def browser_login(
    request: Request,
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    wait_seconds: float = 240.0,
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """仅限本机：在所属浏览器打开该账号 PG 页面，登录后由扩展无感知回传 Cookie。"""
    import asyncio
    import time

    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.utils.activity_log import is_direct_local_request

    if not is_direct_local_request(request):
        raise HTTPException(
            status_code=403,
            detail="仅允许在本机（127.0.0.1）控制台触发宿主机浏览器登录",
        )

    wait_seconds = max(15.0, min(300.0, float(wait_seconds)))
    account = account_service.get_account(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")

    prefs = extension_bridge.load_launcher_prefs()
    if prefs.get("consent") == "declined" and not extension_bridge.is_connected():
        opened = extension_bridge.open_account_in_bound_browser(
            account_id=account.id,
            auth_user=account.auth_user,
            runtime_state=runtime_state,
        )
        if not opened.get("ok"):
            return {
                "started": False,
                "manual_only": True,
                "opened_browser": opened,
                "error": str(opened.get("error") or "打开账号所属浏览器失败"),
            }
        return {
            "started": False,
            "manual_only": True,
            "opened_browser": opened,
            "error": "当前未安装浏览器扩展：已在账号所属浏览器打开对应 PG 页面，请登录后用 Cookie-Editor 导出 JSON 手动导入",
        }

    opened = extension_bridge.open_account_in_bound_browser(
        account_id=account.id,
        auth_user=account.auth_user,
        runtime_state=runtime_state,
    )
    if not opened.get("ok"):
        return {
            "started": False,
            "error": str(opened.get("error") or "打开账号所属浏览器失败"),
            "opened_browser": opened,
        }

    started_at = time.time()
    baseline_sync = extension_bridge.get_status().get("last_sync_at") or 0.0
    _REAL_LOGIN_TASKS[account_id] = {
        "running": True,
        "kind": "real_browser_login",
        "started_at": started_at,
        "via": "extension",
    }

    async def _watch_sync() -> None:
        deadline = time.time() + max(15.0, min(300.0, wait_seconds))
        while time.time() < deadline:
            await asyncio.sleep(2.0)
            st = extension_bridge.get_status()
            last_sync = st.get("last_sync_at") or 0.0
            last_res = st.get("last_sync_result") or {}
            if last_sync > baseline_sync and last_res.get("ok"):
                matched = last_res.get("matched_accounts") or []
                matched_ids = {str(m.get("id")) for m in matched if isinstance(m, dict)}
                if (
                    int(last_res.get("updated_count") or 0) > 0
                    and account_id in matched_ids
                ):
                    _REAL_LOGIN_TASKS[account_id] = {
                        "running": False,
                        "kind": "real_browser_login",
                        "finished_at": time.time(),
                        "ok": True,
                        "needs_login": False,
                        "via": "extension",
                    }
                    return
        _REAL_LOGIN_TASKS[account_id] = {
            "running": False,
            "kind": "real_browser_login",
            "finished_at": time.time(),
            "ok": False,
            "needs_login": True,
            "error": "等待真实浏览器扩展同步超时，请确认扩展已启用并已登录对应账号",
        }

    watcher = asyncio.create_task(_watch_sync())
    _REAL_LOGIN_WATCHERS.add(watcher)
    watcher.add_done_callback(_REAL_LOGIN_WATCHERS.discard)
    return {
        "started": True,
        "wait_seconds": wait_seconds,
        "via": "real_browser",
        "opened_browser": opened,
    }


@router.get("/{account_id}/browser-status")
async def browser_login_status(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
) -> dict[str, object]:
    """查询真实浏览器登录/同步任务的进度。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    task = dict(_REAL_LOGIN_TASKS.get(account_id) or {"running": False})
    return {
        "account_id": account_id,
        "has_profile": extension_bridge.is_connected(),
        "extension_connected": extension_bridge.is_connected(),
        **task,
    }


@router.post("/{account_id}/browser-refresh")
async def browser_refresh(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    wait_seconds: float = 20.0,
    account_service: AccountService = Depends(get_account_service),
) -> dict[str, object]:
    """通过用户真实浏览器扩展无感知刷新 Google PG Cookie 并只更新号池已有账号。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    account = account_service.get_account(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    clamped_wait = max(1.0, min(60.0, float(wait_seconds)))
    result = await extension_bridge.request_refresh(
        account_id=account_id,
        force_tab=True,
        reason="account_browser_refresh",
        timeout=clamped_wait,
    )
    return {
        "ok": bool(result.get("ok")),
        "via": result.get("via", "extension"),
        "needs_login": bool(result.get("needs_login")),
        "status": 200 if result.get("ok") else 401,
        "url": extension_bridge.PG_URL,
        "count": result.get("updated_count", 0),
        "changed": result.get("changed", 0),
        "changed_names": [],
        "error": result.get("error"),
    }


class GroupToggleBody(BaseModel):
    group: str
    enabled: bool


@router.post("/groups/toggle")
async def batch_toggle_group_body(
    req: GroupToggleBody,
    account_service: AccountService = Depends(get_account_service),
) -> dict[str, object]:
    """按分组批量启用或停用账号（请求体传参，完整支持含 / 或特殊字符的分组名；须注册在 /{account_id}/toggle 之前）。"""
    active_before = account_service.get_active_account()
    updated = account_service.batch_toggle_group(req.group, req.enabled)
    if active_before and active_before.group == req.group and not req.enabled:
        from aistudio_api.application.account_orchestrator import try_switch_account

        await try_switch_account(failed_account_id=active_before.id)
    return {
        "ok": True,
        "count": len(updated),
        "group": req.group,
        "enabled": req.enabled,
    }


@router.post("/{account_id}/toggle", response_model=AccountResponse)
async def toggle_account(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: ToggleAccountRequest = Body(default_factory=ToggleAccountRequest),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """切换单个账号的使能状态 (Enabled/Disabled)。"""
    active_before = account_service.get_active_account()
    was_active = active_before is not None and active_before.id == account_id
    account = account_service.toggle_account_enabled(account_id, req.enabled)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")

    # 如果刚好关闭了当前活跃账号，顺延切到下一个可用账号
    if was_active and not account.enabled:
        from aistudio_api.application.account_orchestrator import try_switch_account

        await try_switch_account(failed_account_id=account_id)
    log.info("账号状态已切换: id=%s, enabled=%s", account.id, account.enabled)
    return to_account_response(account)


@router.put("/{account_id}/group", response_model=AccountResponse)
async def update_account_group(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: UpdateGroupRequest = Body(...),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """更新账号所属业务分组。"""
    account = account_service.update_account_group(account_id, req.group)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    log.info("账号分组已更新: id=%s, group=%s", account.id, account.group)
    return to_account_response(account)


@router.put("/{account_id}/notes", response_model=AccountResponse)
async def update_account_notes(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: UpdateNotesRequest = Body(...),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """更新账号备注。"""
    account = account_service.update_account_notes(account_id, req.notes)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    return to_account_response(account)


@router.get("/groups/list", response_model=list[str])
async def list_groups(
    account_service: AccountService = Depends(get_account_service),
) -> list[str]:
    """列出当前存在的所有分组名称。"""
    return account_service.list_groups()


@router.post("/groups/{group_name:path}/toggle")
async def batch_toggle_group(
    group_name: str,
    enabled: bool = Body(..., embed=True),
    account_service: AccountService = Depends(get_account_service),
) -> dict[str, object]:
    """按分组批量启用或停用账号（兼容含 / 的分组名）。"""
    active_before = account_service.get_active_account()
    updated = account_service.batch_toggle_group(group_name, enabled)
    if active_before and active_before.group == group_name and not enabled:
        from aistudio_api.application.account_orchestrator import try_switch_account

        await try_switch_account(failed_account_id=active_before.id)
    return {"ok": True, "count": len(updated), "group": group_name, "enabled": enabled}


# ─── 预设方案 (Presets) REST 路由 ───
@router.get("/presets/list", response_model=list[PresetResponse])
async def list_presets(
    account_service: AccountService = Depends(get_account_service),
) -> list[PresetResponse]:
    """获取所有可用预设方案列表。"""
    presets = account_service.list_presets()
    return [PresetResponse.model_validate(p.to_dict()) for p in presets]


@router.post("/presets", response_model=PresetResponse)
async def create_preset(
    req: CreatePresetRequest,
    account_service: AccountService = Depends(get_account_service),
) -> PresetResponse:
    """创建自定义预设方案。"""
    import secrets

    from aistudio_api.infrastructure.account.account_store import AccountPreset

    pid = f"preset_{secrets.token_hex(4)}"
    preset = AccountPreset(
        id=pid,
        name=req.name.strip() or "自定义方案",
        description=req.description.strip(),
        action=req.action,
        account_ids=req.account_ids,
        target_tiers=req.target_tiers,
        target_groups=req.target_groups,
        is_system=False,
    )
    saved = account_service.save_preset(preset)
    return PresetResponse.model_validate(saved.to_dict())


@router.post("/presets/snapshot", response_model=PresetResponse)
async def create_snapshot_preset(
    req: SnapshotPresetRequest,
    account_service: AccountService = Depends(get_account_service),
) -> PresetResponse:
    """将当前所有启用账号一键快照保存为新预设方案。"""
    saved = account_service.create_snapshot_preset(req.name, req.description)
    log.info("已创建预设快照: name=%s, id=%s", saved.name, saved.id)
    return PresetResponse.model_validate(saved.to_dict())


@router.delete("/presets/{preset_id}")
async def delete_preset(
    preset_id: str,
    account_service: AccountService = Depends(get_account_service),
) -> dict[str, bool]:
    """删除自定义预设方案。"""
    try:
        ok = account_service.delete_preset(preset_id)
        if not ok:
            raise HTTPException(status_code=404, detail="预设方案不存在")
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/presets/{preset_id}/apply", response_model=ApplyPresetResponse)
async def apply_preset(
    preset_id: str,
    account_service: AccountService = Depends(get_account_service),
) -> ApplyPresetResponse:
    """一键应用预设方案，原子切换账号使能状态。"""
    try:
        preset, en_ids, dis_ids = account_service.apply_preset(preset_id)
        # 检查当前活跃账号是否有效，若失效则顺延切换
        active_acc = account_service.get_active_account()
        from aistudio_api.application.account_orchestrator import try_switch_account

        if not active_acc or not active_acc.enabled or active_acc.id in dis_ids:
            await try_switch_account(
                failed_account_id=active_acc.id if active_acc else None
            )
        else:
            await try_switch_account()

        log.info(
            "已应用预设: name=%s, 启用=%d, 停用=%d",
            preset.name,
            len(en_ids),
            len(dis_ids),
        )
        return ApplyPresetResponse(
            ok=True,
            preset_id=preset.id,
            preset_name=preset.name,
            enabled_count=len(en_ids),
            disabled_count=len(dis_ids),
            enabled_account_ids=en_ids,
            disabled_account_ids=dis_ids,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@router.post("/import-cookies", response_model=ImportCookiesResponse)
async def import_cookies(
    req: ImportCookiesRequest,
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> ImportCookiesResponse:
    """从 Cookie 导入账号（支持 JSON 数组、Netscape、KV 或 JSON 对象）。"""
    raw_text = req.cookies.strip()
    imported_is_trial: bool | None = None
    if raw_text.startswith(("{", "[")):
        with contextlib.suppress(Exception):
            parsed_json = json.loads(raw_text)
            # Check if this is a multi-account bundle
            bundle_list: list[object] | None = None
            if (
                isinstance(parsed_json, dict)
                and "accounts" in parsed_json
                and isinstance(parsed_json["accounts"], list)
            ):
                bundle_list = parsed_json["accounts"]
            elif (
                isinstance(parsed_json, list)
                and len(parsed_json) > 0
                and isinstance(parsed_json[0], dict)
                and "cookies" in parsed_json[0]
            ):
                bundle_list = parsed_json

            def _clean_opt_email(val: object) -> str | None:
                if not isinstance(val, str):
                    return None
                cleaned = val.strip()
                if not cleaned or cleaned.lower() in ("none", "null", "undefined"):
                    return None
                return cleaned

            def _clean_auth_user(val: object) -> str:
                import re

                if val is None or isinstance(val, bool):
                    return "0"
                cleaned = str(val).strip()
                if not cleaned or cleaned.lower() in ("none", "null", "undefined"):
                    return "0"
                if not re.fullmatch(r"\d{1,2}", cleaned):
                    return "0"
                return cleaned

            if bundle_list:
                bundle_req = ImportBundleRequest(
                    accounts=[
                        BundleAccountItem(
                            name=str(a.get("name") or "Google Account"),
                            email=_clean_opt_email(a.get("email")),
                            cookies=str(a.get("cookies") or ""),
                            auth_user=_clean_auth_user(
                                a.get("auth_user")
                                if a.get("auth_user") is not None
                                else a.get("authUser")
                            ),
                            tier=str(a.get("tier") or a.get("g1Tier") or "Free"),
                        )
                        for a in bundle_list
                        if isinstance(a, dict) and a.get("cookies")
                    ]
                )
                bundle_res = await import_bundle(
                    bundle_req, account_service, runtime_state
                )
                first_id = (
                    bundle_res.accounts[0].id if bundle_res.accounts else "bundle"
                )
                return ImportCookiesResponse(
                    account_id=first_id,
                    name=f"已成功批量导入 {bundle_res.imported_count} 个账号",
                    cookie_count=bundle_res.imported_count,
                    auth_user="0",
                )

            # Single account JSON export
            if isinstance(parsed_json, dict):
                if (
                    "authUser" in parsed_json
                    and parsed_json["authUser"] is not None
                    and req.auth_user == "0"
                ):
                    req.auth_user = _clean_auth_user(parsed_json["authUser"])
                if (
                    "g1Tier" in parsed_json
                    and parsed_json["g1Tier"] is not None
                    and not req.tier
                ):
                    tm_tier = str(parsed_json["g1Tier"]).upper()
                    if ":TRIAL" in tm_tier:
                        imported_is_trial = True
                        tm_tier = tm_tier.split(":", 1)[0]
                    if tm_tier == "TIER1":
                        req.tier = "Pro"
                    elif tm_tier == "TIER2":
                        req.tier = "Ultra"
                    elif tm_tier == "TIER0":
                        req.tier = "Free"
                if "is_trial" in parsed_json and parsed_json["is_trial"] is not None:
                    imported_is_trial = bool(parsed_json["is_trial"])
                elif "isTrial" in parsed_json and parsed_json["isTrial"] is not None:
                    imported_is_trial = bool(parsed_json["isTrial"])
                if "email" in parsed_json and not req.email:
                    req.email = _clean_opt_email(parsed_json["email"])
    had_active_account = account_service.get_active_account() is not None
    storage_state = parse_cookie_string(req.cookies)
    raw_cookies = storage_state.get("cookies")
    cookie_list: list[dict[str, object]] = (
        raw_cookies if isinstance(raw_cookies, list) else []
    )
    cookie_count = len(cookie_list)

    if cookie_count == 0:
        raise HTTPException(status_code=400, detail="未解析到有效 cookie")

    import re as _re_au

    if not _re_au.fullmatch(r"\d{1,2}", str(req.auth_user or "").strip()):
        req.auth_user = "0"
    else:
        req.auth_user = str(req.auth_user).strip()

    name = req.name or (
        f"Google Account (u/{req.auth_user})" if req.auth_user != "0" else "导入的账号"
    )

    import secrets

    cid = f"cookie_{secrets.token_hex(4)}"
    detected_email = req.email
    detected_tier = req.tier
    detected_is_trial: bool | None = imported_is_trial
    if not detected_email or not detected_tier:
        raw_cookies_list = storage_state.get("cookies")
        if isinstance(raw_cookies_list, list):
            cookie_dict = {
                str(c.get("name") or ""): str(c.get("value") or "")
                for c in raw_cookies_list
                if isinstance(c, dict) and c.get("name")
            }
            if cookie_dict:
                if not detected_email:
                    with contextlib.suppress(Exception):
                        detected_email = await probe_account_email(
                            cookie_dict, auth_user=req.auth_user or "0"
                        )
                if not detected_tier:
                    with contextlib.suppress(Exception):
                        probed_details = await probe_account_benefit_details(
                            cookie_dict, auth_user=req.auth_user or "0"
                        )
                        probed = probed_details.get("tier")
                        if isinstance(probed, str) and probed and probed != "Free":
                            detected_tier = probed
                        if probed_details.get("is_trial") is not None:
                            detected_is_trial = bool(probed_details.get("is_trial"))
    detected_tier = detected_tier or "Free"
    account = account_service.save_account_from_cookies(
        name=name,
        email=detected_email,
        storage_state=storage_state,
        account_id=req.account_id,
        auth_user=req.auth_user or "0",
        cookie_id=cid,
        tier=detected_tier,
        is_trial=detected_is_trial,
    )
    if runtime_state.rotator:
        runtime_state.rotator.add_account(account.id)
        runtime_state.rotator.clear_cooldown(account.id, preserve_drip=True)
    gateway_session = runtime_state.client.session if runtime_state.client else None
    active_acc = account_service.get_active_account()
    if gateway_session is not None and (
        not had_active_account or (active_acc and active_acc.id == account.id)
    ):
        from aistudio_api.application.account_orchestrator import (
            activate_account_locked,
        )

        with contextlib.suppress(ValueError):
            await activate_account_locked(
                account.id,
                account_svc=account_service,
                session=gateway_session,
                require_enabled=True,
            )
    return ImportCookiesResponse(
        account_id=account.id,
        name=account.name,
        cookie_count=cookie_count,
        auth_user=account.auth_user,
        tier=account.tier,
    )


@router.post("/probe-import", response_model=ProbeAndImportResponse)
async def probe_and_import(
    req: ProbeAndImportRequest,
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> ProbeAndImportResponse:
    """探测 Cookie 中的多个已登录账号并批量导入。"""
    from aistudio_api.infrastructure.account.cookie_parser import (
        AccountProbeError,
        parse_cookie_string,
        probe_google_accounts_infinite,
    )

    had_active_account = account_service.get_active_account() is not None
    try:
        probed = await probe_google_accounts_infinite(req.cookies)
    except AccountProbeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if not probed:
        raise HTTPException(status_code=400, detail="未探测到有效已登录 Google 账号")

    storage_state = parse_cookie_string(req.cookies)
    prefix = req.name_prefix.strip() if req.name_prefix else "Google Account"
    import secrets

    cid = f"cookie_{secrets.token_hex(4)}"
    metas = account_service.batch_import_accounts(
        probed_list=probed,
        storage_state=storage_state,
        prefix=prefix,
        cookie_id=cid,
    )
    rotator = getattr(runtime_state, "rotator", None)
    if rotator:
        for meta in metas:
            rotator.add_account(meta.id)
            rotator.clear_cooldown(meta.id, preserve_drip=True)

    imported_accounts = [to_account_response(account) for account in metas]

    client_obj = getattr(runtime_state, "client", None)
    active_account = account_service.get_active_account()
    imported_ids = {meta.id for meta in metas}
    reload_id = (
        metas[0].id
        if not had_active_account and metas
        else active_account.id
        if active_account is not None and active_account.id in imported_ids
        else None
    )
    if reload_id is not None and client_obj is not None:
        gateway_session = client_obj.session
        if gateway_session is not None:
            from aistudio_api.application.account_orchestrator import (
                activate_account_locked,
            )

            with contextlib.suppress(ValueError):
                await activate_account_locked(
                    reload_id,
                    account_svc=account_service,
                    session=gateway_session,
                    require_enabled=True,
                )
    log.info("Cookie 探活完成: 导入账号数=%d", len(imported_accounts))
    return ProbeAndImportResponse(
        imported_count=len(imported_accounts),
        accounts=imported_accounts,
    )


@router.post("/import-bundle", response_model=ImportBundleResponse)
async def import_bundle(
    req: ImportBundleRequest,
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> ImportBundleResponse:
    """批量导入多个账号的凭据 Bundle（支持传入 JSON 文本、直接解析列表或服务器本地文件路径）。"""
    import json
    import secrets
    from pathlib import Path

    from aistudio_api.infrastructure.account.cookie_parser import parse_cookie_string

    items_to_import: list[dict[str, object]] = []

    if req.accounts:
        for a in req.accounts:
            items_to_import.append(
                {
                    "name": a.name or "Google Account",
                    "email": a.email,
                    "cookies": a.cookies,
                    "auth_user": a.auth_user or "0",
                    "tier": a.tier or "",
                }
            )
    elif req.content:
        try:
            raw_data = json.loads(req.content)
        except Exception as e:
            raise HTTPException(
                status_code=400, detail=f"JSON 内容解析失败: {e}"
            ) from e
        if isinstance(raw_data, list):
            raw_list = raw_data
        elif isinstance(raw_data, dict):
            raw_list = raw_data.get("accounts") or raw_data.get("profiles") or []
        else:
            raw_list = []
        for item in raw_list:
            if isinstance(item, dict) and item.get("cookies"):
                items_to_import.append(item)
    elif req.file_path:
        from aistudio_api.config import resolve_data_dir

        data_root = resolve_data_dir().resolve()
        try:
            fpath = Path(req.file_path).expanduser().resolve()
            is_inside = fpath.is_relative_to(data_root)
        except Exception:
            is_inside = False
            fpath = Path()
        if not is_inside:
            raise HTTPException(
                status_code=400,
                detail="安全限制：file_path 仅允许读取数据目录 (data/) 内的文件，请使用粘贴/上传内容导入",
            )
        if not fpath.is_file():
            raise HTTPException(status_code=404, detail="指定的导入文件不存在")
        try:
            raw_text = fpath.read_text(encoding="utf-8")
            raw_data = json.loads(raw_text)
        except Exception as e:
            raise HTTPException(
                status_code=400, detail=f"读取或解析文件失败: {e}"
            ) from e
        if isinstance(raw_data, list):
            raw_list = raw_data
        elif isinstance(raw_data, dict):
            raw_list = raw_data.get("accounts") or raw_data.get("profiles") or []
        else:
            raw_list = []
        for item in raw_list:
            if isinstance(item, dict) and item.get("cookies"):
                items_to_import.append(item)
    else:
        raise HTTPException(
            status_code=400,
            detail="请提供 accounts 列表、content JSON 文本或 file_path 本地文件路径",
        )

    if not items_to_import:
        raise HTTPException(
            status_code=400, detail="未解析到任何包含有效 cookies 的账号条目"
        )

    had_active_account = account_service.get_active_account() is not None
    imported_accounts: list[AccountResponse] = []
    for idx, item in enumerate(items_to_import):
        raw_cookies_val = item.get("cookies")
        if isinstance(raw_cookies_val, (list, dict)):
            raw_cookie_str = json.dumps(raw_cookies_val, ensure_ascii=False)
        else:
            raw_cookie_str = str(raw_cookies_val or "")
        if not raw_cookie_str.strip():
            continue
        storage_state = parse_cookie_string(raw_cookie_str)
        if not storage_state.get("cookies"):
            continue

        acc_name = str(item.get("name") or f"Account {idx + 1}")
        raw_em = item.get("email")
        acc_email = (
            raw_em.strip()
            if isinstance(raw_em, str)
            and raw_em.strip()
            and raw_em.strip().lower() not in ("none", "null", "undefined")
            else None
        )
        raw_au = (
            item.get("auth_user")
            if item.get("auth_user") is not None
            else item.get("authUser")
        )
        import re as _re

        _au_cand = (
            str(raw_au).strip()
            if raw_au is not None and not isinstance(raw_au, bool)
            else ""
        )
        acc_auth_user = _au_cand if _re.fullmatch(r"\d{1,2}", _au_cand) else "0"
        acc_tier = str(item.get("tier") or "")
        acc_is_trial: bool | None = (
            bool(item.get("is_trial"))
            if "is_trial" in item and item.get("is_trial") is not None
            else (
                bool(item.get("isTrial"))
                if "isTrial" in item and item.get("isTrial") is not None
                else None
            )
        )
        if not acc_email or not acc_tier:
            raw_cookies_list = storage_state.get("cookies")
            if isinstance(raw_cookies_list, list):
                cookie_dict = {
                    str(c.get("name") or ""): str(c.get("value") or "")
                    for c in raw_cookies_list
                    if isinstance(c, dict) and c.get("name")
                }
                if cookie_dict:
                    if not acc_email:
                        with contextlib.suppress(Exception):
                            acc_email = await probe_account_email(
                                cookie_dict, auth_user=acc_auth_user
                            )
                    if not acc_tier:
                        with contextlib.suppress(Exception):
                            probed_details = await probe_account_benefit_details(
                                cookie_dict, auth_user=acc_auth_user
                            )
                            probed = probed_details.get("tier")
                            if isinstance(probed, str) and probed and probed != "Free":
                                acc_tier = probed
                            if probed_details.get("is_trial") is not None:
                                acc_is_trial = bool(probed_details.get("is_trial"))
        acc_tier = acc_tier or "Free"
        cid = f"cookie_{secrets.token_hex(4)}"

        account = account_service.save_account_from_cookies(
            name=acc_name,
            email=acc_email,
            storage_state=storage_state,
            auth_user=acc_auth_user,
            cookie_id=cid,
            tier=acc_tier,
            is_trial=acc_is_trial,
        )
        rotator = getattr(runtime_state, "rotator", None)
        if rotator:
            rotator.add_account(account.id)
            rotator.clear_cooldown(account.id, preserve_drip=True)
        imported_accounts.append(to_account_response(account))
    active_account = account_service.get_active_account()
    imported_ids = {account.id for account in imported_accounts}
    reload_id = (
        imported_accounts[0].id
        if not had_active_account and imported_accounts
        else active_account.id
        if active_account is not None and active_account.id in imported_ids
        else None
    )
    if reload_id is not None:
        client_obj = getattr(runtime_state, "client", None)
        if client_obj is not None and client_obj.session is not None:
            from aistudio_api.application.account_orchestrator import (
                activate_account_locked,
            )

            with contextlib.suppress(ValueError):
                await activate_account_locked(
                    reload_id,
                    account_svc=account_service,
                    session=client_obj.session,
                    require_enabled=True,
                )
        else:
            account_service.set_active_account(reload_id)
    log.info("批量导入完成: 导入账号数=%d", len(imported_accounts))
    return ImportBundleResponse(
        imported_count=len(imported_accounts),
        accounts=imported_accounts,
    )
