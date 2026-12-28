"""Shared FastAPI dependencies."""

from __future__ import annotations

import secrets

from fastapi import HTTPException, Request

from aistudio_api.config import settings
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.utils.logger import get_logger

from .state import runtime_state

logger = get_logger("auth")


def _extract_header_token(request: Request) -> str | None:
    """仅从 HTTP 请求头提取凭据（禁止管理后台密码通过 ?key= URL 查询参数泄露到日志与历史）。"""
    goog_key = (request.headers.get("x-goog-api-key") or "").strip()
    if goog_key:
        return goog_key

    api_key = (request.headers.get("x-api-key") or "").strip()
    if api_key:
        return api_key

    authorization = (request.headers.get("authorization") or "").strip()
    if not authorization:
        return None

    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None

    token = token.strip()
    return token or None


def _extract_request_token(request: Request) -> str | None:
    # 1. Google Gemini standard query param: ?key=...
    query_key = request.query_params.get("key")
    if query_key and query_key.strip():
        return query_key.strip()

    return _extract_header_token(request)


def _safe_compare_digest(a: str, b: str) -> bool:
    """支持中文及任意 Unicode 字符的常量时间字符串比较。

    同时兼容 HTTP 请求头按 ISO-8859-1 (latin-1) 解码后传入的 UTF-8 字节串。
    """
    expected_bytes = b.encode("utf-8")
    if secrets.compare_digest(a.encode("utf-8"), expected_bytes):
        return True
    try:
        if secrets.compare_digest(a.encode("latin-1"), expected_bytes):
            return True
    except UnicodeEncodeError:
        pass
    return False


def _is_foreign_web_origin(request: Request) -> bool:
    """请求是否由浏览器里的外部公网网页发起（本机/局域网页面、扩展、桌面客户端等不算）。"""
    from urllib.parse import urlparse

    from aistudio_api.infrastructure.utils.activity_log import is_local_or_lan_hostname

    origin = str(request.headers.get("origin") or "").strip().lower()
    if not origin:
        return False
    if origin == "null":
        return True
    try:
        parsed = urlparse(origin)
        return parsed.scheme in ("http", "https") and not is_local_or_lan_hostname(
            parsed.hostname
        )
    except ValueError:
        return True


def require_local_extension(request: Request) -> None:
    """浏览器扩展专属守卫：本机直连免密抗攻击，跨设备/远程推送必须验证目标网关的后台管理密码。

    安全防线：
    1. 严禁普通网页通过浏览器跨域/跨站调用（若携带 Origin 必须为本项目官方 Chrome/Edge 扩展或 Firefox 扩展；
       若携带 Sec-Fetch-Site=cross-site 且非允许的扩展 Origin 一律 403 拒绝）；
    2. 本机回环直连（127.0.0.1 / ::1、无任何反代/隧道转发头、Host 为本机地址、非 HTTP/1.0）：
       完全免管理密码且不受公网防爆破 429 锁定影响；
    3. 非本机访问（局域网其他设备、VPS 公网、反向代理或隧道远程推送 Cookie）：
       强制执行完整后台管理密码与 IP 黑白名单校验（目标网关未设后台密码时一律 403 拒绝远程推送）。
    """
    from aistudio_api.infrastructure.utils.access_audit import record_access_event
    from aistudio_api.infrastructure.utils.activity_log import (
        is_direct_local_request,
        resolve_access_ip,
    )

    client_ip = resolve_access_ip(request)
    ua = request.headers.get("user-agent") or ""
    path = request.url.path

    origin = (request.headers.get("origin") or "").strip()
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if origin or sec_fetch_site == "cross-site":
        from aistudio_api.api.app import _is_allowed_extension_origin

        if not (origin and _is_allowed_extension_origin(origin, path)):
            record_access_event(
                decision="blocked",
                scope="csrf",
                client_ip=client_ip,
                method=request.method,
                path=path,
                status=403,
                code="extension_origin_forbidden",
                reason=f"已拦截非官方扩展来源访问扩展接口 (Origin={origin[:80] or 'none'})",
                user_agent=ua,
            )
            raise HTTPException(
                status_code=403,
                detail={
                    "message": "仅允许本项目专用浏览器扩展访问该接口",
                    "code": "extension_origin_forbidden",
                },
            )

    # 本机直连：免管理密码，不受后台防爆破锁定影响
    if is_direct_local_request(request):
        return

    # 跨设备/远程给其他网关推送 Cookie：目标网关必须已设置后台登录密码且校验通过
    from aistudio_api.application.admin_access import is_web_auth_enabled

    if not is_web_auth_enabled():
        record_access_event(
            decision="blocked",
            scope="admin",
            client_ip=client_ip,
            method=request.method,
            path=path,
            status=403,
            code="remote_extension_requires_password",
            reason="向其他设备推送 Cookie 必须先在目标网关设置后台登录密码，已拦截免密远程扩展访问",
            user_agent=ua,
        )
        raise HTTPException(
            status_code=403,
            detail={
                "message": "扩展向其他设备推送 Cookie 必须先在目标网关设置后台登录密码（本机直连无需密码）",
                "code": "remote_extension_requires_password",
            },
        )

    require_web_auth(request)


def evaluate_admin_access(request: Request) -> dict[str, object]:
    """判定当前请求能否进入后台登录环节（IP 名单 + 免密只限本机），供鉴权依赖与 /auth/check 共用。

    返回 ``allowed / code / message / client_ip / mode / reason / can_request_approval / is_pending / auth_enabled``；
    ``allowed`` 为真只表示可以继续，若 ``auth_enabled`` 为真仍需校验密码。
    """
    from aistudio_api.application.admin_access import (
        ADMIN_CONFIG_LOCKED_MESSAGE,
        admin_access_store,
        is_admin_config_locked,
        is_web_auth_enabled,
    )
    from aistudio_api.infrastructure.utils.activity_log import (
        is_direct_local_request,
        resolve_access_ip,
    )

    client_ip = resolve_access_ip(request)
    decision: dict[str, object] = dict(admin_access_store.evaluate(client_ip))
    decision["auth_enabled"] = is_web_auth_enabled()
    if not decision["allowed"]:
        return decision

    code = message = ""
    if is_admin_config_locked():
        code, message = "admin_config_corrupted", ADMIN_CONFIG_LOCKED_MESSAGE
    elif (
        not decision["auth_enabled"]
        and decision["reason"] != "whitelisted"
        and not is_direct_local_request(request)
    ):
        # 没有密码时只允许“本机程序直接访问本机地址”。仅看来源 IP 是 127.0.0.1 不够：
        # 同机反代 / 隧道转发的外网请求、DNS 重绑定网页，看起来同样来自 127.0.0.1
        code = "remote_admin_requires_password"
        message = (
            "尚未设置后台登录密码，因此只能在运行本服务的电脑上用 http://127.0.0.1 打开后台。"
            "远程访问，或经过反向代理 / 内网穿透 / 自定义域名访问时，必须先设置密码："
            "请在本机打开后台设置，或设置环境变量 AISTUDIO_WEB_PASSWORD 后重启。"
        )
    if code:
        decision.update(
            allowed=False, code=code, message=message, can_request_approval=False, is_pending=False
        )
    return decision


def require_web_auth(request: Request) -> None:
    """保护管理控制台与密钥管理路由（IP 黑白名单 + 后台登录密码）。"""
    if getattr(request.state, "_preauth_web_auth_verified", False):
        return
    from aistudio_api.application.admin_access import (
        admin_access_store,
        auth_rate_limiter,
        verify_web_password,
    )
    from aistudio_api.infrastructure.utils.access_audit import record_access_event
    from aistudio_api.infrastructure.utils.activity_log import resolve_access_ip

    decision = evaluate_admin_access(request)
    client_ip = resolve_access_ip(request)
    ua = request.headers.get("user-agent") or ""
    if not decision["allowed"]:
        if decision["can_request_approval"]:
            admin_access_store.record_pending_request(
                client_ip,
                user_agent=ua,
                path=request.url.path,
            )
        status_code = 503 if decision["code"] == "admin_config_corrupted" else 403
        record_access_event(
            decision="blocked",
            scope="admin",
            client_ip=client_ip,
            method=request.method,
            path=request.url.path,
            status=status_code,
            code=str(decision["code"] or "admin_blocked"),
            reason=str(decision["message"] or "后台访问被拦截"),
            user_agent=ua,
        )
        raise HTTPException(
            status_code=status_code,
            detail={
                "message": decision["message"],
                "code": decision["code"],
                "client_ip": decision["client_ip"],
                "can_request_approval": decision["can_request_approval"],
                "pending": bool(decision["can_request_approval"]),
            },
        )
    if not decision["auth_enabled"]:
        record_access_event(
            decision="allowed",
            scope="admin",
            client_ip=client_ip,
            method=request.method,
            path=request.url.path,
            status=200,
            code="local_keyless_ok" if decision.get("reason") != "whitelisted" else "whitelist_ok",
            reason="白名单 IP 免密放行" if decision.get("reason") == "whitelisted" else "本机免密访问通过",
            identity="白名单放行" if decision.get("reason") == "whitelisted" else "本机免密",
            user_agent=ua,
        )
        return

    allowed_rate, retry_after = auth_rate_limiter.check_auth_allowed(client_ip)
    if not allowed_rate:
        msg = f"管理密码连续输错次数过多，请 {retry_after} 秒后再试"
        record_access_event(
            decision="blocked",
            scope="admin",
            client_ip=client_ip,
            method=request.method,
            path=request.url.path,
            status=429,
            code="admin_rate_limited",
            reason=msg,
            user_agent=ua,
        )
        raise HTTPException(
            status_code=429,
            detail=msg,
            headers={"Retry-After": str(retry_after)},
        )

    token = _extract_header_token(request)
    if token and verify_web_password(token):
        auth_rate_limiter.record_auth_success(client_ip)
        record_access_event(
            decision="allowed",
            scope="admin",
            client_ip=client_ip,
            method=request.method,
            path=request.url.path,
            status=200,
            code="admin_password_ok",
            reason="后台管理密码验证通过",
            identity="管理员密码",
            user_agent=ua,
        )
        return
    locked, lock_sec = auth_rate_limiter.record_auth_failure(client_ip, token)
    if locked:
        logger.warning("后台密码连续输错次数过多，已锁定来源: ip=%s, 时长=%d 秒", client_ip, lock_sec)
        msg = f"管理密码连续输错次数过多，已临时锁定 {lock_sec} 秒"
        record_access_event(
            decision="blocked",
            scope="admin",
            client_ip=client_ip,
            method=request.method,
            path=request.url.path,
            status=429,
            code="admin_rate_locked",
            reason=msg,
            user_agent=ua,
        )
        raise HTTPException(
            status_code=429,
            detail=msg,
            headers={"Retry-After": str(lock_sec)},
        )
    record_access_event(
        decision="blocked",
        scope="admin",
        client_ip=client_ip,
        method=request.method,
        path=request.url.path,
        status=401,
        code="admin_password_missing" if not token else "admin_password_invalid",
        reason="缺少后台管理密码" if not token else "后台管理密码不正确",
        user_agent=ua,
    )
    raise HTTPException(
        status_code=401,
        detail="管理控制台鉴权失败，请输入正确的管理密码",
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_api_key(request: Request) -> None:
    """保护对外 Gemini API 路由 (通过 config.yaml 中的 api_keys 配置)。"""
    if getattr(request.state, "_preauth_api_key_verified", False):
        return
    from aistudio_api.application.api_key_policy import (
        is_api_key_expired,
        purge_expired_api_keys,
    )
    from aistudio_api.application.admin_access import (
        admin_access_store,
        auth_rate_limiter,
        is_web_auth_enabled,
        verify_web_password,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_api_key_items,
        get_configured_api_keys,
        is_config_corrupted,
    )
    from aistudio_api.infrastructure.utils import activity_log
    from aistudio_api.infrastructure.utils.access_audit import record_access_event

    client_ip = activity_log.resolve_access_ip(request)
    ua = request.headers.get("user-agent") or ""
    token = _extract_request_token(request)
    raw_items = get_configured_api_key_items()
    config_corrupted, config_err = is_config_corrupted()
    if any(
        is_api_key_expired(item) and not item.get("expired")
        for item in raw_items
    ):
        purge_expired_api_keys()
        raw_items = get_configured_api_key_items()

    if token:
        for item in raw_items:
            if str(item.get("key") or "") == token and is_api_key_expired(item):
                logger.warning("API 鉴权失败: 客户端=%s, API Key 已过期", client_ip)
                record_access_event(
                    decision="blocked",
                    scope="api",
                    client_ip=client_ip,
                    method=request.method,
                    path=request.url.path,
                    status=401,
                    code="api_key_expired",
                    reason="API Key 已过期，拒绝调用",
                    identity=activity_log.mask_api_key(token, note=str(item.get("note") or item.get("name") or "")),
                    user_agent=ua,
                )
                raise HTTPException(
                    status_code=401,
                    detail={
                        "message": "API key has expired.",
                        "type": "authentication_error",
                        "code": "api_key_expired",
                    },
                    headers={"WWW-Authenticate": "Bearer"},
                )

    configured_keys = get_configured_api_keys()
    all_valid_keys = configured_keys | settings.api_keys
    has_any_configured_key = bool(raw_items) or bool(settings.api_keys)
    has_web_password = is_web_auth_enabled()

    # 配置文件在启动时已损坏且无上一份有效配置可回退时，绝不允许 Fail-Open 退化为免密调用！
    if config_corrupted:
        if token and token in settings.api_keys:
            label = activity_log.mask_api_key(token)
            request.state.api_key_token = token
            request.state.is_admin_api_token = False
            request.state.api_key_label = label
            record_access_event(
                decision="allowed",
                scope="api",
                client_ip=client_ip,
                method=request.method,
                path=request.url.path,
                status=200,
                code="api_key_ok",
                reason="环境变量 API Key 鉴权通过",
                identity=label,
                user_agent=ua,
            )
            return
        if (
            token
            and has_web_password
            and admin_access_store.evaluate(client_ip)["allowed"]
            and auth_rate_limiter.check_auth_allowed(client_ip)[0]
            and verify_web_password(token)
        ):
            auth_rate_limiter.record_auth_success(client_ip)
            request.state.api_key_token = token
            request.state.is_admin_api_token = True
            request.state.api_key_label = "管理员密码"
            record_access_event(
                decision="allowed",
                scope="api",
                client_ip=client_ip,
                method=request.method,
                path=request.url.path,
                status=200,
                code="admin_password_ok",
                reason="管理员密码作为 API 凭据通过",
                identity="管理员密码",
                user_agent=ua,
            )
            return
        logger.error("config.yaml 已损坏且无法加载 API Key 策略，拒绝请求以防免密越权: %s", config_err)
        record_access_event(
            decision="blocked",
            scope="api",
            client_ip=client_ip,
            method=request.method,
            path=request.url.path,
            status=503,
            code="config_corrupted",
            reason="config.yaml 损坏，已触发安全锁闭拦截",
            user_agent=ua,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "message": "Server config.yaml is corrupted and API key policy could not be loaded. Please fix config.yaml.",
                "type": "service_unavailable",
                "code": "config_corrupted",
            },
        )

    # 当尚未配置任何 API Key（含已过期/禁用记录）时，仅允许本机或局域网直连免 Key 连接；
    # 公网/VPS 远程来源、反向代理、内网穿透隧道及外部公网网页绝不允许免 Key 调用（防扫描盗刷号池额度）！
    if not all_valid_keys and not has_any_configured_key:
        if activity_log.is_direct_lan_or_local_request(request) and not _is_foreign_web_origin(request):
            is_local_only = activity_log.is_direct_local_request(request)
            request.state.api_key_label = "本机免密" if is_local_only else "局域网免密"
            record_access_event(
                decision="allowed",
                scope="api",
                client_ip=client_ip,
                method=request.method,
                path=request.url.path,
                status=200,
                code="local_keyless_ok" if is_local_only else "lan_keyless_ok",
                reason="本机免密 API 调用通过" if is_local_only else "局域网直连免密 API 调用通过",
                identity="本机免密" if is_local_only else "局域网免密",
                user_agent=ua,
            )
            return
        logger.warning("拦截远程或外部网页的免密 API 调用（尚未配置任何 API Key）: ip=%s, path=%s", client_ip, request.url.path)
        record_access_event(
            decision="blocked",
            scope="api",
            client_ip=client_ip,
            method=request.method,
            path=request.url.path,
            status=401,
            code="remote_api_key_required",
            reason="公网、反代/隧道或外部网页在未配置 API Key 时尝试免密调用，已拦截（免 Key 仅限本机与局域网直连）",
            user_agent=ua,
        )
        raise HTTPException(
            status_code=401,
            detail={
                "message": "Public or proxied API access requires an API key (keyless access is limited to localhost and direct LAN). Please create an API key in the admin console.",
                "type": "authentication_error",
                "code": "remote_api_key_required",
            },
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not token:
        logger.warning("API 鉴权失败: 客户端=%s, 缺少 API Key", client_ip)
        record_access_event(
            decision="blocked",
            scope="api",
            client_ip=client_ip,
            method=request.method,
            path=request.url.path,
            status=401,
            code="api_key_missing",
            reason="未提供 API Key，拒绝调用",
            user_agent=ua,
        )
        raise HTTPException(
            status_code=401,
            detail={
                "message": "Invalid or missing API key. Pass via 'x-goog-api-key' header, 'key' query parameter, or 'Authorization: Bearer <key>'",
                "type": "authentication_error",
            },
            headers={"WWW-Authenticate": "Bearer"},
        )

    if token in all_valid_keys:
        note = ""
        for item in raw_items:
            if str(item.get("key") or "") == token:
                note = str(item.get("note") or item.get("name") or "").strip()
                break
        label = activity_log.mask_api_key(token, note=note)
        request.state.api_key_token = token
        request.state.is_admin_api_token = False
        request.state.api_key_label = label
        record_access_event(
            decision="allowed",
            scope="api",
            client_ip=client_ip,
            method=request.method,
            path=request.url.path,
            status=200,
            code="api_key_ok",
            reason=f"API Key 鉴权通过 ({label})" if label else "API Key 鉴权通过",
            identity=label,
            user_agent=ua,
        )
        return

    # 匹配管理密码（仅允许通过 IP 黑白名单且未触发防爆破锁定的客户端使用管理员密码作超级 API Token）
    if (
        token
        and has_web_password
        and admin_access_store.evaluate(client_ip)["allowed"]
        and auth_rate_limiter.check_auth_allowed(client_ip)[0]
    ):
        if verify_web_password(token):
            auth_rate_limiter.record_auth_success(client_ip)
            request.state.api_key_token = token
            request.state.is_admin_api_token = True
            request.state.api_key_label = "管理员密码"
            record_access_event(
                decision="allowed",
                scope="api",
                client_ip=client_ip,
                method=request.method,
                path=request.url.path,
                status=200,
                code="admin_password_ok",
                reason="管理员密码作为 API 凭据通过",
                identity="管理员密码",
                user_agent=ua,
            )
            return
        auth_rate_limiter.record_auth_failure(client_ip, token)
    logger.warning("API 鉴权失败: 客户端=%s, API Key 无效", client_ip)
    record_access_event(
        decision="blocked",
        scope="api",
        client_ip=client_ip,
        method=request.method,
        path=request.url.path,
        status=401,
        code="api_key_invalid",
        reason="无效的 API Key，拒绝调用",
        identity=activity_log.mask_api_key(token),
        user_agent=ua,
    )
    raise HTTPException(
        status_code=401,
        detail={
            "message": "Invalid API key provided",
            "type": "authentication_error",
        },
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_client() -> AIStudioClient:
    if runtime_state.client is None:
        logger.error("客户端未初始化，无法处理请求")
        raise HTTPException(
            503,
            detail={"message": "Client not initialized", "type": "service_unavailable"},
        )
    return runtime_state.client


def get_account_service():
    if runtime_state.account_service is None:
        logger.error("账号服务未初始化，无法处理请求")
        raise HTTPException(
            503,
            detail={
                "message": "Account service not initialized",
                "type": "service_unavailable",
            },
        )
    return runtime_state.account_service


def get_runtime_state():
    return runtime_state
