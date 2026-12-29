"""Local WAA proof signing client over multiplexed stdio IPC."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import time
from typing import Any

from aistudio_api.config import refresh_proxy_on_network_error, settings
from aistudio_api.domain.errors import (
    AccountRestrictedError,
    AccountVerificationRequiredError,
    AistudioError,
    RegionNotSupportedError,
    SessionExpiredError,
    TransportError,
    is_account_restricted_payload,
    is_account_verification_required_payload,
    is_login_redirect_payload,
    is_region_restricted_payload,
)
from aistudio_api.infrastructure.account.cookie_parser import (
    filter_minimal_cookies,
    get_tier_header_value,
)
from aistudio_api.infrastructure.gateway.wire_types import (
    AistudioContent,
    _normalize_standard_base64,
)
from aistudio_api.infrastructure.utils.logger import get_logger
from aistudio_api.infrastructure.waa.daemon import (
    LocalSignerProcess,
    get_signer_process,
    redact_proxy_for_log,
)

logger = get_logger("waa.signer")


def _sanitize_surrogates(text: str) -> str:
    """将 Python 字符串中的孤立 UTF-16 代理项统一替换为标准 U+FFFD，确保签名摘要与发送正文一致。"""
    if not text:
        return text
    # 快速路径：绝大多数文本无代理项，encode("utf-8") 零拷贝成功
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return "".join("\ufffd" if 0xD800 <= ord(ch) <= 0xDFFF else ch for ch in text)


def extract_content_digest(contents: list[AistudioContent]) -> tuple[str, str]:
    """Strictly extract contents for SHA-256 digest calculation.

    Follows Google AI Studio frontend logic (live_m=_b.js: _.gD / _.jn / _.VC):
    1. Only extracts contents (field 2), never includes system_instruction
    2. Parts: text -> getText(), inline_data -> data.Fe(), file -> getId()
    3. Joined by single space " " and hashed with sha256.
    Returns (prompt_string, sha256_hexdigest).
    """
    hash_parts: list[str] = []
    for content in contents:
        for part in content.parts:
            if part.file_id is not None:
                hash_parts.append(_sanitize_surrogates(str(part.file_id)))
            elif part.inline_data is not None:
                hash_parts.append(_normalize_standard_base64(str(part.inline_data[1])))
            elif (
                part.function_call is not None
                or part.function_response is not None
                or part.executable_code is not None
                or part.code_execution_result is not None
                or part.video_metadata is not None
            ):
                hash_parts.append("")
            elif part.text is not None:
                hash_parts.append(_sanitize_surrogates(str(part.text)))
            else:
                hash_parts.append("")
    prompt = " ".join(hash_parts)
    content_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    return prompt, content_hash


def extract_page_prompt(contents: list[AistudioContent]) -> str:
    """Extract non-thought text parts from the final turn for WAA page state sync."""
    if not contents:
        return ""
    last_turn = contents[-1]
    return " ".join(
        str(part.text)
        for part in last_turn.parts
        if (
            not part.thought
            and part.text
            and part.inline_data is None
            and part.file_id is None
            and part.function_call is None
            and part.function_response is None
            and part.executable_code is None
            and part.code_execution_result is None
            and part.video_metadata is None
        )
    )


_WAA_NETWORK_ERROR_HINTS: tuple[str, ...] = (
    "unexpected eof",
    "eof",
    "connection refused",
    "connection reset",
    "context deadline exceeded",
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
)


def _is_waa_network_error(err_msg: str) -> bool:
    low = (err_msg or "").lower()
    return any(hint in low for hint in _WAA_NETWORK_ERROR_HINTS)


class LocalIpcProofSigner:
    """Signs requests via the local SpiderMonkey 159 waa-signer stdio IPC child."""

    def __init__(
        self,
        process: LocalSignerProcess | None = None,
        timeout: float = 95.0,
    ) -> None:
        self._process = process or get_signer_process()
        self.timeout = timeout
        self.last_headers: dict[str, str] = {}
        self.last_pool_state: str = ""

    async def close(self) -> None:
        """Close local IPC signer resources if owned exclusively."""
        self.last_headers = {}

    async def mint_proof(
        self,
        *,
        cookies: dict[str, str],
        auth_user: str = "0",
        tier: str | None = None,
        is_trial: bool = False,
        model: str = "models/gemini-3.7-flash",
        prompt: str = "",
        page_prompt: str | None = None,
        digest: str | None = None,
        wire_contents: list[Any] | None = None,
        force_recreate: bool = False,
    ) -> str:
        """Request WAA proof from local waa-signer over stdio IPC."""
        min_cookies = filter_minimal_cookies(cookies)
        cookie_header = "; ".join(f"{k}={v}" for k, v in min_cookies.items())
        if not cookie_header:
            raise ValueError("Cannot mint proof: cookies are empty")

        g1_tier = get_tier_header_value(tier, is_trial=is_trial) or ""
        normalized_model = model if model.startswith("models/") else f"models/{model}"

        payload: dict[str, object] = {
            "cookies": cookie_header,
            "authUser": int(auth_user) if auth_user.isdigit() else 0,
            "g1Tier": g1_tier,
            "model": normalized_model,
            "prompt": prompt,
        }
        if page_prompt is not None:
            payload["pagePrompt"] = page_prompt
        if digest:
            payload["digest"] = digest
        if wire_contents is not None:
            payload["wireContents"] = wire_contents
        if force_recreate:
            payload["forceRecreate"] = True

        max_attempts = 2
        last_error: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            current_proxy = settings.proxy_url
            if current_proxy:
                payload["proxy"] = current_proxy
            else:
                payload.pop("proxy", None)
            try:
                t0 = time.perf_counter()
                target_proc = getattr(self._process, "_proc", None)
                data = await self._process.request(
                    "proof.mint",
                    payload,
                    timeout=self.timeout,
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000

                if not data.get("ok") or not data.get("proof"):
                    err_msg = str(data.get("error") or "unknown local IPC signer error")
                    if (
                        "隔离登录态失效" in err_msg
                        or "accounts.google.com" in err_msg.lower()
                        or is_login_redirect_payload(err_msg)
                    ):
                        raise SessionExpiredError(f"WAA 签名检测登录态失效: {err_msg}")
                    if is_region_restricted_payload(err_msg):
                        raise RegionNotSupportedError(
                            f"当前出口节点地区不受 AI Studio 支持，请切换代理节点后重试: {err_msg}"
                        )
                    if is_account_verification_required_payload(err_msg):
                        raise AccountVerificationRequiredError(
                            f"AI Studio 账号需要身份验证: {err_msg}"
                        )
                    if is_account_restricted_payload(err_msg):
                        raise AccountRestrictedError(
                            f"AI Studio 账号服务受限: {err_msg}"
                        )
                    if attempt < max_attempts and _is_waa_network_error(err_msg):
                        new_proxy, changed = refresh_proxy_on_network_error(
                            failed_proxy=current_proxy
                        )
                        if changed:
                            logger.warning(
                                "WAA 签名网络异常，检测到代理切换 (%s -> %s)，自动切换代理并重试: %s",
                                redact_proxy_for_log(current_proxy),
                                redact_proxy_for_log(new_proxy),
                                err_msg,
                            )
                            payload["forceRecreate"] = True
                            continue
                        # 代理端口未变更，但首次冷启动/代理冷节点握手可能卡死（不消耗模型额度）；
                        # 统一通过 restart_if_idle 在 _start_lock 内原子核验空闲（含 _pending）并节流重启，
                        # 避免 TOCTOU 误杀并发签名/流式请求或触发重启风暴。
                        if isinstance(self._process, LocalSignerProcess):
                            restarted = await self._process.restart_if_idle(
                                target_proc, min_interval=5.0
                            )
                            if restarted:
                                logger.warning(
                                    "WAA 签名初始化网络超时/断连（代理 %s 未变更，未消耗模型额度），已安全重启空闲签名进程并重试一次: %s",
                                    redact_proxy_for_log(current_proxy),
                                    err_msg,
                                )
                            else:
                                logger.warning(
                                    "WAA 签名初始化网络超时/断连（代理 %s 未变更），当前存在在途请求或处于重启冷却期，跳过重启整进程，仅重建当前账号 Worker 重试一次: %s",
                                    redact_proxy_for_log(current_proxy),
                                    err_msg,
                                )
                        else:
                            has_active_raw = getattr(
                                self._process, "has_active_rpcs", False
                            )
                            has_active_rpcs = (
                                has_active_raw
                                if isinstance(has_active_raw, bool)
                                else False
                            )
                            if has_active_rpcs:
                                logger.warning(
                                    "WAA 签名初始化网络超时/断连（代理 %s 未变更），当前存在其他在途请求，跳过重启整进程，仅重建当前账号 Worker 重试一次: %s",
                                    redact_proxy_for_log(current_proxy),
                                    err_msg,
                                )
                            else:
                                logger.warning(
                                    "WAA 签名初始化网络超时/断连（代理 %s 未变更，未消耗模型额度），重启签名进程并重试一次: %s",
                                    redact_proxy_for_log(current_proxy),
                                    err_msg,
                                )
                                stop_fn = getattr(self._process, "stop", None)
                                if callable(stop_fn):
                                    try:
                                        stop_res = stop_fn()
                                        if inspect.isawaitable(stop_res):
                                            await stop_res
                                    except Exception:
                                        pass
                        await asyncio.sleep(0.3)
                        payload["forceRecreate"] = True
                        continue
                    raise TransportError(f"Local proof minting failed: {err_msg}")

                proof = str(data["proof"])
                raw_headers = data.get("headers")
                if isinstance(raw_headers, dict):
                    self.last_headers = {str(k): str(v) for k, v in raw_headers.items()}
                else:
                    self.last_headers = {}
                pool_state = str(data.get("poolState") or "unknown")
                self.last_pool_state = pool_state
                logger.debug(
                    "本地 IPC 生成 WAA 签名成功: pool=%s, len=%d, headers=%d, 耗时=%.1fms",
                    pool_state,
                    len(proof),
                    len(self.last_headers),
                    elapsed_ms,
                )
                return proof
            except (
                SessionExpiredError,
                AccountVerificationRequiredError,
                AccountRestrictedError,
                RegionNotSupportedError,
            ):
                raise
            except TransportError as exc:
                # Only retry transient IPC pipe/startup failures, not WAA logical errors
                if "Local proof minting failed:" in str(exc):
                    raise
                last_error = exc
                logger.warning(
                    "本地 IPC 签名通信失败 (%d/%d): %s",
                    attempt,
                    max_attempts,
                    exc,
                )
                if attempt < max_attempts:
                    await asyncio.sleep(0.2)
            except AistudioError:
                raise
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "请求本地 IPC 签名异常 (%d/%d): %s",
                    attempt,
                    max_attempts,
                    exc,
                )
                if attempt < max_attempts:
                    await asyncio.sleep(0.2)

        raise TransportError(
            f"Local proof minting failed after {max_attempts} attempts: {last_error}"
        )


class WaaSigner:
    """Unified WAA signing facade backed by LocalIpcProofSigner."""

    def __init__(self, process: LocalSignerProcess | None = None) -> None:
        self._ipc_signer = LocalIpcProofSigner(process=process)

    async def close(self) -> None:
        """Close underlying local IPC signer resources."""
        await self._ipc_signer.close()

    @property
    def last_headers(self) -> dict[str, str]:
        """Get dynamic protocol headers returned by the last successful proof minting."""
        return self._ipc_signer.last_headers

    @property
    def last_pool_state(self) -> str:
        """Get worker pool state ('cold' or 'hot') from the last proof minting."""
        return self._ipc_signer.last_pool_state

    async def generate_snapshot_with_headers(
        self,
        contents: list[AistudioContent],
        cookies: dict[str, str],
        auth_user: str = "0",
        tier: str = "Free",
        is_trial: bool = False,
        model: str = "models/gemini-3.7-flash",
        force_recreate: bool = False,
    ) -> tuple[str, dict[str, str]]:
        """Generate fresh WAA proof token along with dynamic session headers."""
        proof = await self.generate_snapshot(
            contents=contents,
            cookies=cookies,
            auth_user=auth_user,
            tier=tier,
            is_trial=is_trial,
            model=model,
            force_recreate=force_recreate,
        )
        return proof, dict(self._ipc_signer.last_headers)

    async def generate_snapshot(
        self,
        contents: list[AistudioContent],
        cookies: dict[str, str],
        auth_user: str = "0",
        tier: str = "Free",
        is_trial: bool = False,
        model: str = "models/gemini-3.7-flash",
        force_recreate: bool = False,
    ) -> str:
        """Compute content hash and generate fresh WAA proof token without sending full wireContents over IPC."""
        prompt, content_hash = extract_content_digest(contents)
        page_prompt = extract_page_prompt(contents)
        logger.debug(
            "计算请求摘要: hash=%s, prompt_len=%d, page_prompt_len=%d, u/%s",
            content_hash[:8],
            len(prompt),
            len(page_prompt),
            auth_user,
        )

        return await self._ipc_signer.mint_proof(
            cookies=cookies,
            auth_user=auth_user,
            tier=tier,
            is_trial=is_trial,
            model=model,
            prompt="",
            page_prompt=page_prompt,
            digest=content_hash,
            force_recreate=force_recreate,
        )
