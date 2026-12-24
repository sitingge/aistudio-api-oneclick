"""Shared FastAPI dependencies."""

from __future__ import annotations

import secrets

from fastapi import HTTPException, Request

from aistudio_api.config import settings
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.utils.logger import get_logger

from .state import runtime_state

logger = get_logger("auth")


def _extract_request_token(request: Request) -> str | None:
    # 1. Google Gemini standard query param: ?key=...
    query_key = request.query_params.get("key")
    if query_key and query_key.strip():
        return query_key.strip()

    # 2. Google Gemini standard header: x-goog-api-key
    goog_key = (request.headers.get("x-goog-api-key") or "").strip()
    if goog_key:
        return goog_key

    # 3. Standard x-api-key header
    api_key = (request.headers.get("x-api-key") or "").strip()
    if api_key:
        return api_key

    # 4. Bearer token in Authorization header
    authorization = (request.headers.get("authorization") or "").strip()
    if not authorization:
        return None

    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None

    token = token.strip()
    return token or None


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


def require_web_auth(request: Request) -> None:
    """保护管理控制台与密钥管理路由（IP 黑白名单 + 环境变量 AISTUDIO_WEB_PASSWORD）。"""
    from aistudio_api.application.admin_access import admin_access_store
    from aistudio_api.infrastructure.utils.activity_log import extract_client_ip

    client_ip = extract_client_ip(request) or (
        request.client.host if request.client else "unknown"
    )
    decision = admin_access_store.evaluate(client_ip)
    if not decision["allowed"]:
        if decision["can_request_approval"]:
            admin_access_store.record_pending_request(
                client_ip,
                user_agent=request.headers.get("user-agent") or "",
                path=request.url.path,
            )
        logger.warning(
            "管理控制台 IP 访问被拦截: ip=%s, code=%s, path=%s",
            client_ip,
            decision["code"],
            request.url.path,
        )
        raise HTTPException(
            status_code=403,
            detail={
                "message": decision["message"],
                "code": decision["code"],
                "client_ip": decision["client_ip"],
                "can_request_approval": decision["can_request_approval"],
                "pending": True if decision["can_request_approval"] else False,
            },
        )

    if not settings.auth_enabled:
        return

    token = _extract_request_token(request)
    if (
        token
        and settings.web_password
        and settings.web_password.strip()
        and _safe_compare_digest(token, settings.web_password)
    ):
        return
    logger.warning("管理控制台鉴权失败: 客户端=%s", client_ip)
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
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_api_key_items,
        get_configured_api_keys,
    )

    token = _extract_request_token(request)
    raw_items = get_configured_api_key_items()
    if any(
        is_api_key_expired(item) and not item.get("expired")
        for item in raw_items
    ):
        purge_expired_api_keys()
        raw_items = get_configured_api_key_items()

    if token:
        for item in raw_items:
            if str(item.get("key") or "") == token and is_api_key_expired(item):
                client_ip = request.client.host if request.client else "unknown"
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
    has_web_password = bool(
        settings.auth_enabled
        and settings.web_password
        and settings.web_password.strip()
    )

    from aistudio_api.infrastructure.utils import activity_log

    # 仅在既未配置任何 API Key（含已过期/禁用记录）也未设置管理密码时，才允许免密开放；
    # 防止最后一个 Key 过期或被删后接口意外变成免密！
    if not all_valid_keys and not has_any_configured_key and not has_web_password:
        request.state.api_key_label = "免密"
        return

    if not token:
        client_ip = request.client.host if request.client else "unknown"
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

    # 匹配管理密码（管理员具备超级 API 访问权限）
    if (
        token
        and settings.web_password
        and settings.web_password.strip()
        and _safe_compare_digest(token, settings.web_password)
    ):
        request.state.api_key_token = token
        request.state.is_admin_api_token = True
        request.state.api_key_label = "管理员密码"
        return
    client_ip = request.client.host if request.client else "unknown"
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
