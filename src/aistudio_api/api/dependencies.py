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
    """请求是否由浏览器里的外部网页发起（扩展、桌面客户端等非 http 来源不算）。"""
    from urllib.parse import urlparse

    from aistudio_api.infrastructure.utils.activity_log import is_local_hostname

    origin = str(request.headers.get("origin") or "").strip().lower()
    if not origin:
        return False
    if origin == "null":
        return True
    try:
        parsed = urlparse(origin)
        return parsed.scheme in ("http", "https") and not is_local_hostname(parsed.hostname)
    except ValueError:
        return True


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
    from aistudio_api.application.admin_access import (
        admin_access_store,
        auth_rate_limiter,
        verify_web_password,
    )
    from aistudio_api.infrastructure.utils.activity_log import resolve_access_ip

    decision = evaluate_admin_access(request)
    client_ip = resolve_access_ip(request)
    if not decision["allowed"]:
        if decision["can_request_approval"]:
            admin_access_store.record_pending_request(
                client_ip,
                user_agent=request.headers.get("user-agent") or "",
                path=request.url.path,
            )
        raise HTTPException(
            status_code=503 if decision["code"] == "admin_config_corrupted" else 403,
            detail={
                "message": decision["message"],
                "code": decision["code"],
                "client_ip": decision["client_ip"],
                "can_request_approval": decision["can_request_approval"],
                "pending": bool(decision["can_request_approval"]),
            },
        )
    if not decision["auth_enabled"]:
        return

    allowed_rate, retry_after = auth_rate_limiter.check_auth_allowed(client_ip)
    if not allowed_rate:
        raise HTTPException(
            status_code=429,
            detail=f"管理密码连续输错次数过多，请 {retry_after} 秒后再试",
            headers={"Retry-After": str(retry_after)},
        )

    token = _extract_header_token(request)
    if token and verify_web_password(token):
        auth_rate_limiter.record_auth_success(client_ip)
        return
    locked, lock_sec = auth_rate_limiter.record_auth_failure(client_ip, token)
    if locked:
        logger.warning("后台密码连续输错次数过多，已锁定来源: ip=%s, 时长=%d 秒", client_ip, lock_sec)
    if locked:
        raise HTTPException(
            status_code=429,
            detail=f"管理密码连续输错次数过多，已临时锁定 {lock_sec} 秒",
            headers={"Retry-After": str(lock_sec)},
        )
    raise HTTPException(
        status_code=401,
        detail="管理控制台鉴权失败，请输入正确的管理密码",
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_api_key(request: Request) -> None:
    """保护对外 Gemini API 路由 (通过 config.yaml 中的 api_keys 配置)。"""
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

    client_ip = activity_log.resolve_access_ip(request)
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
            request.state.api_key_token = token
            request.state.is_admin_api_token = False
            request.state.api_key_label = activity_log.mask_api_key(token)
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
            return
        logger.error("config.yaml 已损坏且无法加载 API Key 策略，拒绝请求以防免密越权: %s", config_err)
        raise HTTPException(
            status_code=503,
            detail={
                "message": "Server config.yaml is corrupted and API key policy could not be loaded. Please fix config.yaml.",
                "type": "service_unavailable",
                "code": "config_corrupted",
            },
        )

    # 仅在既未配置任何 API Key（含已过期/禁用记录）也未设置管理密码，且来源为本机 127.0.0.1 时，才允许免密开放；
    # 公网/VPS 远程来源绝不允许免密调用对话接口（防扫描盗刷号池额度）！
    if not all_valid_keys and not has_any_configured_key and not has_web_password:
        if activity_log.is_direct_local_request(request) and not _is_foreign_web_origin(request):
            request.state.api_key_label = "免密"
            return
        logger.warning("拦截远程或外部网页的免密 API 调用（尚未配置任何 API Key）: ip=%s, path=%s", client_ip, request.url.path)
        raise HTTPException(
            status_code=401,
            detail={
                "message": "Remote API access (including requests through a reverse proxy, a tunnel or a website) requires an API key. Please create an API key in the admin console.",
                "type": "authentication_error",
                "code": "remote_api_key_required",
            },
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not token:
        logger.warning("API 鉴权失败: 客户端=%s, 缺少 API Key", client_ip)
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
        request.state.api_key_token = token
        request.state.is_admin_api_token = False
        request.state.api_key_label = activity_log.mask_api_key(token, note=note)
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
            return
        auth_rate_limiter.record_auth_failure(client_ip, token)
    logger.warning("API 鉴权失败: 客户端=%s, API Key 无效", client_ip)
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
