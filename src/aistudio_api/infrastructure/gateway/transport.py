"""Direct HTTP streaming and non-streaming transport layer.

Provides high-performance, browserless HTTP communication with Google AI Studio
using connection pooling and chunk streaming.
"""

from __future__ import annotations

import base64
import json
import os
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress

import httpx
from anyio import CancelScope

from aistudio_api.config import refresh_proxy_on_network_error, settings
from aistudio_api.domain.errors import (
    AccountRestrictedError,
    AccountVerificationRequiredError,
    RegionNotSupportedError,
    RequestError,
    SessionExpiredError,
    TransportError,
    is_account_restricted_payload,
    is_account_verification_required_payload,
    is_login_redirect_payload,
    is_region_restricted_payload,
)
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
from aistudio_api.infrastructure.waa.daemon import (
    LocalSignerProcess,
    get_signer_process,
    redact_proxy_for_log,
)

logger = get_logger("transport")

_PROOF_INDEX_GENERATE_CONTENT = 4
_PROOF_INDEX_CREATE_DECISION = 4
_PROOF_INDEX_GENERATE_IMAGE = 2
_PROOF_INDEX_INTERACTION = 1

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


def _sync_set_cookies(
    set_cookies: list[str] | tuple[str, ...],
    *,
    auth_file: str | None = None,
    cookies: dict[str, str] | None = None,
    expected_cookie_id: str | None = None,
    source: str = "上游",
) -> None:
    """将 Set-Cookie 列表合并回内存与 AccountStore。"""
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
    logger.debug("捕获%s Set-Cookie 更新: %s", source, updated)
    try:
        from aistudio_api.infrastructure.account.account_store import AccountStore

        AccountStore().update_account_cookies(
            auth_file=auth_file,
            new_cookies=target_map,
            expected_cookie_id=expected_cookie_id,
        )
    except Exception as e:
        logger.debug("持久化%s Set-Cookie 失败: %s", source, e)


def _sync_response_cookies(
    resp: httpx.Response,
    auth_file: str | None = None,
    cookies: dict[str, str] | None = None,
    expected_cookie_id: str | None = None,
) -> None:
    """捕获上游响应中的 Set-Cookie 并同步回内存与 AccountStore。"""
    _sync_set_cookies(
        resp.headers.get_list("set-cookie"),
        auth_file=auth_file,
        cookies=cookies,
        expected_cookie_id=expected_cookie_id,
        source="上游",
    )


def _sync_raw_set_cookies(
    set_cookies: list[str] | tuple[str, ...],
    auth_file: str | None = None,
    cookies: dict[str, str] | None = None,
    expected_cookie_id: str | None = None,
) -> None:
    """将 IPC 返回的 Set-Cookie 列表合并回内存与 AccountStore。"""
    _sync_set_cookies(
        set_cookies,
        auth_file=auth_file,
        cookies=cookies,
        expected_cookie_id=expected_cookie_id,
        source=" IPC",
    )


def _extract_proof_from_body(url: str, body: str) -> str:
    """Extract pre-minted WAA proof from top-level JSPB array when already embedded."""
    if not body or not body.lstrip().startswith("["):
        return ""
    proof_idx: int | None = None
    if url.endswith(("/GenerateContent", "/StreamGenerateContent")):
        proof_idx = _PROOF_INDEX_GENERATE_CONTENT
    elif url.endswith("/CreateDecision"):
        proof_idx = _PROOF_INDEX_CREATE_DECISION
    elif url.endswith("/GenerateImage"):
        proof_idx = _PROOF_INDEX_GENERATE_IMAGE
    elif url.endswith(
        (
            "/CreateInteraction",
            "/CreateInteractionStream",
            "/GetInteractionStream",
            "/CancelInteraction",
        )
    ):
        proof_idx = _PROOF_INDEX_INTERACTION
    if proof_idx is None:
        return ""
    try:
        arr = json.loads(body)
        if isinstance(arr, list) and len(arr) > proof_idx:
            val = arr[proof_idx]
            if isinstance(val, str) and val.startswith("!"):
                return val
    except (TypeError, ValueError) as exc:
        logger.debug("从请求体提取 WAA proof 失败: %s", exc)
    return ""


async def _classify_ipc_rpc_error(
    err_msg: str, *, failed_proxy: str | None = None
) -> Exception:
    """将 Go waa-signer rpc.send 错误分类为准确领域异常，并在网络错误时尝试自动切换代理。"""
    if (
        "隔离登录态失效" in err_msg
        or "accounts.google.com" in err_msg.lower()
        or is_login_redirect_payload(err_msg)
    ):
        return SessionExpiredError(f"IPC 请求检测登录态失效: {err_msg}")
    if is_region_restricted_payload(err_msg):
        return RegionNotSupportedError(
            f"当前出口节点地区不受 AI Studio 支持，请切换代理节点后重试: {err_msg}"
        )
    if is_account_verification_required_payload(err_msg):
        return AccountVerificationRequiredError(
            f"AI Studio 账号需要身份验证: {err_msg}"
        )
    if is_account_restricted_payload(err_msg):
        return AccountRestrictedError(f"AI Studio 账号服务受限: {err_msg}")

    low = err_msg.lower()
    if any(
        hint in low
        for hint in (
            "unexpected eof",
            "connection refused",
            "connection reset",
            "i/o timeout",
            "proxyconnect",
            "wsarecv",
            "wsasend",
            "no such host",
            "tls handshake",
            "broken pipe",
            "forcibly closed",
            "connectex",
            "dial tcp",
            "server disconnected",
        )
    ):
        new_proxy, changed = refresh_proxy_on_network_error(failed_proxy=failed_proxy)
        if changed:
            logger.info(
                "IPC rpc.send 网络异常后检测到代理切换: %s -> %s",
                redact_proxy_for_log(failed_proxy),
                redact_proxy_for_log(new_proxy),
            )
            await _sync_signer_proxy_after_switch(new_proxy)
    return TransportError(f"HTTP request failed: {err_msg}")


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
    """Direct HTTP streaming and non-streaming transport layer (prefers Firefox 159 uTLS via IPC rpc.send)."""

    def __init__(
        self,
        proxy_url: str | None = None,
        timeout: float = 900.0,
        *,
        ipc_process: LocalSignerProcess | None = None,
        use_ipc: bool = True,
    ) -> None:
        self._explicit_proxy_url = proxy_url
        self.proxy_url = proxy_url if proxy_url is not None else settings.proxy_url
        self.timeout = timeout
        self._ipc_process = ipc_process
        self._use_ipc = use_ipc and not bool(
            (os.getenv("AISTUDIO_DISABLE_IPC_TRANSPORT") or "").strip()
        )
        self._client: httpx.AsyncClient | None = None
        self._client_is_internal: bool = False
        self._client_http2: bool = False
        self._client_proxy: object = _UNSET_PROXY
        self._httpx_refs: dict[int, tuple[httpx.AsyncClient, int]] = {}
        self._retired_httpx: dict[int, httpx.AsyncClient] = {}

    def _effective_proxy_url(self) -> str | None:
        effective = (
            self._explicit_proxy_url
            if self._explicit_proxy_url is not None
            else settings.proxy_url
        )
        self.proxy_url = effective
        return effective

    def _resolve_ipc_process(
        self, url: str, request_cookies: dict[str, str]
    ) -> LocalSignerProcess | None:
        if (
            not self._use_ipc
            or (self._client is not None and not self._client_is_internal)
            or not url.startswith(
                "https://alkalimakersuite-pa.clients6.google.com/$rpc/"
            )
        ):
            return None
        min_cookies = filter_minimal_cookies(request_cookies)
        if not min_cookies:
            return None
        if self._ipc_process is not None:
            return self._ipc_process
        proc = get_signer_process()
        return proc if proc.is_running else None

    def _build_ipc_send_params(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: str,
        auth_user: str,
        tier: str | None,
        is_trial: bool | None = None,
        auth_file: str | None = None,
        request_cookies: dict[str, str],
        stream: bool,
    ) -> dict[str, object]:
        min_cookies = filter_minimal_cookies(request_cookies)
        cookie_header = "; ".join(f"{k}={v}" for k, v in min_cookies.items() if v)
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
            effective_is_trial = (
                bool(is_trial) if is_trial is not None else active_is_trial
            )
        g1_tier = (
            get_tier_header_value(effective_tier, is_trial=effective_is_trial) or ""
        )
        embedded_proof = _extract_proof_from_body(url, body)
        caller_headers: dict[str, str] = {}
        for k, v in headers.items():
            if k.lower() in _DROPPED_HEADER_NAMES or k.lower() == "cookie":
                continue
            merge_header_case_insensitive(caller_headers, str(k), str(v))
        merge_header_case_insensitive(
            caller_headers, "X-Goog-AuthUser", str(auth_user or "0")
        )
        if g1_tier:
            merge_header_case_insensitive(caller_headers, "X-AIStudio-G1-Tier", g1_tier)
        if stream or url.endswith("/GenerateContent"):
            merge_header_case_insensitive(caller_headers, "Accept-Encoding", "identity")
        ipc_params: dict[str, object] = {
            "cookies": cookie_header,
            "authUser": int(auth_user) if str(auth_user).isdigit() else 0,
            "g1Tier": g1_tier,
            "url": url,
            "headers": caller_headers,
            "body": body,
            "proofField": 0,
            "proof": embedded_proof,
            "stream": stream,
            "timeoutMs": int(self.timeout * 1000),
        }
        effective_proxy = self._effective_proxy_url()
        if effective_proxy:
            ipc_params["proxy"] = effective_proxy
        return ipc_params

    def _retain_httpx_client(self, client: httpx.AsyncClient) -> None:
        cid = id(client)
        _, cnt = self._httpx_refs.get(cid, (client, 0))
        self._httpx_refs[cid] = (client, cnt + 1)

    async def _release_httpx_client(self, client: httpx.AsyncClient) -> None:
        cid = id(client)
        entry = self._httpx_refs.get(cid)
        if entry is not None:
            _, cnt = entry
            if cnt <= 1:
                self._httpx_refs.pop(cid, None)
            else:
                self._httpx_refs[cid] = (client, cnt - 1)
                return
        retired = self._retired_httpx.pop(cid, None)
        if retired is not None and not retired.is_closed:
            with suppress(Exception):
                await retired.aclose()

    async def close(self) -> None:
        client, self._client = self._client, None
        self._client_is_internal = False
        to_close: list[httpx.AsyncClient] = list(self._retired_httpx.values())
        self._retired_httpx.clear()
        self._httpx_refs.clear()
        if client is not None and client not in to_close:
            to_close.append(client)
        for cli in to_close:
            if not cli.is_closed:
                with suppress(Exception):
                    await cli.aclose()

    async def _drop_client(self, reason: str) -> None:
        """TLS / 协议层异常后作废整条连接池，下一次请求重新握手。

        若有其他并发请求正在复用该连接池，先摘除引用并延后至最后一个在途请求结束再关闭，
        避免一笔断连直接强杀同池其他并发流。
        """
        client, self._client = self._client, None
        self._client_is_internal = False
        if client is None or client.is_closed:
            return
        cid = id(client)
        if cid in self._httpx_refs:
            self._retired_httpx[cid] = client
            logger.debug("连接池尚有在途并发流，已标记延后退役: %s", reason)
            return
        with suppress(Exception):
            await client.aclose()
        logger.debug("已丢弃连接池: %s", reason)

    async def _get_client(
        self, *, force_http1: bool = False
    ) -> tuple[httpx.AsyncClient, bool]:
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
        if (
            self._client is not None
            and not self._client.is_closed
            and self._client_is_internal
        ):
            if force_http1 and self._client_http2:
                await self._drop_client("fallback_http1")
            elif not force_http1 and desired_http2 and not self._client_http2:
                # 单次 SOCKS 回退 HTTP/1.1 后，下一次正常请求自动恢复 HTTP/2 连接池
                await self._drop_client("restore_http2")
        has_existing = self._client is not None and not self._client.is_closed
        reused = has_existing and self._client_is_internal
        if not has_existing:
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
            self._client_is_internal = True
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
        ipc_proc = self._resolve_ipc_process(url, request_cookies)
        if ipc_proc is not None:
            ipc_params = self._build_ipc_send_params(
                url=url,
                headers=headers,
                body=body,
                auth_user=auth_user,
                tier=tier,
                is_trial=is_trial,
                auth_file=auth_file,
                request_cookies=request_cookies,
                stream=False,
            )
            data = await ipc_proc.request(
                "rpc.send", ipc_params, timeout=self.timeout + 5.0
            )
            if not data.get("ok"):
                err_msg = str(data.get("error") or "IPC rpc.send failed")
                raise await _classify_ipc_rpc_error(
                    err_msg, failed_proxy=self._effective_proxy_url()
                )
            raw_sc = data.get("setCookie")
            if isinstance(raw_sc, list):
                _sync_raw_set_cookies(
                    [str(x) for x in raw_sc if x],
                    auth_file=auth_file,
                    cookies=request_cookies,
                    expected_cookie_id=cookie_id,
                )
            status_code = int(str(data.get("status") or 200))
            b64_body = str(data.get("body") or "")
            raw_bytes = base64.b64decode(b64_body) if b64_body else b""
            return status_code, raw_bytes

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
            self._retain_httpx_client(client)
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
                await self._drop_client(err_detail)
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
                    if (
                        is_stale_h2_or_socks
                        and failed_proxy
                        and failed_proxy.startswith("socks")
                    ):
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
                    await self._release_httpx_client(client)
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
        ipc_proc = self._resolve_ipc_process(url, request_cookies)
        if ipc_proc is not None:
            ipc_params = self._build_ipc_send_params(
                url=url,
                headers=headers,
                body=body,
                auth_user=auth_user,
                tier=tier,
                is_trial=is_trial,
                auth_file=auth_file,
                request_cookies=request_cookies,
                stream=True,
            )
            try:
                async with aclosing(
                    ipc_proc.stream_request(
                        "rpc.send", ipc_params, timeout=self.timeout + 5.0
                    )
                ) as ipc_events:
                    async for ev in ipc_events:
                        ev_type = str(ev.get("event") or "")
                        if ev_type == "response":
                            raw_sc = ev.get("setCookie")
                            if isinstance(raw_sc, list):
                                _sync_raw_set_cookies(
                                    [str(x) for x in raw_sc if x],
                                    auth_file=auth_file,
                                    cookies=request_cookies,
                                    expected_cookie_id=cookie_id,
                                )
                            yield ("status", int(str(ev.get("status") or 200)))
                        elif ev_type == "chunk":
                            raw_chunk = ev.get("data")
                            if isinstance(raw_chunk, str) and raw_chunk:
                                if ev.get("encoding") == "utf8":
                                    yield ("chunk", raw_chunk.encode("utf-8"))
                                else:
                                    yield ("chunk", base64.b64decode(raw_chunk))
                        elif ev_type == "error" or not ev.get("ok", True):
                            err_msg = str(ev.get("error") or "IPC stream failed")
                            classified = await _classify_ipc_rpc_error(
                                err_msg, failed_proxy=self._effective_proxy_url()
                            )
                            if not isinstance(classified, TransportError):
                                raise classified
                            yield ("error", err_msg)
                            return
                        elif ev_type == "done":
                            return
            except (
                RequestError,
                SessionExpiredError,
                RegionNotSupportedError,
                AccountVerificationRequiredError,
                AccountRestrictedError,
            ):
                raise
            except Exception as exc:
                err_detail = (
                    f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                )
                yield ("error", err_detail)
            return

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
            self._retain_httpx_client(client)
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
                await self._drop_client(err_detail)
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
                    if (
                        is_stale_h2_or_socks
                        and failed_proxy
                        and failed_proxy.startswith("socks")
                    ):
                        force_http1 = True
                    logger.info(
                        "流式握手阶段连接断连（尚未收到响应头，耗时=%.1fs），自动重建连接补发一次: reason=%s, force_http1=%s",
                        attempt_elapsed,
                        "proxy_changed" if can_retry_proxy else "stale_connection",
                        force_http1,
                    )
                    continue
                if (
                    not status_emitted
                    and attempt == 0
                    and (proxy_changed or reused or is_stale_h2_or_socks)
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
                        await self._release_httpx_client(client)
