"""Direct HTTP streaming and non-streaming transport layer.

Provides high-performance, browserless HTTP communication with Google AI Studio
using connection pooling and chunk streaming.
"""

from __future__ import annotations

import os
import time
from collections.abc import AsyncGenerator
from contextlib import suppress

import httpx
from anyio import CancelScope

from aistudio_api.config import refresh_proxy_on_network_error, settings
from aistudio_api.domain.errors import TransportError
from aistudio_api.infrastructure.account.cookie_parser import (
    apply_set_cookies,
    calculate_sapisid_hash,
    filter_minimal_cookies,
    get_cookie_id_from_meta,
    get_tier_header_value,
    load_cookies_from_auth_file,
)
from aistudio_api.infrastructure.gateway.h2_keepalive import (
    _build_keepalive_socket_options,
    _install_http2_ping_keepalive,
)
from aistudio_api.infrastructure.gateway.headers import (
    merge_header_case_insensitive,
)
from aistudio_api.infrastructure.utils.logger import get_logger
from aistudio_api.infrastructure.waa.daemon import redact_proxy_for_log

logger = get_logger("transport")

# 连接层故障：TLS 读端被对端直接关闭（SSLEOFError / UNEXPECTED_EOF_WHILE_READING）、
# 协议帧错乱、连接被重置。这类异常意味着「这条 TCP 已经死了」，不是请求本身有问题。
_CONNECTION_LEVEL_ERRORS = (httpx.TransportError, OSError)

# 仅短时间内断连才按旧连接复用闪断 / 代理热切自动补发，避免 600s 超时断连盲目整包重试变成 1200s。
_STALE_RETRY_MAX_ELAPSED_SECONDS = 30.0
_PROXY_CHANGE_RETRY_MAX_ELAPSED_SECONDS = 120.0


def _is_force_direct_proxy(explicit_proxy_url: str | None) -> bool:
    """判断当前是否显式要求强制直连（控制台强制直连 / AISTUDIO_PROXY=direct / 显式空串）。"""
    if explicit_proxy_url == "":
        return True
    if explicit_proxy_url is None:
        if getattr(settings, "_has_proxy_url_override", False) and not getattr(
            settings, "_proxy_url_override", None
        ):
            return True
        raw_explicit = (os.getenv("AISTUDIO_PROXY") or "").strip().lower()
        if raw_explicit in ("none", "off", "direct", "disabled", "false"):
            return True
    return False


def _build_env_proxy_mounts(
    *,
    use_http2: bool,
    limits: httpx.Limits,
    socket_options: list[tuple[int, int, int]] | None,
) -> dict[str, httpx.AsyncBaseTransport] | None:
    """显式传入 transport= 时 httpx 会跳过环境代理，按需保留 HTTPS_PROXY/HTTP_PROXY mounts。"""
    try:
        from httpx._utils import get_environment_proxies

        env_proxies = get_environment_proxies()
    except Exception:
        return None
    if not env_proxies:
        return None
    from aistudio_api.infrastructure.gateway.ssl_context import (
        get_shared_ssl_context,
    )

    ssl_ctx = get_shared_ssl_context(http2=use_http2)
    mounts: dict[str, httpx.AsyncBaseTransport] = {}
    for pattern, proxy_url in env_proxies.items():
        if not proxy_url:
            continue
        mounts[pattern] = httpx.AsyncHTTPTransport(
            verify=ssl_ctx,
            proxy=proxy_url,
            http2=use_http2,
            limits=limits,
            socket_options=socket_options,
        )
    return mounts or None


async def _sync_signer_proxy_after_switch(new_proxy: str | None) -> None:
    """全局代理切换时同步停止旧出口 waa-signer，消除签名器与 HTTP 出口错位窗口。"""
    try:
        from aistudio_api.infrastructure.waa.daemon import sync_signer_proxy

        await sync_signer_proxy(new_proxy)
    except Exception:
        pass


def _http2_enabled() -> bool:
    """AISTUDIO_HTTP2=0 时退回 HTTP/1.1。

    部分代理/中间设备对 h2 的处理不完整，会在长连接上直接 RST 掉帧；
    排障时把它关掉可以立刻验证问题是否出在 h2 复用上。
    """
    raw = (os.getenv("AISTUDIO_HTTP2") or "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


# 这些头由本层重新计算或由 httpx 自行填充，必须整条剔除后再重建。
_DROPPED_HEADER_NAMES = frozenset(
    {
        "host",
        "content-length",
        "authorization",
        "x-goog-authuser",
        "x-aistudio-g1-tier",
    }
)


def _get_auth_cookies(auth_file: str | None = None) -> dict[str, str] | None:
    """Read credentials from the bound auth_file or active account."""
    if auth_file:
        cookies = load_cookies_from_auth_file(auth_file)
        if cookies:
            return cookies
    try:
        from aistudio_api.infrastructure.account.account_store import AccountStore

        store = AccountStore()
        active = store.get_active_account()
        if not active:
            return None
        auth_path = store.get_auth_path_optional(active.id, require_exists=True)
        if auth_path:
            cookies = load_cookies_from_auth_file(auth_path)
            if cookies:
                return cookies
    except Exception:
        pass
    return None


def _get_active_account_tier_info() -> tuple[str, bool]:
    """Read active account's subscription tier and trial flag."""
    try:
        from aistudio_api.infrastructure.account.account_store import AccountStore

        store = AccountStore()
        active = store.get_active_account()
        if active and getattr(active, "tier", None):
            return str(active.tier), bool(getattr(active, "is_trial", False))
    except Exception:
        pass
    return "Free", False


def _get_active_account_tier() -> str:
    """Read active account's subscription tier."""
    return _get_active_account_tier_info()[0]


def _sync_response_cookies(
    resp: httpx.Response,
    auth_file: str | None = None,
    cookies: dict[str, str] | None = None,
    expected_cookie_id: str | None = None,
) -> None:
    """捕获上游响应中的 Set-Cookie 并同步回内存与 AccountStore。"""
    set_cookies = resp.headers.get_list("set-cookie")
    if not set_cookies:
        return
    target_map = (
        cookies if cookies is not None else (_get_auth_cookies(auth_file) or {})
    )
    if not target_map:
        return
    updated = apply_set_cookies(target_map, set_cookies)
    if not updated:
        return
    logger.debug("捕获上游 Set-Cookie 更新: %s", updated)
    try:
        from aistudio_api.infrastructure.account.account_store import AccountStore

        AccountStore().update_account_cookies(
            auth_file=auth_file,
            new_cookies=target_map,
            expected_cookie_id=expected_cookie_id,
        )
    except Exception as e:
        logger.debug("持久化 Set-Cookie 失败: %s", e)


async def _ensure_authorization_header(
    headers: dict[str, str],
    auth_user: str = "0",
    tier: str | None = None,
    is_trial: bool | None = None,
    auth_file: str | None = None,
    cookies: dict[str, str] | None = None,
) -> dict[str, str]:
    """Ensure SAPISIDHASH Authorization, X-Goog-AuthUser, and X-AIStudio-G1-Tier are set."""
    incoming_auth = ""
    for k, v in headers.items():
        if k.lower() == "authorization" and v:
            incoming_auth = str(v)
            break

    # 大小写不敏感累积：HTTP/2 会把同名头压成同一个名字，若字典里残留仅大小写不同的
    # 两个键（如 -bin 与 -Bin），httpx 会把两条都发出去并触发上游 403。
    clean_headers: dict[str, str] = {}
    for k, v in headers.items():
        if k.lower() in _DROPPED_HEADER_NAMES:
            continue
        merge_header_case_insensitive(clean_headers, str(k), str(v))
    merge_header_case_insensitive(
        clean_headers, "X-Goog-AuthUser", str(auth_user or "0")
    )
    if tier is not None:
        effective_tier = tier
        if is_trial is not None:
            effective_is_trial = bool(is_trial)
        elif auth_file:
            from aistudio_api.infrastructure.account.cookie_parser import (
                get_is_trial_from_meta,
            )

            effective_is_trial = get_is_trial_from_meta(auth_file)
        else:
            effective_is_trial = False
    else:
        effective_tier, active_is_trial = _get_active_account_tier_info()
        effective_is_trial = bool(is_trial) if is_trial is not None else active_is_trial
    tier_header = get_tier_header_value(effective_tier, is_trial=effective_is_trial)
    if tier_header:
        merge_header_case_insensitive(clean_headers, "X-AIStudio-G1-Tier", tier_header)

    raw_cookie_dict = cookies or _get_auth_cookies(auth_file)
    cookie_dict = filter_minimal_cookies(raw_cookie_dict) if raw_cookie_dict else None

    if cookie_dict:
        fresh_auth = calculate_sapisid_hash(cookie_dict)
        if fresh_auth:
            merge_header_case_insensitive(clean_headers, "Authorization", fresh_auth)
        elif incoming_auth:
            merge_header_case_insensitive(clean_headers, "Authorization", incoming_auth)
        merge_header_case_insensitive(
            clean_headers,
            "Cookie",
            "; ".join(f"{k}={v}" for k, v in cookie_dict.items() if v),
        )
    elif incoming_auth:
        merge_header_case_insensitive(clean_headers, "Authorization", incoming_auth)

    return clean_headers


_UNSET_PROXY: object = object()


class HTTPStreamTransport:
    """Direct HTTP streaming and non-streaming transport layer."""

    def __init__(self, proxy_url: str | None = None, timeout: float = 900.0) -> None:
        self._explicit_proxy_url = proxy_url
        self.proxy_url = proxy_url if proxy_url is not None else settings.proxy_url
        self.timeout = timeout
        self._client: httpx.AsyncClient | None = None
        self._client_http2: bool = False
        self._client_proxy: object = _UNSET_PROXY
        self._client_refs: dict[int, int] = {}
        self._retired_clients: dict[int, httpx.AsyncClient] = {}

    def _retain_client(self, client: httpx.AsyncClient) -> None:
        cid = id(client)
        self._client_refs[cid] = self._client_refs.get(cid, 0) + 1

    async def _release_client(self, client: httpx.AsyncClient) -> None:
        cid = id(client)
        remaining = self._client_refs.get(cid, 1) - 1
        if remaining > 0:
            self._client_refs[cid] = remaining
            return
        self._client_refs.pop(cid, None)
        retired = self._retired_clients.pop(cid, None)
        if retired is not None and not retired.is_closed:
            with suppress(Exception):
                await retired.aclose()

    async def close(self) -> None:
        clients: list[httpx.AsyncClient] = []
        if self._client is not None:
            clients.append(self._client)
            self._client = None
        clients.extend(self._retired_clients.values())
        self._retired_clients.clear()
        self._client_refs.clear()
        for client in clients:
            if not client.is_closed:
                with suppress(Exception):
                    await client.aclose()

    async def _drop_client(
        self, reason: str, *, target: httpx.AsyncClient | None = None
    ) -> None:
        """TLS / 协议层异常后作废当前连接池，下一次请求重新握手。

        若仍有其他并发请求持有该 client，则仅从活跃槽位摘除并标记为待退役，
        等最后一个并发请求结束后再 ``aclose()``，避免误杀并发中的兄弟流。
        """
        if target is not None and self._client is not target:
            return
        client, self._client = self._client, None
        if client is None or client.is_closed:
            return
        cid = id(client)
        if self._client_refs.get(cid, 0) > 0:
            self._retired_clients[cid] = client
            logger.debug(
                "连接池已摘除并等待 %d 个活跃请求结束后关闭: %s",
                self._client_refs[cid],
                reason,
            )
            return
        with suppress(Exception):
            await client.aclose()
        logger.debug("已丢弃连接池: %s", reason)

    async def _get_client(self, *, force_http1: bool = False) -> tuple[httpx.AsyncClient, bool]:
        effective_proxy = (
            self._explicit_proxy_url
            if self._explicit_proxy_url is not None
            else settings.proxy_url
        )
        self.proxy_url = effective_proxy
        if (
            self._client is not None
            and not self._client.is_closed
            and self._client_proxy is not _UNSET_PROXY
            and effective_proxy != self._client_proxy
        ):
            logger.info(
                "检测到代理变更: %s -> %s，自动重建 HTTP 连接池",
                redact_proxy_for_log(
                    self._client_proxy if isinstance(self._client_proxy, str) else None
                ),
                redact_proxy_for_log(effective_proxy),
            )
            await self._drop_client("proxy_changed")
        desired_http2 = _http2_enabled() and not force_http1
        if self._client is not None and not self._client.is_closed:
            if force_http1 and self._client_http2:
                await self._drop_client("fallback_http1")
            elif not force_http1 and desired_http2 and not self._client_http2:
                await self._drop_client("restore_http2")
        reused = self._client is not None and not self._client.is_closed
        if not reused:
            self._client_proxy = effective_proxy
            use_http2 = desired_http2
            self._client_http2 = use_http2
            if use_http2:
                _install_http2_ping_keepalive()
            limits = httpx.Limits(
                max_keepalive_connections=20,
                max_connections=50,
                keepalive_expiry=60.0,
            )
            from aistudio_api.infrastructure.gateway.ssl_context import (
                get_shared_ssl_context,
            )

            ssl_ctx = get_shared_ssl_context(http2=use_http2)
            sock_opts = _build_keepalive_socket_options() or None
            transport = httpx.AsyncHTTPTransport(
                verify=ssl_ctx,
                proxy=effective_proxy or None,
                http2=use_http2,
                limits=limits,
                socket_options=sock_opts,
            )
            mounts = None
            if effective_proxy is None and not _is_force_direct_proxy(
                self._explicit_proxy_url
            ):
                mounts = _build_env_proxy_mounts(
                    use_http2=use_http2,
                    limits=limits,
                    socket_options=sock_opts,
                )
            self._client = httpx.AsyncClient(
                verify=ssl_ctx,
                timeout=httpx.Timeout(
                    timeout=None,
                    connect=20.0,
                    read=self.timeout,
                    write=60.0,
                    pool=20.0,
                ),
                transport=transport,
                mounts=mounts,
            )
        assert self._client is not None
        return self._client, reused

    async def send_request(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: str,
        auth_user: str = "0",
        tier: str | None = None,
        is_trial: bool | None = None,
        auth_file: str | None = None,
        cookies: dict[str, str] | None = None,
        expected_cookie_id: str | None = None,
    ) -> tuple[int, bytes]:
        """Execute non-streaming HTTP request directly."""
        t0 = time.perf_counter()
        # 必须在网络等待前捕获 Cookie 与代际，不能用响应到达后的新凭据回填。
        request_cookies = (
            cookies if cookies is not None else (_get_auth_cookies(auth_file) or {})
        )
        cookie_id = (
            expected_cookie_id
            if expected_cookie_id is not None
            else get_cookie_id_from_meta(auth_file)
        )
        clean_headers = await _ensure_authorization_header(
            headers,
            auth_user=auth_user,
            tier=tier,
            is_trial=is_trial,
            auth_file=auth_file,
            cookies=request_cookies,
        )
        is_generate_content = url.endswith("/GenerateContent")
        if is_generate_content:
            # 禁用 gzip 整包压缩缓冲，让假流式/非流式 GenerateContent 持续收包，避免思考期 0 字节撞代理/GFE 超时。
            merge_header_case_insensitive(clean_headers, "Accept-Encoding", "identity")
        logger.debug(
            "发送请求: url=%s, body_len=%d, u/%s",
            url,
            len(body),
            auth_user,
        )

        force_http1 = False
        for attempt in range(2):
            attempt_t0 = time.perf_counter()
            client, reused = await self._get_client(force_http1=force_http1)
            self._retain_client(client)
            status_received = False
            try:
                if is_generate_content:
                    body_buf = bytearray()
                    async with client.stream(
                        "POST",
                        url,
                        headers=clean_headers,
                        content=body.encode("utf-8", errors="replace"),
                    ) as resp:
                        _sync_response_cookies(
                            resp,
                            auth_file=auth_file,
                            cookies=request_cookies,
                            expected_cookie_id=cookie_id,
                        )
                        status_received = True
                        status_code = resp.status_code
                        async for chunk in resp.aiter_bytes():
                            if chunk:
                                body_buf.extend(chunk)
                    raw_content = bytes(body_buf)
                else:
                    resp = await client.post(
                        url,
                        headers=clean_headers,
                        content=body.encode("utf-8", errors="replace"),
                    )
                    _sync_response_cookies(
                        resp,
                        auth_file=auth_file,
                        cookies=request_cookies,
                        expected_cookie_id=cookie_id,
                    )
                    status_received = True
                    status_code = resp.status_code
                    raw_content = resp.content
                elapsed_ms = (time.perf_counter() - t0) * 1000
                logger.debug(
                    "请求完成: status=%d, 耗时=%.1fms, 响应长度=%d",
                    status_code,
                    elapsed_ms,
                    len(raw_content),
                )
                return status_code, raw_content
            except _CONNECTION_LEVEL_ERRORS as exc:
                attempt_elapsed = time.perf_counter() - attempt_t0
                err_detail = (
                    f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                )
                logger.error(
                    "HTTP 请求失败(连接层): url=%s, elapsed=%.1fs, error=%s",
                    url,
                    attempt_elapsed,
                    err_detail,
                )
                failed_proxy = (
                    self._client_proxy if isinstance(self._client_proxy, str) else None
                )
                await self._drop_client(err_detail, target=client)
                proxy_changed = False
                if self._explicit_proxy_url is None:
                    new_proxy, proxy_changed = refresh_proxy_on_network_error(
                        failed_proxy=failed_proxy
                    )
                    if proxy_changed:
                        logger.info(
                            "HTTP 连接异常后检测到代理切换: %s -> %s",
                            redact_proxy_for_log(failed_proxy),
                            redact_proxy_for_log(new_proxy),
                        )
                        await _sync_signer_proxy_after_switch(new_proxy)
                is_stale_h2_or_socks = isinstance(
                    exc, (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)
                )
                can_retry_proxy = (
                    proxy_changed
                    and attempt_elapsed < _PROXY_CHANGE_RETRY_MAX_ELAPSED_SECONDS
                )
                can_retry_stale = (
                    reused or is_stale_h2_or_socks
                ) and attempt_elapsed < _STALE_RETRY_MAX_ELAPSED_SECONDS
                if (
                    not status_received
                    and attempt == 0
                    and (can_retry_proxy or can_retry_stale)
                ):
                    if is_stale_h2_or_socks and failed_proxy and failed_proxy.startswith("socks"):
                        force_http1 = True
                    logger.info(
                        "连接层断连（未收到响应，耗时=%.1fs），自动重建连接补发一次: reason=%s, force_http1=%s",
                        attempt_elapsed,
                        "proxy_changed" if can_retry_proxy else "stale_connection",
                        force_http1,
                    )
                    continue
                if attempt == 0 and (proxy_changed or reused or is_stale_h2_or_socks):
                    logger.warning(
                        "连接层断连不自动补发: elapsed=%.1fs, status_received=%s, proxy_changed=%s",
                        attempt_elapsed,
                        status_received,
                        proxy_changed,
                    )
                raise TransportError(f"HTTP request failed: {err_detail}") from exc
            except Exception as exc:
                err_detail = (
                    f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                )
                logger.error("HTTP 请求失败: url=%s, error=%s", url, err_detail)
                raise TransportError(f"HTTP request failed: {err_detail}") from exc
            finally:
                with CancelScope(shield=True):
                    await self._release_client(client)
        raise TransportError("HTTP request failed: retry exhausted")

    async def send_streaming_request(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: str,
        auth_user: str = "0",
        tier: str | None = None,
        is_trial: bool | None = None,
        auth_file: str | None = None,
        cookies: dict[str, str] | None = None,
        expected_cookie_id: str | None = None,
    ) -> AsyncGenerator[tuple[str, object], None]:
        """Stream HTTP response chunks directly."""
        # 必须在网络等待前捕获 Cookie 与代际，不能用响应到达后的新凭据回填。
        request_cookies = (
            cookies if cookies is not None else (_get_auth_cookies(auth_file) or {})
        )
        cookie_id = (
            expected_cookie_id
            if expected_cookie_id is not None
            else get_cookie_id_from_meta(auth_file)
        )
        clean_headers = await _ensure_authorization_header(
            headers,
            auth_user=auth_user,
            tier=tier,
            is_trial=is_trial,
            auth_file=auth_file,
            cookies=request_cookies,
        )
        # 禁用上游 gzip 流式块压缩缓冲：httpx 默认发送 Accept-Encoding: gzip, deflate，
        # Google MakerSuite 开启 gzip 后会攒满压缩缓冲区甚至等到流结束才一次性 flush，
        # 导致真流式退化成“干等几十秒后 25ms 一次性全吐完”的假流体验。
        merge_header_case_insensitive(clean_headers, "Accept-Encoding", "identity")
        logger.debug("建立流式请求: url=%s, u/%s", url, auth_user)

        force_http1 = False
        for attempt in range(2):
            attempt_t0 = time.perf_counter()
            client, reused = await self._get_client(force_http1=force_http1)
            self._retain_client(client)
            resp = None
            status_emitted = False
            try:
                req = client.build_request(
                    "POST",
                    url,
                    headers=clean_headers,
                    content=body.encode("utf-8", errors="replace"),
                )
                resp = await client.send(req, stream=True)
                _sync_response_cookies(
                    resp,
                    auth_file=auth_file,
                    cookies=request_cookies,
                    expected_cookie_id=cookie_id,
                )
                status_emitted = True
                yield ("status", resp.status_code)

                if resp.status_code != 200:
                    err_body = await resp.aread()
                    yield ("chunk", err_body)
                    return

                async for chunk in resp.aiter_bytes():
                    if chunk:
                        yield ("chunk", chunk)
                return

            except _CONNECTION_LEVEL_ERRORS as exc:
                attempt_elapsed = time.perf_counter() - attempt_t0
                err_detail = (
                    f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                )
                logger.warning(
                    "流式传输异常(连接层, elapsed=%.1fs): %s",
                    attempt_elapsed,
                    err_detail,
                )
                failed_proxy = (
                    self._client_proxy if isinstance(self._client_proxy, str) else None
                )
                await self._drop_client(err_detail, target=client)
                proxy_changed = False
                if self._explicit_proxy_url is None:
                    new_proxy, proxy_changed = refresh_proxy_on_network_error(
                        failed_proxy=failed_proxy
                    )
                    if proxy_changed:
                        logger.info(
                            "流式传输异常后检测到代理切换: %s -> %s",
                            redact_proxy_for_log(failed_proxy),
                            redact_proxy_for_log(new_proxy),
                        )
                        await _sync_signer_proxy_after_switch(new_proxy)
                is_stale_h2_or_socks = isinstance(
                    exc, (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)
                )
                can_retry_proxy = (
                    proxy_changed
                    and attempt_elapsed < _PROXY_CHANGE_RETRY_MAX_ELAPSED_SECONDS
                )
                can_retry_stale = (
                    reused or is_stale_h2_or_socks
                ) and attempt_elapsed < _STALE_RETRY_MAX_ELAPSED_SECONDS
                if (
                    not status_emitted
                    and attempt == 0
                    and (can_retry_proxy or can_retry_stale)
                ):
                    if is_stale_h2_or_socks and failed_proxy and failed_proxy.startswith("socks"):
                        force_http1 = True
                    logger.info(
                        "流式握手阶段连接断连（尚未收到响应头，耗时=%.1fs），自动重建连接补发一次: reason=%s, force_http1=%s",
                        attempt_elapsed,
                        "proxy_changed" if can_retry_proxy else "stale_connection",
                        force_http1,
                    )
                    continue
                if not status_emitted and attempt == 0 and (
                    proxy_changed or reused or is_stale_h2_or_socks
                ):
                    logger.warning(
                        "流式握手断连超过闪断补发阈值，不再自动重发: elapsed=%.1fs, proxy_changed=%s",
                        attempt_elapsed,
                        proxy_changed,
                    )
                yield ("error", err_detail)
                return
            except Exception as exc:
                err_detail = (
                    f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                )
                logger.warning("流式传输异常: %s", err_detail)
                yield ("error", err_detail)
                return
            finally:
                with CancelScope(shield=True):
                    try:
                        if resp is not None:
                            with suppress(Exception):
                                await resp.aclose()
                    finally:
                        await self._release_client(client)
