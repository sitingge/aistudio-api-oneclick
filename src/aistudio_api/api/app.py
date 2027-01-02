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

from .dependencies import require_api_key, require_local_extension, require_web_auth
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
    from aistudio_api.infrastructure.utils.common import redact_proxy_url

    logger.info(
        "上游网络出口: %s（来源：%s）",
        redact_proxy_url(str(proxy["url"])) if proxy["url"] else "直连/TUN",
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

    # 启动时仅检测一次浏览器环境（写入 data/browser_env_cache.json，后续不轮询）
    with contextlib.suppress(Exception):
        from aistudio_api.infrastructure.browser import linux_browser_installer

        linux_browser_installer.detect_browser_env(trigger="startup", force=True)

    # 服务启动进入运行态后异步执行无风险存储维护（清理 *.old*、过期临时文件、旧解释器缓存以及已编好签名器后的本项目 .deps）
    async def _post_startup_storage_maintenance() -> None:
        try:
            await asyncio.sleep(2.0)
            from aistudio_api.infrastructure.utils.storage_cleanup import (
                run_startup_storage_maintenance,
            )

            await asyncio.to_thread(run_startup_storage_maintenance)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("启动后存储自动维护异常: %s", exc)

    storage_cleanup_task = asyncio.create_task(_post_startup_storage_maintenance())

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
        storage_cleanup_task,
    ):
        if bg_task and not bg_task.done():
            bg_task.cancel()
    from aistudio_api.application.api_key_policy import api_key_usage_store

    with contextlib.suppress(Exception):
        api_key_usage_store.flush()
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
_EXTENSION_SYNC_PATHS: frozenset[str] = frozenset(
    {
        "/pool/extension/sync",
        "/pool/extension/import-all",
        "/pool/extension/wait",
        "/pool/extension/report",
        "/pool/extension/config",
    }
)
_EXTENSION_CORS_ALLOW_HEADERS = (
    "Content-Type, Authorization, x-goog-api-key, x-api-key"
)


def get_allowed_extension_origins() -> set[str]:
    """返回已授权的浏览器扩展 Origin 集合（官方 Chrome/Edge + 环境变量白名单）。"""
    allowed: set[str] = {_OFFICIAL_CHROME_EXT_ORIGIN}
    extra_raw = (os.getenv("AISTUDIO_ALLOWED_EXTENSION_ORIGINS") or "").strip()
    if extra_raw:
        for item in extra_raw.split(","):
            clean = item.strip().rstrip("/").lower()
            if clean:
                allowed.add(clean)
    return allowed


def _is_allowed_extension_origin(origin: str, path: str) -> bool:
    """仅放行本项目官方 Chrome/Edge 扩展（按固定扩展 ID）及 Firefox 扩展（严格限定在 5 条扩展同步端点）。"""
    if not origin or path not in _EXTENSION_SYNC_PATHS:
        return False
    norm_origin = origin.strip().rstrip("/").lower()
    if norm_origin in get_allowed_extension_origins():
        return True
    return norm_origin.startswith("moz-extension://")


def _is_same_origin_request(request: Request, origin: str) -> bool:
    """严格比对 Origin 与当前服务 (scheme, hostname, port) 三元组（补齐默认端口 80/443，空 Host 一律拒绝）。"""
    from urllib.parse import urlparse

    try:
        parsed = urlparse(origin)
        origin_scheme = (parsed.scheme or "").lower()
        origin_host = (parsed.hostname or "").lower()
        if origin_scheme not in ("http", "https") or not origin_host:
            return False
        origin_port = parsed.port or (443 if origin_scheme == "https" else 80)
    except Exception:
        return False

    from aistudio_api.infrastructure.utils.activity_log import (
        _is_trusted_ip_forward_peer,
        _is_trusted_proxy_ip,
        normalize_client_ip,
    )

    raw_peer = request.client.host if request.client else None
    peer_ip = normalize_client_ip(str(raw_peer)) if raw_peer else None
    trust_fwd = _is_trusted_proxy_ip(peer_ip)
    # 仅显式配置的 AISTUDIO_TRUSTED_PROXIES 可覆盖 X-Forwarded-Host；
    # 对本机回环或 Docker 桥接容器网桥反代发来的 X-Forwarded-Proto (https/http) 亦予以采信，
    # 避免经同机隧道/反代用 HTTPS 域名访问后台时因协议不匹配全部报 403 CSRF。
    trust_proto = trust_fwd or _is_trusted_ip_forward_peer(peer_ip)
    req_host_header = (
        (
            (request.headers.get("x-forwarded-host") if trust_fwd else None)
            or request.headers.get("host")
            or ""
        )
        .split(",")[0]
        .strip()
        .lower()
    )
    if not req_host_header:
        return False
    forwarded_proto = (
        (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        if trust_proto
        else ""
    )
    req_scheme = (
        forwarded_proto
        if forwarded_proto in ("http", "https")
        else (request.url.scheme or "http").lower()
    )
    if req_scheme not in ("http", "https"):
        return False
    try:
        req_parsed = urlparse(f"{req_scheme}://{req_host_header}")
        req_host = (req_parsed.hostname or "").lower()
        if not req_host:
            return False
        req_port = req_parsed.port or (443 if req_scheme == "https" else 80)
    except Exception:
        return False
    return (origin_scheme, origin_host, origin_port) == (
        req_scheme,
        req_host,
        req_port,
    )


@app.middleware("http")
async def _extension_cors(request: Request, call_next):
    """控制浏览器跨域策略与管理接口 CSRF 防护：
    1. /pool/* 仅放行本项目官方扩展（固定 Chrome/Edge 扩展 ID，以及仅限 /pool/extension/* 的 Firefox 扩展）；
    2. /v1/*、/v1beta/* 与 /health 放行标准跨域请求；
    3. 非公开管理接口的写方法严格校验 Origin 同源三元组与 Sec-Fetch-Site（仅允许 same-origin/none）。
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
        req_headers = (
            request.headers.get("access-control-request-headers") or ""
        ).strip()
        allow_headers = (
            _EXTENSION_CORS_ALLOW_HEADERS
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

    # CSRF 防护：拦截第三方网站与同站跨端口页面对管理后台发起的写操作
    is_mutating = request.method in ("POST", "PUT", "DELETE", "PATCH")
    if is_mutating and not is_public_api and path != "/auth/request-access":
        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if not is_allowed_ext:
            from aistudio_api.infrastructure.utils.access_audit import (
                record_access_event,
            )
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
                            "message": (
                                "已拦截跨站管理请求（CSRF 防护：Origin 与当前服务地址不匹配；"
                                "若经外部反向代理或隧道以 HTTPS 访问，请在 .env / docker-compose.yml 设置 "
                                "AISTUDIO_TRUSTED_PROXIES=<代理IP或网段>）"
                            ),
                            "code": "csrf_origin_mismatch",
                        }
                    },
                )
            if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
                record_access_event(
                    decision="blocked",
                    scope="csrf",
                    client_ip=resolve_access_ip(request),
                    method=request.method,
                    path=path,
                    status=403,
                    code="csrf_cross_site_blocked",
                    reason=f"已拦截跨站管理请求 (Sec-Fetch-Site={sec_fetch_site})",
                    user_agent=request.headers.get("user-agent") or "",
                )
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": {
                            "message": f"已拦截跨站管理请求（CSRF 防护：Sec-Fetch-Site={sec_fetch_site}）",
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
        response.headers["Access-Control-Allow-Headers"] = _EXTENSION_CORS_ALLOW_HEADERS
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
    err_client_ip = (
        str(getattr(_request.state, "activity_client_ip", None) or "") or None
    )
    record = (
        {"id": f"err_{secrets.token_hex(6)}"}
        if noisy
        else record_error(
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
    if _request.scope.get("_aistudio_body_too_large"):
        return _make_body_too_large_response(
            _request.url.path, int(_request.scope["_aistudio_body_too_large"])
        )
    # 仅提取不含 input/ctx 的字段路径与原因，绝不把原始请求体（可能含 Cookie/密码/Key）或 exc 写入 errors.jsonl 或返回给客户端。
    parts: list[str] = []
    safe_errors: list[dict[str, object]] = []
    for err in exc.errors():
        loc_items = [str(x) for x in (err.get("loc") or ()) if str(x) != "body"]
        loc_str = ".".join(loc_items) if loc_items else "request"
        err_msg = str(err.get("msg") or "invalid value")
        err_type = str(err.get("type") or "value_error")
        parts.append(f"{loc_str}: {err_msg}")
        safe_errors.append({"loc": loc_items, "msg": err_msg, "type": err_type})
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
        client_ip=str(getattr(_request.state, "activity_client_ip", None) or "")
        or None,
        detail=safe_errors,
        exc=None,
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
    client_ip = activity_log.resolve_access_ip(request)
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
        except _RequestBodyTooLargeError:
            raise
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

    if dump_enabled and response.status_code not in (401, 403):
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
        reason=f"未授权 IP 提交后台访问申请（备注: {note}）"
        if note
        else "未授权 IP 提交后台访问申请（待审批）",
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


class _RequestBodyTooLargeError(Exception):
    """ASGI 层检测到请求体超过全局体积上限时抛出的内部异常。"""

    def __init__(self, limit_bytes: int) -> None:
        self.limit_bytes = limit_bytes
        super().__init__(f"Request body exceeds limit of {limit_bytes} bytes")


def _make_body_too_large_response(path: str, limit_bytes: int) -> JSONResponse:
    limit_mb = round(limit_bytes / (1024 * 1024), 2)
    msg = f"请求体超过最大允许上限 ({limit_mb} MiB)"
    if _is_openai_path(path):
        return JSONResponse(
            status_code=413,
            content={
                "error": {
                    "message": msg,
                    "type": "invalid_request_error",
                    "param": None,
                    "code": 413,
                }
            },
        )
    return JSONResponse(
        status_code=413,
        content={
            "error": {
                "code": 413,
                "message": msg,
                "status": "PAYLOAD_TOO_LARGE",
            }
        },
    )


@app.exception_handler(_RequestBodyTooLargeError)
async def body_too_large_exception_handler(
    request: Request, exc: _RequestBodyTooLargeError
) -> JSONResponse:
    return _make_body_too_large_response(request.url.path, exc.limit_bytes)


_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    # 禁止其它网站把后台页面嵌进 iframe 诱导点击
    "X-Frame-Options": "SAMEORIGIN",
    "Content-Security-Policy": "frame-ancestors 'self'",
    "Referrer-Policy": "same-origin",
}
# 非 API 前端页面基础 CSP（兼容 Vite 静态构建的脚本、内联主题初始化与样式，禁止外站脚本与外泄连接）
_FRONTEND_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'self'"
)
_API_CSP_EXEMPT_PREFIXES = (
    "/api/",
    "/v1/",
    "/v1beta/",
    "/pool/",
    "/admin/",
    "/config",
    "/api-keys",
    "/models",
    "/auth/",
    "/stats",
    "/rotation",
    "/system/",
    "/health",
)
# 带附件的正常请求可以很大；没通过鉴权的请求没有理由让服务器先收下几百 MB 再拒绝
_PRE_AUTH_BODY_LIMIT = 1024 * 1024
_DEFAULT_MAX_REQUEST_BODY_BYTES = 64 * 1024 * 1024


def _get_max_request_body_bytes() -> int:
    raw = (os.getenv("AISTUDIO_MAX_REQUEST_BODY_BYTES") or "").strip()
    if raw.isdigit():
        return max(1024, int(raw))
    return _DEFAULT_MAX_REQUEST_BODY_BYTES


def _has_explicit_max_request_body_bytes() -> bool:
    raw = (os.getenv("AISTUDIO_MAX_REQUEST_BODY_BYTES") or "").strip()
    return raw.isdigit()


class _SecurityGateMiddleware:
    """纯 ASGI 中间件（不影响流式输出）：补安全响应头与前端 CSP；非授权/非模型路由强制请求体上限 (413)；大请求体先鉴权再接收。"""

    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        raw_path = str(scope.get("path") or "/")
        norm_path = re.sub(r"/{2,}", "/", raw_path)
        is_api_path = norm_path.startswith(_API_CSP_EXEMPT_PREFIXES)
        is_model_api = norm_path.startswith(("/v1/", "/v1beta/"))
        response_started = False
        body_too_large_limit: int | None = None
        overridden_413 = False

        async def _send_raw_with_headers(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                headers = MutableHeaders(scope=message)
                content_type = (headers.get("content-type") or "").lower()
                if "text/html" in content_type or not is_api_path:
                    headers["Content-Security-Policy"] = _FRONTEND_CSP
                for name, value in _SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
            await send(message)

        async def send_with_headers(message):
            nonlocal overridden_413
            if overridden_413:
                return
            if (
                message["type"] == "http.response.start"
                and body_too_large_limit is not None
                and message.get("status") != 413
            ):
                overridden_413 = True
                resp_413 = _make_body_too_large_response(
                    norm_path, body_too_large_limit
                )
                await resp_413(scope, receive, _send_raw_with_headers)
                return
            await _send_raw_with_headers(message)

        request = Request(scope)
        max_body_bytes = _get_max_request_body_bytes()
        explicit_body_limit = _has_explicit_max_request_body_bytes()
        is_write_method = request.method in ("POST", "PUT", "PATCH", "DELETE")
        content_length = (request.headers.get("content-length") or "").strip()

        # 1) 模型推理路由（/v1/*、/v1beta/*）的写请求先鉴权再收包：
        #    - 有合法 API Key，或未配置 Key 且为本机/局域网直连：默认不拦请求体大小（仅显式设置 AISTUDIO_MAX_REQUEST_BODY_BYTES 时才限制）
        #    - 未授权（错 Key / 缺 Key / 未配 Key 的公网或反代来源）：直接 401/403 拒绝，不收大包
        exempt_model_body_limit = False
        if is_model_api and is_write_method:
            rejected = await self._reject_large_unauthorized(
                request,
                preauth_threshold=min(_PRE_AUTH_BODY_LIMIT, max_body_bytes),
                force_when_unknown_length=True,
            )
            if rejected is not None:
                await rejected(scope, receive, _send_raw_with_headers)
                return
            if (
                getattr(request.state, "_preauth_api_key_verified", None) is True
                and not explicit_body_limit
            ):
                exempt_model_body_limit = True

        # 2) 非豁免场景提前拒绝声明超过请求体硬上限的请求 (413)
        if (
            not exempt_model_body_limit
            and content_length.isdigit()
            and int(content_length) > max_body_bytes
        ):
            resp_413 = _make_body_too_large_response(norm_path, max_body_bytes)
            await resp_413(scope, receive, _send_raw_with_headers)
            return

        # 3) 其它路由超过 1 MiB 或分块传输的写请求先鉴权再收包
        if not (is_model_api and is_write_method):
            rejected = await self._reject_large_unauthorized(request)
            if rejected is not None:
                await rejected(scope, receive, _send_raw_with_headers)
                return

        if exempt_model_body_limit:
            await self.app(scope, receive, send_with_headers)
            return

        # 4) 包装 ASGI receive，防止 chunked 或虚报 Content-Length 绕过请求体上限
        received_bytes = 0

        async def bounded_receive():
            nonlocal received_bytes, body_too_large_limit
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body") or b""
                received_bytes += len(chunk)
                if received_bytes > max_body_bytes:
                    body_too_large_limit = max_body_bytes
                    scope["_aistudio_body_too_large"] = max_body_bytes
                    raise _RequestBodyTooLargeError(max_body_bytes)
            return message

        try:
            await self.app(scope, bounded_receive, send_with_headers)
        except BaseException:
            if body_too_large_limit is not None and not response_started:
                resp_413 = _make_body_too_large_response(
                    norm_path, body_too_large_limit
                )
                await resp_413(scope, receive, _send_raw_with_headers)
                return
            raise

    @staticmethod
    async def _reject_large_unauthorized(
        request: Request,
        *,
        preauth_threshold: int = _PRE_AUTH_BODY_LIMIT,
        force_when_unknown_length: bool = False,
    ) -> Response | None:
        if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
            return None
        length = (request.headers.get("content-length") or "").strip()
        chunked = "chunked" in (request.headers.get("transfer-encoding") or "").lower()
        needs_preauth = chunked or (
            length.isdigit() and int(length) > preauth_threshold
        )
        if not needs_preauth and force_when_unknown_length and not length.isdigit():
            needs_preauth = True
        if not needs_preauth:
            return None
        norm_path = re.sub(r"/{2,}", "/", request.url.path)
        is_model_api = norm_path.startswith(("/v1/", "/v1beta/"))
        is_ext_sync = norm_path in _EXTENSION_SYNC_PATHS
        try:
            if is_model_api:
                await run_in_threadpool(require_api_key, request)
                request.state._preauth_api_key_verified = True
            elif is_ext_sync:
                await run_in_threadpool(require_local_extension, request)
                request.state._preauth_local_ext_verified = True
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
        logger.error(
            "自动生成后台初始密码失败，请设置环境变量 AISTUDIO_WEB_PASSWORD 后重启: %s",
            exc,
        )
        return
    if password:
        from aistudio_api.config import resolve_data_dir

        pw_file = (resolve_data_dir() / INITIAL_PASSWORD_FILENAME).resolve()
        # 出于安全考虑，绝不在 stdout 或容器日志中明文打印初始密码，仅提示 0600 文件路径
        notice = (
            "\n"
            "==================================================================\n"
            "  首次启动：已自动生成后台登录密码（请登录后尽快修改）\n"
            f"    登录地址: http://<服务器地址>:{port}\n"
            f"    初始密码文件: {pw_file}（权限 0600）\n"
            "  出于安全考虑，初始密码不再明文输出到标准输出，请读取上述文件获取；修改密码后该文件会自动删除\n"
            "  本机浏览器扩展采用本机直连免密通信，无需填写管理密码\n"
            "==================================================================\n"
        )
        try:
            print(notice, flush=True)
        except (OSError, UnicodeEncodeError):
            logger.warning("已自动生成后台初始密码，见 %s", pw_file)
        return
    if (Path(settings.data_dir) / INITIAL_PASSWORD_FILENAME).is_file():
        logger.warning(
            "后台仍在使用自动生成的初始密码（见 data/%s），建议登录后修改",
            INITIAL_PASSWORD_FILENAME,
        )
    elif not is_web_auth_enabled():
        logger.warning(
            "尚未设置后台登录密码：现在只能在本机用 http://127.0.0.1:%d 打开后台，远程访问会被拒绝",
            port,
        )
    elif 0 < len((settings.web_password or "").strip()) < MIN_PASSWORD_LENGTH:
        logger.warning(
            "AISTUDIO_WEB_PASSWORD 太短，容易被猜中，建议至少 %d 位",
            MIN_PASSWORD_LENGTH,
        )


def main():
    from aistudio_api.config import (
        normalize_listen_host,
        normalize_listen_port,
        resolve_server_host,
        resolve_server_port,
        settings,
    )

    parser = argparse.ArgumentParser(description="AI Studio API Server")
    parser.add_argument("--port", type=int, default=resolve_server_port())
    parser.add_argument("--host", type=str, default=resolve_server_host())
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
