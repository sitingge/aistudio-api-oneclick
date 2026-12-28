"""FastAPI application entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders

from aistudio_api.application.api_service_gemini import classify_gemini_error_payload
from aistudio_api.config import settings
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.model_defaults import (
    get_configured_logging_settings,
)
from aistudio_api.infrastructure.utils.error_log import record_error
from aistudio_api.infrastructure.utils.logger import (
    dump_request_exchange,
    get_log_level,
    get_logger,
    is_dump_requests_enabled,
    is_dump_to_file_enabled,
    setup_logging,
)

from .dependencies import require_api_key, require_web_auth
from .routes_accounts import router as accounts_router
from .routes_gemini import router as gemini_router
from .routes_models import public_router as models_public_router
from .routes_openai import (
    public_router as openai_public_router,
    router as openai_router,
)
from .routes_system import (
    protected_router as system_protected_router,
    public_router as system_public_router,
)
from .state import runtime_state

_log_cfg = get_configured_logging_settings()
setup_logging(str(_log_cfg.get("level", "INFO")))
logger = get_logger("server")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from aistudio_api.config import get_proxy_status
    from aistudio_api.infrastructure.waa.daemon import (
        ensure_signer_ready,
        stop_signer_daemon,
    )

    proxy = get_proxy_status()
    logger.info(
        "上游网络出口: %s（来源：%s）",
        proxy["url"] or "直连/TUN",
        proxy["source_label"],
    )

    # 启动时预热本地 WAA IPC 签名子进程
    await ensure_signer_ready()
    from aistudio_api.application.account_rotator import init_rotator
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_store import AccountStore

    client = AIStudioClient()
    runtime_state.client = client

    # 初始化账号管理服务
    account_store = AccountStore()
    account_service = AccountService(account_store)
    runtime_state.account_service = account_service

    # 初始化黏性账号调度器
    rotator = init_rotator(account_store)
    runtime_state.rotator = rotator

    active_auth_path = account_store.get_active_auth_path()
    if active_auth_path is not None:
        await client.switch_auth(str(active_auth_path))
    logger.info(
        "服务启动完成: port=%d, 账号数=%d",
        runtime_state.listen_port or settings.port,
        len(account_store.list_accounts()),
    )
    logger.debug(
        "账号列表: %s",
        [
            f"{a.id}(u/{a.auth_user},tier={a.tier},enabled={a.enabled})"
            for a in account_store.list_accounts()
        ],
    )

    async def _auto_refresh_tiers() -> None:
        import httpx

        from aistudio_api.infrastructure.account.cookie_parser import (
            load_cookies_from_auth_file,
            probe_account_benefit_tier,
            probe_account_email,
        )

        now_ts = time.time()
        accounts_to_check = [
            a
            for a in account_store.list_accounts()
            if a.enabled
            and (
                not a.email
                or (a.tier_checked_at is None)
                or (now_ts - (a.tier_checked_at or 0) > 86400 * 3)
            )
        ]
        if not accounts_to_check:
            return

        logger.info("校验账号邮箱与订阅等级: 待检测=%d", len(accounts_to_check))
        upgraded_count = 0
        checked_count = 0
        sem = asyncio.Semaphore(1)

        from aistudio_api.infrastructure.gateway.ssl_context import (
            get_shared_ssl_context,
        )

        async with httpx.AsyncClient(
            timeout=8.0,
            proxy=settings.proxy_url,
            follow_redirects=True,
            verify=get_shared_ssl_context(http2=False),
        ) as probe_client:

            async def _check_one(a):
                nonlocal checked_count, upgraded_count
                apath = account_store.get_auth_path(a.id)
                if not apath:
                    return
                async with sem:
                    try:
                        cdict = load_cookies_from_auth_file(apath)
                        if not cdict:
                            return
                        if not a.email:
                            em = await probe_account_email(
                                cdict,
                                auth_user=a.auth_user or "0",
                                client=probe_client,
                            )
                            if em:
                                account_store.update_account_email(a.id, em)
                        old_tier = a.tier or "Free"
                        old_is_trial = bool(getattr(a, "is_trial", False))
                        from aistudio_api.infrastructure.account.cookie_parser import (
                            probe_account_benefit_details,
                        )

                        tier_details = await probe_account_benefit_details(
                            cdict,
                            auth_user=a.auth_user or "0",
                            client=probe_client,
                            default=None,
                        )
                        probed_tier = tier_details.get("tier")
                        if not isinstance(probed_tier, str) or not probed_tier:
                            logger.debug(
                                "账号 %s (u/%s) 订阅等级探测未成功，保留原等级 %s",
                                a.id,
                                a.auth_user,
                                old_tier,
                            )
                            return
                        checked_count += 1
                        resolved_tier = (
                            "Ultra_20X"
                            if old_tier == "Ultra_20X" and probed_tier == "Ultra"
                            else probed_tier
                        )
                        probed_is_trial = (
                            bool(tier_details.get("is_trial"))
                            if tier_details.get("is_trial") is not None
                            else None
                        )
                        account_store.update_account_tier(
                            a.id,
                            resolved_tier,
                            checked_at=now_ts,
                            is_trial=probed_is_trial,
                        )
                        final_is_trial = (
                            False
                            if resolved_tier in ("Free", "Plus")
                            else (
                                probed_is_trial
                                if probed_is_trial is not None
                                else old_is_trial
                            )
                        )
                        if resolved_tier != old_tier or final_is_trial != old_is_trial:
                            if old_tier == "Free" and resolved_tier != "Free":
                                upgraded_count += 1
                            logger.info(
                                "账号订阅等级更新: id=%s (u/%s) %s%s -> %s%s",
                                a.id,
                                a.auth_user,
                                old_tier,
                                " (试用)" if old_is_trial else "",
                                resolved_tier,
                                " (试用)" if final_is_trial else "",
                            )
                    except Exception as e:
                        logger.debug("账号 %s 订阅检测失败: %s", a.id, e)
                    await asyncio.sleep(0.5)

            await asyncio.gather(*(_check_one(a) for a in accounts_to_check))

        logger.info(
            "账号校验完成: 已检测=%d, 付费升级=%d",
            checked_count,
            upgraded_count,
        )

    async def _cookie_rotation_loop() -> None:
        """后台定时轮换账号滚动 Cookie (__Secure-1PSIDTS / SIDCC)，间隔 7 分钟。"""
        import httpx

        from aistudio_api.infrastructure.account.cookie_parser import (
            compute_session_anchor,
            load_cookies_from_auth_file,
            probe_aistudio_session,
        )

        await asyncio.sleep(5.0)
        while True:
            from aistudio_api.infrastructure.gateway.model_defaults import (
                get_configured_cookie_keepalive,
            )

            keepalive_cfg = get_configured_cookie_keepalive()
            if not keepalive_cfg.get("enabled", True):
                await asyncio.sleep(30.0)
                continue
            try:
                raw_int = float(keepalive_cfg.get("interval_minutes", 5) or 5)
            except (TypeError, ValueError):
                raw_int = 5.0
            interval_min = max(1.0, raw_int)
            rotate_after = max(30.0, interval_min * 60.0 * 0.8)
            sleep_for = max(15.0, min(60.0, interval_min * 60.0 / 3.0))
            try:
                now_ts = time.time()
                seen_anchors: set[tuple[str, str]] = set()
                accounts = account_store.list_accounts()
                from aistudio_api.infrastructure.gateway.ssl_context import (
                    get_shared_ssl_context,
                )

                async with httpx.AsyncClient(
                    timeout=15.0,
                    proxy=settings.proxy_url,
                    follow_redirects=False,
                    verify=get_shared_ssl_context(http2=False),
                ) as rot_client:
                    for acc in accounts:
                        if not acc.enabled:
                            continue
                        st = rotator.get_account_stats(acc.id)
                        if st and st.session_expired:
                            continue
                        last_rot = acc.last_rotated_at or 0.0
                        if last_rot and (now_ts - last_rot < rotate_after):
                            continue
                        apath = account_store.get_auth_path(acc.id)
                        if not apath:
                            continue
                        cdict = load_cookies_from_auth_file(apath)
                        if not cdict:
                            continue
                        # 同源 Cookie 不同导入代际分别轮换，且在异步操作前保存代际。
                        cookie_id = acc.cookie_id or ""
                        anchor = compute_session_anchor(cdict)
                        if anchor:
                            session_key = (anchor, cookie_id)
                            if session_key in seen_anchors:
                                continue
                            seen_anchors.add(session_key)
                        before_ts = cdict.get("__Secure-1PSIDTS", "")
                        rot_res = await account_service.rotate_account_cookies(
                            acc.id, client.session, client=rot_client
                        )
                        from aistudio_api.application import cookie_keepalive

                        cookie_keepalive.record_account(
                            acc.id,
                            ok=bool(rot_res.get("ok")),
                            changed=bool(rot_res.get("updated")),
                            status=int(rot_res.get("status") or 0),
                            error=None
                            if rot_res.get("ok")
                            else str(rot_res.get("error") or "轮换失败"),
                        )
                        if rot_res.get(
                            "stale"
                        ) is True or not account_service.is_cookie_generation_current(
                            acc.id, cookie_id
                        ):
                            continue
                        status_code = rot_res.get("status", 0)
                        if status_code == 401:
                            alive, _ = await probe_aistudio_session(
                                cdict, client=rot_client
                            )
                            if not account_service.is_cookie_generation_current(
                                acc.id, cookie_id
                            ):
                                continue
                            if not alive:
                                rotator.record_session_expired(acc.id)
                            continue
                        new_cdict = rot_res.get("cookies")
                        after_ts = (
                            new_cdict.get("__Secure-1PSIDTS", "")
                            if isinstance(new_cdict, dict)
                            else ""
                        )
                        if (
                            status_code == 200
                            and before_ts
                            and after_ts
                            and before_ts == after_ts
                        ):
                            alive, _ = await probe_aistudio_session(
                                new_cdict if isinstance(new_cdict, dict) else cdict,
                                client=rot_client,
                            )
                            if not account_service.is_cookie_generation_current(
                                acc.id, cookie_id
                            ):
                                continue
                            if not alive:
                                rotator.record_session_expired(acc.id)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug("后台 Cookie 轮换巡检异常: %s", e)
            await asyncio.sleep(sleep_for)

    async def _warmup_model_discovery() -> None:
        """启动后后台预热共享 SSLContext 与上游模型列表，避免首笔聊天请求被同步阻塞。"""
        try:
            from aistudio_api.infrastructure.gateway.ssl_context import (
                warmup_shared_ssl_contexts,
            )

            await asyncio.to_thread(warmup_shared_ssl_contexts)
        except Exception as exc:
            logger.debug("预热共享 SSLContext 失败: %s", exc)
        await asyncio.sleep(1.5)
        try:
            from aistudio_api.infrastructure.gateway.model_discovery import (
                model_discovery,
            )

            await model_discovery.get_models(session=client.session)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("启动预热上游模型列表失败: %s", exc)

    tier_task = asyncio.create_task(_auto_refresh_tiers())
    model_warmup_task = asyncio.create_task(_warmup_model_discovery())
    # 停用 Python 后端直连 accounts.google.com/RotateCookies 的独立轮换循环，
    # 避免 Python httpx TLS + 伪造 Firefox UA 与真实浏览器争抢轮换 PSIDTS 触发 Google 风控登出。
    rotate_task = None
    # 后台保活循环：当真实浏览器扩展在线时仅被动同步本地 Cookie，不再主动高频探测 Google
    from aistudio_api.application.api_key_policy import api_key_expiry_cleanup_loop
    from aistudio_api.application.cookie_keepalive import (
        keepalive_loop,
        silent_browser_keepalive_loop,
    )

    keepalive_task = asyncio.create_task(keepalive_loop())
    silent_task = asyncio.create_task(silent_browser_keepalive_loop())
    api_key_expiry_task = asyncio.create_task(api_key_expiry_cleanup_loop())

    from aistudio_api.config import (
        start_windows_proxy_watcher,
        stop_windows_proxy_watcher,
    )

    start_windows_proxy_watcher()

    yield
    logger.info("正在关闭服务")
    from aistudio_api.application.cache_replay import (
        complete_replay_hub,
        stream_replay_hub,
    )

    stream_replay_hub.clear_all()
    complete_replay_hub.clear_all()
    stop_windows_proxy_watcher()
    for bg_task in (
        tier_task,
        model_warmup_task,
        rotate_task,
        keepalive_task,
        silent_task,
        api_key_expiry_task,
    ):
        if bg_task and not bg_task.done():
            bg_task.cancel()
    if client:
        try:
            await client.close()
        except Exception as e:
            logger.debug("关闭客户端异常: %s", e)
    await stop_signer_daemon()
    runtime_state.client = None
    runtime_state.account_service = None
    runtime_state.rotator = None


_DOCS_ENABLED = os.getenv("AISTUDIO_ENABLE_DOCS", "").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
app = FastAPI(
    title="AI Studio API",
    lifespan=lifespan,
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)


_QUIET_PATHS = (
    "/pool/overview",
    "/pool/activity",
    "/pool/cookies",
    "/pool/errors",
    "/pool/logs",
    "/pool/access-audit",
    "/pool/model-quotas",
    "/pool/enhancements",
    "/pool/extension/wait",
    "/pool/extension/config",
    "/pool/extension/status",
    "/pool/extension/browsers",
    "/rotation",
    "/api/accounts",
    "/health",
)

_DUMP_EXCLUDED_PREFIXES = (
    *_QUIET_PATHS,
    "/static",
    "/assets",
    "/accounts",
    "/api/accounts",
    "/admin/",
    "/api-keys",
    "/config",
    "/pool/import",
    "/pool/cookies",
    "/pool/extension/",
    "/pool/quota-reset",
    "/pool/experimental-routing",
    "/pool/network-info",
    "/pool/network-access",
    "/system/",
    "/auth/",
    "/stats",
)
_DUMP_EXCLUDED_EXACT = frozenset(
    {
        "/",
        "/favicon.ico",
        "/accounts",
        "/cookies",
        "/diagnostics",
        "/settings",
        "/login",
    }
)


def _is_dump_excluded_path(path: str) -> bool:
    """静态资源、前端 SPA 页面与后台/扩展长轮询接口不参与 dump，避免 dumps/ 每 25s 生成垃圾文件。"""
    return path in _DUMP_EXCLUDED_EXACT or path.startswith(_DUMP_EXCLUDED_PREFIXES)


_AUTH_NOISE_SECONDS = 300.0
_auth_noise_seen: dict[tuple[str, str, int], float] = {}


def _is_auth_noise(request: Request, status: int) -> bool:
    """后台轮询（浏览器扩展、旧标签页）反复鉴权失败时，同一来源同一接口 5 分钟只记一次，
    避免日志刷屏，也避免把「错误日志」里真正的报错挤掉。"""
    path = request.url.path
    if status not in (401, 403, 429) or path.startswith(("/v1/", "/v1beta/")):
        return False
    cached = getattr(request.state, "auth_noise", None)
    if cached is not None:
        return cached
    key = (str(getattr(request.state, "activity_client_ip", None) or ""), path, status)
    now = time.monotonic()
    last = _auth_noise_seen.get(key)
    noisy = last is not None and now - last < _AUTH_NOISE_SECONDS
    if not noisy:
        if len(_auth_noise_seen) > 1000:
            _auth_noise_seen.clear()
        _auth_noise_seen[key] = now
    request.state.auth_noise = noisy
    return noisy


def _log_request_line(request: Request, path: str, response, elapsed_ms: float) -> None:
    """轮询类接口的 2xx 只记 debug，避免日志被前端刷新刷屏；出错照常 info/warning。"""
    status = response.status_code
    if _is_auth_noise(request, status) or (
        status < 400
        and (
            path.startswith(_QUIET_PATHS)
            or (request.method == "GET" and path == "/config/proxy")
        )
    ):
        logger.debug(
            "HTTP %s %s -> %d (%.1fms)", request.method, path, status, elapsed_ms
        )
        return
    logger.info("HTTP %s %s -> %d (%.1fms)", request.method, path, status, elapsed_ms)


_OFFICIAL_CHROME_EXT_ORIGIN = "chrome-extension://pofkahaefknkpngnlamncaghpekkdola"


def _is_allowed_extension_origin(origin: str, path: str) -> bool:
    """仅放行本项目官方 Chrome/Edge 扩展（按固定扩展 ID）及 Firefox 扩展（仅限 /pool/extension/*）。"""
    if not origin:
        return False
    extra_raw = (os.getenv("AISTUDIO_ALLOWED_EXTENSION_ORIGINS") or "").strip()
    allowed_exact = {_OFFICIAL_CHROME_EXT_ORIGIN}
    if extra_raw:
        for item in extra_raw.split(","):
            clean = item.strip().rstrip("/")
            if clean:
                allowed_exact.add(clean)
    norm_origin = origin.strip().rstrip("/")
    if norm_origin in allowed_exact:
        return path.startswith("/pool/")
    # Firefox 每个安装实例生成随机 UUID，仅放行扩展专用同步路径 /pool/extension/*
    if norm_origin.startswith("moz-extension://"):
        return path.startswith("/pool/extension/")
    return False


def _is_same_origin_request(request: Request, origin: str) -> bool:
    """校验浏览器的 Origin 头是否与当前服务 Host 同源（用于管理接口 CSRF 防护）。"""
    from urllib.parse import urlparse

    try:
        parsed = urlparse(origin)
        origin_host = (parsed.hostname or "").lower()
        origin_port = parsed.port
        if not origin_host:
            return False
    except Exception:
        return False

    from aistudio_api.infrastructure.utils.activity_log import (
        _is_trusted_proxy_ip,
        normalize_client_ip,
    )

    raw_peer = request.client.host if request.client else None
    peer_ip = normalize_client_ip(str(raw_peer)) if raw_peer else None
    trust_fwd = _is_trusted_proxy_ip(peer_ip)
    req_host_header = (
        (request.headers.get("x-forwarded-host") if trust_fwd else None)
        or request.headers.get("host")
        or ""
    ).split(",")[0].strip().lower()
    if not req_host_header:
        return True
    try:
        req_parsed = urlparse(f"http://{req_host_header}")
        req_host = (req_parsed.hostname or "").lower()
        req_port = req_parsed.port
    except Exception:
        return False
    if origin_host != req_host:
        return False
    # 若两者均显式带端口则必须一致；反代 HTTPS(443)/HTTP(80) 缺省端口视为同源
    if origin_port and req_port and origin_port != req_port:
        return False
    return True


@app.middleware("http")
async def _extension_cors(request: Request, call_next):
    """控制浏览器跨域策略与管理接口 CSRF 防护：
    1. /pool/* 仅放行本项目官方扩展（固定 Chrome/Edge 扩展 ID，以及仅限 /pool/extension/* 的 Firefox 扩展）；
    2. /v1/*、/v1beta/* 与 /health 放行标准跨域请求，便于局域网、公网或域名部署的 Web 客户端直接调用；
    3. 非公开管理接口的非安全方法（POST/PUT/DELETE/PATCH）校验 Origin 与 Sec-Fetch-Site，阻断恶意网页 CSRF。
    """
    origin = (request.headers.get("origin") or "").strip()
    path = request.url.path
    is_allowed_ext = _is_allowed_extension_origin(origin, path)
    is_public_api = path == "/health" or path.startswith(("/v1/", "/v1beta/"))

    default_public_headers = (
        "Content-Type, Authorization, x-goog-api-key, x-api-key, "
        "x-goog-api-client, x-stainless-os, x-stainless-lang, x-stainless-package-version, "
        "x-stainless-runtime, x-stainless-runtime-version, x-stainless-arch, x-stainless-retry-count"
    )
    if request.method == "OPTIONS" and origin and (is_allowed_ext or is_public_api):
        allow_origin = origin if is_allowed_ext else "*"
        req_headers = (request.headers.get("access-control-request-headers") or "").strip()
        allow_headers = (
            "Content-Type, Authorization, x-goog-api-key, x-api-key"
            if is_allowed_ext and not is_public_api
            else (req_headers or default_public_headers)
        )
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": allow_origin,
                "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": allow_headers,
                "Access-Control-Max-Age": "600",
                "Vary": "Origin, Access-Control-Request-Headers",
            },
        )

    # CSRF 防护：拦截第三方网站对管理后台发起的跨站写操作
    is_mutating = request.method in ("POST", "PUT", "DELETE", "PATCH")
    if is_mutating and not is_public_api and path != "/auth/request-access":
        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if not is_allowed_ext:
            from aistudio_api.infrastructure.utils.access_audit import record_access_event
            from aistudio_api.infrastructure.utils.activity_log import resolve_access_ip

            if origin and not _is_same_origin_request(request, origin):
                record_access_event(
                    decision="blocked",
                    scope="csrf",
                    client_ip=resolve_access_ip(request),
                    method=request.method,
                    path=path,
                    status=403,
                    code="csrf_origin_mismatch",
                    reason=f"已拦截跨站管理请求 (Origin={origin[:80]})",
                    user_agent=request.headers.get("user-agent") or "",
                )
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": {
                            "message": "已拦截跨站管理请求（CSRF 防护：Origin 与当前服务地址不匹配）",
                            "code": "csrf_origin_mismatch",
                        }
                    },
                )
            if sec_fetch_site == "cross-site":
                record_access_event(
                    decision="blocked",
                    scope="csrf",
                    client_ip=resolve_access_ip(request),
                    method=request.method,
                    path=path,
                    status=403,
                    code="csrf_cross_site_blocked",
                    reason="已拦截跨站管理请求 (Sec-Fetch-Site=cross-site)",
                    user_agent=request.headers.get("user-agent") or "",
                )
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": {
                            "message": "已拦截跨站管理请求（CSRF 防护：Sec-Fetch-Site=cross-site）",
                            "code": "csrf_cross_site_blocked",
                        }
                    },
                )

    response = await call_next(request)
    # 基础 Web 安全响应头（防止点击劫持、MIME 嗅探与 Referer 泄露）
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if not is_public_api:
        response.headers.setdefault("X-Frame-Options", "DENY")
    if is_allowed_ext:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        response.headers["Vary"] = "Origin"
    elif is_public_api and origin:
        response.headers.setdefault("Access-Control-Allow-Origin", "*")
        response.headers.setdefault(
            "Access-Control-Allow-Headers",
            default_public_headers,
        )
    return response


app.include_router(system_public_router)
app.include_router(system_protected_router, dependencies=[Depends(require_web_auth)])
app.include_router(
    accounts_router, prefix="/api", dependencies=[Depends(require_web_auth)]
)
app.include_router(accounts_router, dependencies=[Depends(require_web_auth)])
app.include_router(gemini_router, dependencies=[Depends(require_api_key)])
# 模型列表默认公开：客户端常在没有/未填 Key 时先探测模型；对话接口仍需鉴权
app.include_router(models_public_router)
app.include_router(openai_public_router)
# OpenAI 兼容协议（/v1/chat/completions 等），与 Google /v1beta 共用同一账号池
app.include_router(openai_router, dependencies=[Depends(require_api_key)])


def _is_openai_path(path: str) -> bool:
    """OpenAI 兼容协议路径（/v1/...），需要返回 OpenAI 风格错误体。"""
    return path.startswith("/v1/") and not path.startswith("/v1beta")


def _request_model_from_path(path: str) -> str | None:
    if path.startswith("/v1beta/models/"):
        return path.removeprefix("/v1beta/models/").split(":", 1)[0] or None
    return None


@app.exception_handler(HTTPException)
async def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    code, msg, status_str = classify_gemini_error_payload(exc)
    from aistudio_api.infrastructure.utils.attempt_context import (
        current_attempt_account,
    )

    attempt_acc = current_attempt_account() or {}
    # 只有真正进入过模型调用的请求才有账号上下文；鉴权失败/配置错误不该硬安到某个号头上
    generation_path = _request.url.path.startswith(("/v1/", "/v1beta/"))
    active_account = None
    if generation_path and attempt_acc.get("model"):
        active_account = (
            (
                runtime_state.account_service.get_active_account()
                if runtime_state.account_service
                else None
            )
            if not attempt_acc.get("account_id")
            else None
        )
    resolved_id = attempt_acc.get("account_id") or (
        active_account.id if active_account else None
    )
    resolved_email = attempt_acc.get("account_email") or (
        active_account.email if active_account else None
    )
    resolved_auth_user = attempt_acc.get("auth_user") or (
        active_account.auth_user if active_account else None
    )
    # 上下文里只有账号 id（按 auth 文件路径定位）时，补查一次邮箱
    if resolved_id and not resolved_email and runtime_state.account_service is not None:
        looked_up = runtime_state.account_service.get_account(resolved_id)
        if looked_up is not None:
            resolved_email = looked_up.email
            resolved_auth_user = resolved_auth_user or looked_up.auth_user
    noisy = _is_auth_noise(_request, code)
    err_client_ip = str(getattr(_request.state, "activity_client_ip", None) or "") or None
    record = {"id": f"err_{secrets.token_hex(6)}"} if noisy else record_error(
        path=_request.url.path,
        method=_request.method,
        status=code,
        message=msg,
        code=status_str,
        model=_request_model_from_path(_request.url.path)
        or (attempt_acc.get("model") if generation_path else None),
        account_id=resolved_id,
        auth_user=resolved_auth_user,
        account_email=resolved_email,
        client_ip=err_client_ip,
        detail=exc.detail,
        exc=exc,
        source="http",
    )
    if code >= 500:
        logger.error(
            "HTTP %d 异常: path=%s, message=%s, error_id=%s",
            code,
            _request.url.path,
            msg,
            record["id"],
        )
    elif code in (401, 403, 429):
        logger.log(
            logging.DEBUG if noisy else logging.WARNING,
            "HTTP %d: 客户端=%s, path=%s, message=%s, error_id=%s",
            code,
            getattr(_request.state, "activity_client_ip", None) or "-",
            _request.url.path,
            msg,
            record["id"],
        )
    else:
        logger.info(
            "HTTP %d: path=%s, message=%s, error_id=%s",
            code,
            _request.url.path,
            msg,
            record["id"],
        )
    if _is_openai_path(_request.url.path):
        from aistudio_api.application.openai_compat import OPENAI_STATUS_TO_ERROR_TYPE

        return JSONResponse(
            status_code=code,
            content={
                "error": {
                    "message": msg,
                    "type": OPENAI_STATUS_TO_ERROR_TYPE.get(code, "api_error"),
                    "param": None,
                    "code": code,
                    "error_id": record["id"],
                }
            },
            headers=getattr(exc, "headers", None),
        )
    error_body: dict[str, Any] = {
        "code": code,
        "message": msg,
        "status": status_str,
        "error_id": record["id"],
    }
    response_content: dict[str, Any] = {"error": error_body}
    if isinstance(exc.detail, dict) and not _request.url.path.startswith("/v1beta/"):
        if isinstance(exc.detail.get("message"), str) and exc.detail["message"].strip():
            error_body["message"] = exc.detail["message"]
        if isinstance(exc.detail.get("code"), str) and exc.detail["code"].strip():
            error_body["reason"] = exc.detail["code"]
        response_content["detail"] = exc.detail
    return JSONResponse(
        status_code=code,
        content=response_content,
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    # 仅输出校验失败的字段路径与原因，绝不把原始异常对象（可能含服务端文件路径或内部类型）直接暴露给客户端。
    parts: list[str] = []
    for err in exc.errors():
        loc_items = [str(x) for x in (err.get("loc") or ()) if str(x) != "body"]
        loc_str = ".".join(loc_items) if loc_items else "request"
        err_msg = str(err.get("msg") or "invalid value")
        parts.append(f"{loc_str}: {err_msg}")
    code, msg, status_str = (
        400,
        "; ".join(parts) if parts else "Invalid request parameters",
        "INVALID_ARGUMENT",
    )
    record = record_error(
        path=_request.url.path,
        method=_request.method,
        status=code,
        message=msg,
        code=status_str,
        client_ip=str(getattr(_request.state, "activity_client_ip", None) or "") or None,
        detail=exc.errors(),
        exc=exc,
        source="validation",
    )
    logger.warning(
        "请求参数校验失败: path=%s, error=%s, error_id=%s",
        _request.url.path,
        msg,
        record["id"],
    )
    if _is_openai_path(_request.url.path):
        return JSONResponse(
            status_code=code,
            content={
                "error": {
                    "message": msg,
                    "type": "invalid_request_error",
                    "param": None,
                    "code": code,
                    "error_id": record["id"],
                }
            },
        )
    return JSONResponse(
        status_code=code,
        content={
            "error": {
                "code": code,
                "message": msg,
                "status": status_str,
                "error_id": record["id"],
            }
        },
    )


@app.middleware("http")
async def logging_and_dump_middleware(request, call_next):
    """统一请求生命周期日志与请求转储 (DEBUG) 中间件。"""
    from aistudio_api.infrastructure.utils import activity_log

    received_at = time.time()
    start_time = time.perf_counter()
    path = request.url.path
    client_ip = activity_log.extract_client_ip(request)
    request.state.activity_received_at = received_at
    request.state.activity_path = path
    request.state.activity_client_ip = client_ip
    activity_log.set_request_context(
        received_at=received_at,
        path=path,
        method=request.method,
        client_ip=client_ip,
        reset=True,
    )

    is_static = path.startswith(("/static", "/assets")) or path in ("/favicon.ico",)
    dump_excluded = _is_dump_excluded_path(path)
    console_dump = is_dump_requests_enabled() and not dump_excluded
    file_dump = is_dump_to_file_enabled() and not dump_excluded
    dump_enabled = console_dump or file_dump

    req_id = ""
    body_text = None
    client_str = ""
    headers_dict = None
    query_dict = None
    req_model: str | None = None
    if path.startswith("/v1beta/models/"):
        req_model = path.removeprefix("/v1beta/models/").split(":", 1)[0] or None
    elif path == "/v1beta/decisions":
        req_model = "gemini-decision-1"

    if dump_enabled:
        req_id = f"req_{secrets.token_hex(4)}"
        client_str = (
            f"{request.client.host}:{request.client.port}"
            if request.client
            else "unknown"
        )
        headers_dict = dict(request.headers)
        query_dict = dict(request.query_params)
        try:
            body_bytes = await request.body()
            body_text = body_bytes.decode("utf-8", errors="replace")
        except Exception:
            body_text = "(failed to read request body)"

    try:
        response = await call_next(request)
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - start_time) * 1000
        active_acc = (
            runtime_state.account_service.get_active_account()
            if runtime_state.account_service
            else None
        )
        if dump_enabled:
            dump_request_exchange(
                req_id=req_id,
                method=request.method,
                url=str(request.url),
                client=client_str,
                headers=headers_dict or {},
                query_params=query_dict or {},
                body_text=body_text,
                status_code=500,
                elapsed_ms=elapsed_ms,
                response_text=f"Internal Server Error (Exception: {exc})",
                model=req_model,
                account_id=active_acc.id if active_acc else None,
                auth_user=active_acc.auth_user if active_acc else None,
                error_detail=str(exc),
                emit_console=console_dump,
            )
        else:
            logger.error(
                "HTTP %s %s -> 500 (%.1fms, %s)",
                request.method,
                path,
                elapsed_ms,
                exc,
            )
        raise exc

    elapsed_ms = (time.perf_counter() - start_time) * 1000
    content_type = response.headers.get("content-type", "")
    is_event_stream = "text/event-stream" in content_type
    is_streaming_resp = (
        is_event_stream or response.headers.get("x-accel-buffering", "").lower() == "no"
    )

    if dump_enabled:
        active_acc = (
            runtime_state.account_service.get_active_account()
            if runtime_state.account_service
            else None
        )
        req_acc_id = active_acc.id if active_acc else None
        req_auth_user = active_acc.auth_user if active_acc else None

        if is_streaming_resp:
            orig_iterator = response.body_iterator
            captured_chunks: list[bytes] = []
            captured_size = 0
            max_capture_bytes = 512 * 1024

            async def _tee_stream():
                nonlocal captured_size
                stream_err: str | None = None
                try:
                    async for chunk in orig_iterator:
                        raw_chunk = (
                            chunk
                            if isinstance(chunk, bytes)
                            else str(chunk).encode("utf-8")
                        )
                        if captured_size < max_capture_bytes:
                            remaining = max_capture_bytes - captured_size
                            captured_chunks.append(raw_chunk[:remaining])
                            captured_size += len(raw_chunk[:remaining])
                        yield chunk
                except Exception as stream_exc:
                    stream_err = str(stream_exc)
                    raise
                finally:
                    total_ms = (time.perf_counter() - start_time) * 1000
                    resp_text = b"".join(captured_chunks).decode(
                        "utf-8", errors="replace"
                    )
                    dump_request_exchange(
                        req_id=req_id,
                        method=request.method,
                        url=str(request.url),
                        client=client_str,
                        headers=headers_dict or {},
                        query_params=query_dict or {},
                        body_text=body_text,
                        status_code=response.status_code,
                        elapsed_ms=total_ms,
                        response_headers=dict(response.headers),
                        response_text=resp_text or "(empty stream)",
                        is_stream=is_event_stream,
                        model=req_model,
                        account_id=req_acc_id,
                        auth_user=req_auth_user,
                        error_detail=stream_err,
                        emit_console=console_dump,
                    )

            response.body_iterator = _tee_stream()
            if not console_dump:
                _log_request_line(request, path, response, elapsed_ms)
        else:
            try:
                # 读取非流式响应体并重构 iterator 以便正常返回给客户端
                chunks = [chunk async for chunk in response.body_iterator]
                resp_bytes = b"".join(chunks)
                resp_text = resp_bytes.decode("utf-8", errors="replace")

                async def _replay_iterator():
                    for c in chunks:
                        yield c

                response.body_iterator = _replay_iterator()
            except Exception:
                resp_text = "(failed to read response body)"

            dump_request_exchange(
                req_id=req_id,
                method=request.method,
                url=str(request.url),
                client=client_str,
                headers=headers_dict or {},
                query_params=query_dict or {},
                body_text=body_text,
                status_code=response.status_code,
                elapsed_ms=elapsed_ms,
                response_headers=dict(response.headers),
                response_text=resp_text,
                is_stream=False,
                model=req_model,
                account_id=req_acc_id,
                auth_user=req_auth_user,
                emit_console=console_dump,
            )
            if not console_dump:
                _log_request_line(request, path, response, elapsed_ms)
    elif not is_static:
        _log_request_line(request, path, response, elapsed_ms)

    return response


class _RevalidatingStaticFiles(StaticFiles):
    """强制静态资源协商缓存，避免升级前端后浏览器仍使用旧版磁盘缓存 JS/CSS。"""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


# 挂载前端静态资源与 SPA 路由支持
static_dir = Path(__file__).resolve().parents[1] / "static"
index_html_path = static_dir / "index.html"

if static_dir.is_dir():
    app.mount(
        "/static",
        _RevalidatingStaticFiles(directory=str(static_dir)),
        name="static",
    )
    assets_dir = static_dir / "assets"
    if assets_dir.is_dir():
        app.mount(
            "/assets",
            _RevalidatingStaticFiles(directory=str(assets_dir)),
            name="assets",
        )


@app.get("/auth/check")
async def auth_check(request: Request):
    """检查认证状态与后台 IP 黑白名单准入状态，供前端判断是否需要登录或申请访问。"""
    from aistudio_api.application.admin_access import (
        admin_access_store,
        get_web_auth_source,
    )
    from aistudio_api.infrastructure.utils.activity_log import resolve_access_ip

    from .dependencies import evaluate_admin_access

    client_ip = resolve_access_ip(request)
    decision = evaluate_admin_access(request)
    is_pending = bool(decision["is_pending"])
    if not decision["allowed"]:
        from aistudio_api.infrastructure.utils.access_audit import record_access_event

        record_access_event(
            decision="blocked",
            scope="admin",
            client_ip=client_ip,
            method=request.method,
            path="/auth/check",
            status=503 if decision["code"] == "admin_config_corrupted" else 403,
            code=str(decision["code"] or "admin_blocked"),
            reason=str(decision["message"] or "后台访问预检被拦截"),
            user_agent=request.headers.get("user-agent") or "",
        )
    if not decision["allowed"] and decision["can_request_approval"]:
        recorded = admin_access_store.record_pending_request(
            client_ip,
            user_agent=request.headers.get("user-agent") or "",
            path="/auth/check",
        )
        if recorded is not None:
            is_pending = True

    return {
        "auth_enabled": bool(decision["auth_enabled"]),
        "auth_source": get_web_auth_source(),
        "client_ip": decision["client_ip"],
        "admin_access_allowed": bool(decision["allowed"]),
        "admin_access_mode": decision["mode"],
        "admin_access_code": decision["code"],
        "admin_access_message": decision["message"],
        "can_request_approval": bool(decision["can_request_approval"]),
        "approval_pending": is_pending,
    }


@app.post("/auth/request-access")
async def auth_request_access(request: Request):
    """未在白名单中的访客提交后台访问申请（附带可选备注），等待管理员审批。"""
    from aistudio_api.application.admin_access import (
        admin_access_store,
        auth_rate_limiter,
    )
    from aistudio_api.infrastructure.utils.activity_log import resolve_access_ip

    note = ""
    try:
        body = await request.json()
        if isinstance(body, dict):
            note = str(body.get("note") or "").strip()[:120]
    except Exception:
        note = ""

    client_ip = resolve_access_ip(request)
    from aistudio_api.infrastructure.utils.access_audit import record_access_event

    req_ok, retry_after = auth_rate_limiter.allow_request_access(client_ip)
    if not req_ok:
        record_access_event(
            decision="blocked",
            scope="access_request",
            client_ip=client_ip,
            method=request.method,
            path="/auth/request-access",
            status=429,
            code="request_access_rate_limited",
            reason=f"访客提交访问申请过于频繁（限速 {retry_after} 秒）",
            user_agent=request.headers.get("user-agent") or "",
        )
        raise HTTPException(
            status_code=429,
            detail={
                "message": f"提交访问申请过于频繁，请 {retry_after} 秒后再试",
                "code": "request_access_rate_limited",
                "client_ip": client_ip,
                "retry_after": retry_after,
            },
        )
    decision = admin_access_store.evaluate(client_ip)
    if decision["allowed"]:
        return {
            "ok": True,
            "status": "allowed",
            "client_ip": decision["client_ip"],
            "message": "当前 IP 已有后台访问权限，请直接进入控制台",
        }
    if not decision["can_request_approval"]:
        record_access_event(
            decision="blocked",
            scope="access_request",
            client_ip=client_ip,
            method=request.method,
            path="/auth/request-access",
            status=403,
            code=str(decision["code"] or "access_request_denied"),
            reason=str(decision["message"] or "拒绝提交访问申请"),
            user_agent=request.headers.get("user-agent") or "",
        )
        raise HTTPException(
            status_code=403,
            detail={
                "message": decision["message"],
                "code": decision["code"],
                "client_ip": decision["client_ip"],
                "can_request_approval": False,
            },
        )
    admin_access_store.record_pending_request(
        client_ip,
        note=note,
        user_agent=request.headers.get("user-agent") or "",
        path="/auth/request-access",
    )
    record_access_event(
        decision="blocked",
        scope="access_request",
        client_ip=client_ip,
        method=request.method,
        path="/auth/request-access",
        status=403,
        code="approval_requested",
        reason=f"未授权 IP 提交后台访问申请（备注: {note}）" if note else "未授权 IP 提交后台访问申请（待审批）",
        user_agent=request.headers.get("user-agent") or "",
    )
    return {
        "ok": True,
        "status": "pending",
        "client_ip": decision["client_ip"],
        "message": "已提交访问申请，请联系管理员在后台点击「同意」后刷新页面",
    }


@app.middleware("http")
async def spa_navigation_middleware(request: Request, call_next):
    """统一处理前端 SPA 单页应用导航：浏览器页面直达/刷新响应 index.html，API 请求直通 JSON。"""
    accept = request.headers.get("accept", "")
    is_html_nav = (
        request.method == "GET"
        and "text/html" in accept
        and "application/json" not in accept
    )
    is_api = request.url.path.startswith(
        (
            "/api",
            "/v1beta",
            "/v1/",
            "/models",
            "/auth",
            "/assets",
            "/static",
            "/health",
            "/stats",
            "/rotation",
            "/config",
            "/api-keys",
        )
    )
    is_accounts_spa = request.url.path in (
        "/accounts",
        "/accounts/",
        "/pool",
        "/pool/",
    )
    if is_html_nav and (is_accounts_spa or not is_api) and index_html_path.is_file():
        response = FileResponse(index_html_path)
        response.headers["Vary"] = "Accept"
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        return response

    response = await call_next(request)

    if request.url.path.startswith(("/accounts", "/api/accounts")) or is_html_nav:
        existing_vary = response.headers.get("Vary")
        if existing_vary:
            if "Accept" not in [v.strip() for v in existing_vary.split(",")]:
                response.headers["Vary"] = f"{existing_vary}, Accept"
        else:
            response.headers["Vary"] = "Accept"
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )

    return response


@app.get("/")
async def root_index():
    """根路径兜底响应。"""
    if index_html_path.is_file():
        response = FileResponse(index_html_path)
        response.headers["Vary"] = "Accept"
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        return response
    return JSONResponse({"message": "AI Studio API Web UI"})


@app.middleware("http")
async def duplicate_slash_normalize_middleware(request: Request, call_next):
    """把路径里的连续斜杠折叠成单个。

    第三方客户端常把 Base URL 填成 ``http://host/v1/``，再拼接 ``/chat/completions``
    就得到 ``/v1//chat/completions``，Starlette 不会自动归一化，结果是 404。
    这里在路由匹配前统一修正，避免「模型列表能拉、对话 404」这类问题。
    """
    raw_path = request.scope.get("path", "")
    if "//" in raw_path:
        normalized = re.sub(r"/{2,}", "/", raw_path)
        if len(normalized) > 1 and normalized.endswith("/"):
            normalized = normalized.rstrip("/") or "/"
        logger.info("路径双斜杠归一化: %s -> %s", raw_path, normalized)
        request.scope["path"] = normalized
        with contextlib.suppress(Exception):
            request.scope["raw_path"] = normalized.encode("utf-8")
    return await call_next(request)


class _RawDisconnectTrackerMiddleware:
    """最外层纯 ASGI 中间件：把 Uvicorn 原始 receive 挂到 scope，绕开 BaseHTTPMiddleware 吞掉 is_disconnected() 的限制。"""

    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            scope["_aistudio_raw_receive"] = receive
        await self.app(scope, receive, send)


_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    # 禁止其它网站把后台页面嵌进 iframe 诱导点击
    "X-Frame-Options": "SAMEORIGIN",
    "Content-Security-Policy": "frame-ancestors 'self'",
    "Referrer-Policy": "same-origin",
}
# 带附件的正常请求可以很大；没通过鉴权的请求没有理由让服务器先收下几百 MB 再拒绝
_PRE_AUTH_BODY_LIMIT = 1024 * 1024


class _SecurityGateMiddleware:
    """纯 ASGI 中间件（不影响流式输出）：补安全响应头；大请求体先鉴权再接收。

    FastAPI 默认先读完整个 body 才执行鉴权依赖，没有 Key 的人也能借此耗尽服务器内存。
    """

    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in _SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
            await send(message)

        rejected = await self._reject_large_unauthorized(Request(scope))
        if rejected is not None:
            await rejected(scope, receive, send_with_headers)
            return
        await self.app(scope, receive, send_with_headers)

    @staticmethod
    async def _reject_large_unauthorized(request: Request) -> Response | None:
        if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
            return None
        length = request.headers.get("content-length") or ""
        chunked = "chunked" in (request.headers.get("transfer-encoding") or "").lower()
        if not chunked and not (length.isdigit() and int(length) > _PRE_AUTH_BODY_LIMIT):
            return None
        is_model_api = re.sub(r"/{2,}", "/", request.url.path).startswith(("/v1/", "/v1beta/"))
        try:
            if is_model_api:
                await run_in_threadpool(require_api_key, request)
                request.state._preauth_api_key_verified = True
            else:
                await run_in_threadpool(require_web_auth, request)
                request.state._preauth_web_auth_verified = True
        except HTTPException as exc:
            response = await http_exception_handler(request, exc)
            if is_model_api:
                response.headers["Access-Control-Allow-Origin"] = "*"
            return response
        return None


app.add_middleware(_SecurityGateMiddleware)
app.add_middleware(_RawDisconnectTrackerMiddleware)


def _announce_admin_password(port: int) -> None:
    """服务器首次启动时生成初始密码并显示一次；仍在使用初始密码时提醒修改。"""
    from aistudio_api.application.admin_access import (
        INITIAL_PASSWORD_FILENAME,
        MIN_PASSWORD_LENGTH,
        ensure_initial_password,
        is_web_auth_enabled,
    )

    try:
        password = ensure_initial_password()
    except (OSError, ValueError) as exc:
        logger.error("自动生成后台初始密码失败，请设置环境变量 AISTUDIO_WEB_PASSWORD 后重启: %s", exc)
        return
    if password:
        # 直接打印而不走日志系统：避免密码进入 gateway.log 和控制台的「运行日志」页面
        notice = (
            "\n"
            "==================================================================\n"
            "  首次启动：已自动生成后台登录密码（请登录后尽快修改）\n"
            f"    登录地址: http://<服务器地址>:{port}\n"
            f"    初始密码: {password}\n"
            f"  密码同时保存在 data/{INITIAL_PASSWORD_FILENAME}，修改密码后该文件会自动删除\n"
            "  本机浏览器扩展采用本机直连免密通信，无需填写管理密码\n"
            "==================================================================\n"
        )
        try:
            print(notice, flush=True)
        except (OSError, UnicodeEncodeError):
            # 终端编码不支持中文或输出已关闭时不能影响启动；密码仍可在上述文件里查看
            logger.warning("已自动生成后台初始密码，见 data/%s", INITIAL_PASSWORD_FILENAME)
        return
    if (Path(settings.data_dir) / INITIAL_PASSWORD_FILENAME).is_file():
        logger.warning(
            "后台仍在使用自动生成的初始密码（见 data/%s），建议登录后修改",
            INITIAL_PASSWORD_FILENAME,
        )
    elif not is_web_auth_enabled():
        logger.warning(
            "尚未设置后台登录密码：现在只能在本机用 http://127.0.0.1:%d 打开后台，远程访问会被拒绝", port
        )
    elif 0 < len((settings.web_password or "").strip()) < MIN_PASSWORD_LENGTH:
        logger.warning("AISTUDIO_WEB_PASSWORD 太短，容易被猜中，建议至少 %d 位", MIN_PASSWORD_LENGTH)


def main():
    from aistudio_api.config import normalize_listen_host, normalize_listen_port, settings

    parser = argparse.ArgumentParser(description="AI Studio API Server")
    parser.add_argument("--port", type=int, default=settings.port)
    parser.add_argument("--host", type=str, default=settings.host)
    args = parser.parse_args()

    listen_host = normalize_listen_host(args.host, strict=False)
    listen_port = normalize_listen_port(args.port, strict=False)
    settings.host = listen_host
    settings.port = listen_port

    # 安全加固：关闭 Uvicorn 内置 ProxyHeadersMiddleware（其会在路由前直接覆盖 request.client.host，
    # 导致反向代理/Cloudflare Tunnel 下丢失原始 TCP 对端 IP，进而误拦 X-Forwarded-Host 同源校验与 CF-Connecting-IP 解析）。
    # 真实客户端 IP、可信代理白名单（AISTUDIO_TRUSTED_PROXIES / 本机回环 / Docker 网桥）与反代同源校验
    # 统一由 activity_log.resolve_access_ip() 与 _is_same_origin_request() 严格把关。
    import uvicorn

    logger.info(
        "启动服务: 监听地址=%s:%d, 日志级别=%s",
        listen_host,
        listen_port,
        get_log_level(),
    )
    _announce_admin_password(listen_port)
    graceful_timeout: int | None = None
    raw_graceful = os.getenv("AISTUDIO_GRACEFUL_SHUTDOWN_TIMEOUT")
    if raw_graceful is not None and raw_graceful.strip().isdigit():
        graceful_timeout = max(1, int(raw_graceful.strip()))
    elif os.getenv("AISTUDIO_DOCKER_SUPERVISED") == "1" or Path("/.dockerenv").exists():
        # Docker 默认 stop 等待 10 秒后强杀，留 2 秒余量让入口脚本回收与保存收尾状态
        graceful_timeout = 8

    config_kwargs: dict[str, Any] = {
        "host": listen_host,
        "port": listen_port,
        "log_level": get_log_level().lower(),
        "log_config": None,
        "access_log": False,
        "proxy_headers": False,
    }
    if graceful_timeout is not None:
        config_kwargs["timeout_graceful_shutdown"] = graceful_timeout

    config = uvicorn.Config(app, **config_kwargs)
    server = uvicorn.Server(config)
    runtime_state.uvicorn_server = server
    runtime_state.listen_host = listen_host
    runtime_state.listen_port = listen_port
    runtime_state.requested_exit_code = None
    server.run()
    req_exit = getattr(runtime_state, "requested_exit_code", None)
    if isinstance(req_exit, int) and req_exit != 0:
        raise SystemExit(req_exit)
