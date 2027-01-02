"""Gemini-compatible application service handlers."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path
from typing import Literal

from anyio import CancelScope
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from aistudio_api.api.response_models import (
    GeminiCandidateResponse,
    GeminiContentResponse,
    GeminiCountTokensResponse,
    GeminiCreateDecisionResponse,
    GeminiDecisionModalityUsage,
    GeminiDecisionUsageResponse,
    GeminiGenerateContentResponse,
    GeminiUsageMetadata,
)
from aistudio_api.api.responses import to_gemini_parts, to_gemini_usage_metadata
from aistudio_api.api.schemas import (
    GeminiCountTokensRequest,
    GeminiCreateDecisionRequest,
    GeminiGenerateContentRequest,
)
from aistudio_api.api.state import runtime_state
from aistudio_api.application import session_recovery as _session_recovery
from aistudio_api.application.account_orchestrator import (
    MAX_RETRIES,
    ensure_active_account,
    record_rotator_event,
    try_switch_account,
)
from aistudio_api.application.chat_service import (
    NormalizedGeminiRequest,
    normalize_gemini_request,
)
from aistudio_api.application.enhancements import (
    EnhancementFlags,
    apply_flags_to_request,
    inject_output_instruction,
    inject_output_tool,
    output_tool_text,
    resolve_flags,
    unwrap_output_tool,
)
from aistudio_api.domain.errors import (
    AccountRestrictedError,
    AccountVerificationRequiredError,
    AistudioError,
    AuthError,
    ModelUnavailableForAccountError,
    QuotaErrorInfo,
    RegionNotSupportedError,
    RequestError,
    SessionExpiredError,
    StaleSessionError,
    TransportError,
    UsageLimitExceeded,
    is_quota_counting_503_error,
    is_quota_counting_503_payload,
    is_transient_rpc_error,
    is_zero_quota_limit_error,
    parse_quota_error_info,
    parse_upstream_grpc_error,
)
from aistudio_api.infrastructure.account.account_store import AccountMeta
from aistudio_api.infrastructure.gateway.client import (
    AIStudioClient,
    PreparedRequest,
)
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.utils.attempt_context import (
    set_attempt_account,
    sync_attempt_account_from_task,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("api.gemini")

QUOTA_COUNTING_503_HINT = "此 503 高负载错误仍会计入账号额度，已停止自动重试，请耐心等待后再试，不要反复重试。"


def _request_context_snapshot(client: AIStudioClient) -> SessionContext:
    """在签名前绑定本次账号，未知来源用空上下文阻止回退到新活跃账号。"""
    session = getattr(client, "session", None)
    context = getattr(session, "active_context", None) if session is not None else None
    return context if isinstance(context, SessionContext) else SessionContext()


def _request_account(
    request_ctx: SessionContext | None,
) -> tuple[AccountMeta | None, str | None]:
    """按本次请求凭据定位账号，显式未知来源不能落到新的全局账号。"""
    account_svc = runtime_state.account_service
    if account_svc is None:
        return None, None
    if request_ctx is not None:
        if not request_ctx.auth_file:
            return None, None
        account_id = Path(request_ctx.auth_file).parent.name
        return account_svc.get_account(account_id), account_id
    account = account_svc.get_active_account()
    return account, account.id if account else None


def _is_request_generation_current(request_ctx: SessionContext | None) -> bool:
    """认证结果只能影响生成该请求时使用的 Cookie 代际。"""
    account_svc = runtime_state.account_service
    if request_ctx is None or not request_ctx.auth_file or account_svc is None:
        return True
    return bool(
        account_svc.is_cookie_generation_current(
            Path(request_ctx.auth_file).parent.name, request_ctx.cookie_id
        )
    )


def _record_request_rotator_event(
    event: Literal["auth_error", "rate_limited", "error", "success", "network"],
    *,
    model: str,
    request_ctx: SessionContext | None,
    usage: dict[str, object] | None = None,
    daily: bool = False,
    quota_info: QuotaErrorInfo | None = None,
) -> None:
    """只记录本次请求的当前代际账号，未知或已删除来源不影响新活跃账号。"""
    if request_ctx is None:
        record_rotator_event(
            event, model=model, usage=usage, daily=daily, quota_info=quota_info
        )
        return
    if not request_ctx.auth_file:
        return
    account, account_id = _request_account(request_ctx)
    rotator = runtime_state.rotator
    if (
        account is None
        or account_id is None
        or rotator is None
        or not _is_request_generation_current(request_ctx)
    ):
        return
    record_rotator_event(
        event,
        model=model,
        usage=usage,
        account_id=account_id,
        daily=daily,
        quota_info=quota_info,
    )


def _is_prepared_binding_current(prepared: PreparedRequest) -> bool:
    """重放缓存签名时核对账户启用状态、代际、登录索引与订阅权益。"""
    account_svc = runtime_state.account_service
    if account_svc is None:
        return True
    ctx = prepared.ctx
    account = account_svc.get_active_account()
    if (
        ctx is None
        or not ctx.auth_file
        or account is None
        or not account.enabled
        or Path(ctx.auth_file).parent.name != account.id
        or not _is_request_generation_current(ctx)
        or ctx.auth_user != account.auth_user
    ):
        return False
    from aistudio_api.infrastructure.account.cookie_parser import normalize_benefit_tier

    return normalize_benefit_tier(ctx.tier) == normalize_benefit_tier(account.tier)


async def _prepare_content_request(
    client: AIStudioClient,
    normalized: NormalizedGeminiRequest,
    prepared: PreparedRequest | None,
    *,
    force_recreate_signer: bool = False,
    ctx: SessionContext | None = None,
) -> PreparedRequest:
    """显式持有本次签名快照，普通与流式请求共用相同的上下文绑定。"""
    if prepared is not None and not force_recreate_signer:
        if _is_prepared_binding_current(prepared):
            return prepared
        logger.info("缓存签名的账户绑定已变化，重新准备请求")
    if isinstance(ctx, SessionContext):
        return await client.prepare_request(
            model=normalized.model,
            contents=normalized.contents,
            system_instruction_content=normalized.system_instruction,
            tools=normalized.tools,
            tool_config=normalized.tool_config,
            safety_settings=normalized.safety_settings,
            temperature=normalized.temperature,
            top_p=normalized.top_p,
            top_k=normalized.top_k,
            max_tokens=normalized.max_tokens,
            generation_config_overrides=normalized.generation_config_overrides,
            force_recreate_signer=force_recreate_signer,
            ctx=ctx,
        )
    return await client.prepare_request(
        model=normalized.model,
        contents=normalized.contents,
        system_instruction_content=normalized.system_instruction,
        tools=normalized.tools,
        tool_config=normalized.tool_config,
        safety_settings=normalized.safety_settings,
        temperature=normalized.temperature,
        top_p=normalized.top_p,
        top_k=normalized.top_k,
        max_tokens=normalized.max_tokens,
        generation_config_overrides=normalized.generation_config_overrides,
        force_recreate_signer=force_recreate_signer,
    )


AUTH_403_MAX_RETRIES = (
    5  # 403 阶梯重试机制：前 2 次重放，后 2 次重新签名，最后 1 次切号
)

# 上游一个字都没给（安全拦截 / 空候选）时，宁可回一句可读提示，也不要把
# finishReason=SAFETY + 零 parts 直接甩给客户端（Gemini 原生协议客户端会判定整轮失败）。
EMPTY_RESPONSE_FALLBACK_TEXT = (
    "（上游这次没有返回内容：常见于模型侧安全拦截或空候选。"
    "网关已自动重试；若仍为空请直接重发。）"
)

# 这些中止原因不向客户端暴露：内容已经补上或走了兜底提示，继续报会打断客户端整轮任务。
_CLIENT_SUPPRESSED_FINISH_REASONS = {
    "SAFETY",
    "RECITATION",
    "BLOCKLIST",
    "PROHIBITED_CONTENT",
    "SPII",
    "IMAGE_SAFETY",
    "IMAGE_PROHIBITED_CONTENT",
    "IMAGE_RECITATION",
}


async def resolve_model_path(model_path: str, client: AIStudioClient) -> str:
    """把请求里的模型名解析成上游真实存在的模型 ID（兼容旧文档名/第三方别名）。"""
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    session = getattr(client, "session", None)
    try:
        resolved, note = await model_discovery.resolve_available_model(
            model_path, session=session
        )
    except Exception as exc:  # 解析失败不阻断请求，交给上游按原名处理
        logger.debug("模型名解析失败，沿用原名: %s (%s)", model_path, exc)
        return model_path
    if note:
        logger.warning("模型名已替换: %s", note)
    return resolved or model_path


def response_text(resp: GeminiGenerateContentResponse) -> str:
    """取出响应里的正文（不含思维链）。"""
    chunks: list[str] = []
    for candidate in resp.candidates:
        for part in candidate.content.parts:
            if part.text and not part.thought:
                chunks.append(part.text)
    return "".join(chunks)


def _response_finish(resp: GeminiGenerateContentResponse) -> str:
    if not resp.candidates:
        return "STOP"
    return str(resp.candidates[0].finishReason or "STOP").upper()


def _accumulate_usage(
    base: dict[str, object] | None, extra: GeminiUsageMetadata
) -> dict[str, object]:
    """把续写轮次的用量累加进流式 usage 字典（键与 OpenAI/网关统计口径一致）。"""
    out = dict(base or {})

    def _add(key: str, value: object) -> None:
        try:
            out[key] = int(str(out.get(key) or 0)) + int(str(value or 0))
        except (TypeError, ValueError):
            return

    _add("prompt_tokens", extra.promptTokenCount)
    _add("completion_tokens", extra.candidatesTokenCount)
    _add("total_tokens", extra.totalTokenCount)
    details = out.get("completion_tokens_details")
    details_dict = dict(details) if isinstance(details, dict) else {}
    reasoning_total = int(details_dict.get("reasoning_tokens") or 0) + int(
        extra.thoughtsTokenCount or 0
    )
    if reasoning_total:
        details_dict["reasoning_tokens"] = reasoning_total
        out["completion_tokens_details"] = details_dict
    return out


async def generate_complete(
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient,
    flags: EnhancementFlags,
    *,
    track_activity: bool = True,
) -> GeminiGenerateContentResponse:
    """非流式生成：一次取回完整响应（外层登记调用活动：模型 / 方式 / token / 耗时）。"""
    from aistudio_api.infrastructure.utils import activity_log
    from aistudio_api.infrastructure.utils.attempt_context import (
        current_attempt_account,
    )

    if not track_activity:
        return await _generate_inner(model_path, req, client, flags)

    acc = current_attempt_account() or {}
    entry_id = activity_log.begin(
        model=model_path,
        mode=(
            "抗截断"
            if (flags.anti_truncation and flags.explicit_anti_truncation)
            else ("假流式" if flags.fake_stream else "同步")
        ),
        protocol=activity_log.current_protocol(),
        thinking=_describe_thinking_level(req, flags=flags),
        stream=False,
        message_count=len(req.contents),
        account_id=acc.get("account_id"),
        account_email=acc.get("account_email"),
        auth_user=acc.get("auth_user"),
    )
    activity_finished = False
    try:
        resp = await _generate_inner(model_path, req, client, flags)
        usage = getattr(resp, "usageMetadata", None)
        end_acc = current_attempt_account() or acc
        finish_reason = (
            getattr(resp.candidates[0], "finishReason", None)
            if getattr(resp, "candidates", None)
            else None
        )
        activity_finished = True
        activity_log.finish(
            entry_id,
            status="ok",
            http_status=200,
            prompt_tokens=getattr(usage, "promptTokenCount", 0) if usage else 0,
            completion_tokens=getattr(usage, "candidatesTokenCount", 0) if usage else 0,
            reasoning_tokens=getattr(usage, "thoughtsTokenCount", 0) if usage else 0,
            cached_tokens=getattr(usage, "cachedContentTokenCount", 0) if usage else 0,
            total_tokens=getattr(usage, "totalTokenCount", 0) if usage else 0,
            model=getattr(resp, "modelVersion", None) or model_path,
            finish_reason=finish_reason,
            account_id=end_acc.get("account_id"),
            account_email=end_acc.get("account_email"),
            auth_user=end_acc.get("auth_user"),
        )
        return resp
    except Exception as exc:
        end_acc = current_attempt_account() or acc
        activity_finished = True
        activity_log.finish(
            entry_id,
            status="error",
            error=f"{type(exc).__name__}: {exc}",
            http_status=getattr(exc, "status", None)
            or getattr(exc, "status_code", None),
            account_id=end_acc.get("account_id"),
            account_email=end_acc.get("account_email"),
            auth_user=end_acc.get("auth_user"),
        )
        raise
    finally:
        if not activity_finished:
            end_acc = current_attempt_account() or acc
            activity_log.finish(
                entry_id,
                status="aborted",
                error="客户端断开或任务已取消",
                model=model_path,
                account_id=end_acc.get("account_id"),
                account_email=end_acc.get("account_email"),
                auth_user=end_acc.get("auth_user"),
            )


async def _generate_inner(
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient,
    flags: EnhancementFlags,
) -> GeminiGenerateContentResponse:
    """非流式生成（不含活动统计）。

    抗截断＝「把正文塞进函数参数」，只在显式点名 ``-抗截断`` 时生效：
    注入唯一的正文出口工具（``output_text`` 的 ``content`` 参数），模型写完整轮内容后
    网关把它解包成普通正文；**只发一次上游请求，不续写、不重跑**。
    ``-流式`` / ``-假流式`` / 基础名不注入、不改写，原样透传。
    """
    req = apply_flags_to_request(req, flags, model_id=model_path)  # type: ignore[assignment]
    if not (flags.anti_truncation and flags.explicit_anti_truncation):
        return await _do_generate_content(model_path, req, client)  # type: ignore[return-value]

    req, output_tool = inject_output_tool(req, flags)
    if not output_tool:
        return await _do_generate_content(model_path, req, client)  # type: ignore[return-value]

    req = inject_output_instruction(req, flags)
    resp = await _do_generate_content(model_path, req, client)
    tool_text = output_tool_text(resp, output_tool)
    if tool_text is None:
        logger.info(
            "抗截断：模型未调用 %s，沿用其直接输出的正文（model=%s）",
            output_tool,
            model_path,
        )
        return resp  # type: ignore[return-value]
    logger.info(
        "抗截断：正文取自 %s 参数，长度=%d (model=%s)",
        output_tool,
        len(tool_text),
        model_path,
    )
    return unwrap_output_tool(resp, output_tool)  # type: ignore[return-value]


# 分钟级短冷却阈值：冷却时长不超过该值视为瞬时 RPM 限流，而非今日配额耗尽
SHORT_RATE_LIMIT_COOLDOWN_SECONDS = 600


AUTH_403_MAX_FAILOVERS = 2


class Auth403RetryManager:
    """403 阶梯重试管理器：单账号前 2 次重放、后 2 次重签、第 5 次切号；切号后归零单账号计数并受总切号上限约束。

    force_recreate_signer 用于通知本地 WAA IPC 签名器销毁僵死热 Worker 冷重建，
    由处理入口在当次请求中消费后立即归零，避免重复触发昂贵的冷启动。
    """

    def __init__(
        self,
        max_retries: int = AUTH_403_MAX_RETRIES,
        max_failovers: int = AUTH_403_MAX_FAILOVERS,
    ) -> None:
        self.per_account_403_count: int = 0
        self.total_403_failovers: int = 0
        self.max_retries: int = max_retries
        self.max_403_failovers: int = max(0, int(max_failovers))
        self.current_prepared: PreparedRequest | None = None
        self.pinned_ctx: SessionContext | None = None
        self.force_recreate_signer: bool = False

    @property
    def count(self) -> int:
        return self.per_account_403_count

    @count.setter
    def count(self, value: int) -> None:
        self.per_account_403_count = int(value)

    def reset_for_new_account(self) -> None:
        """切换到新账号后重置单账号 403 阶梯计数，保留单请求总切号次数。"""
        self.per_account_403_count = 0
        self.current_prepared = None
        self.pinned_ctx = None

    @staticmethod
    def _diagnostic_context(
        client: AIStudioClient,
        prepared: PreparedRequest | None,
        request_ctx: SessionContext | None,
    ) -> str:
        from aistudio_api.infrastructure.account.cookie_parser import (
            DEFAULT_BROWSER_USER_AGENT,
        )

        outer_ua = DEFAULT_BROWSER_USER_AGENT
        pool_state = ""
        if prepared is not None and isinstance(prepared.headers, dict):
            outer_ua = str(prepared.headers.get("User-Agent") or outer_ua)
        session = getattr(client, "session", None)
        signer = getattr(session, "_signer", None) if session is not None else None
        if signer is not None:
            pool_state = str(getattr(signer, "last_pool_state", "") or "")
        acc, acc_id = _request_account(request_ctx)
        auth_user = (
            acc.auth_user
            if acc is not None
            else (request_ctx.auth_user if request_ctx is not None else "0")
        )
        return (
            f"account={acc_id or 'unknown'}(u/{auth_user}), "
            f"signer=local_ipc, pool={pool_state or 'unknown'}, "
            f"ua={outer_ua[:48] or 'default'}"
        )

    async def handle_403(
        self,
        exc: Exception,
        *,
        model: str,
        client: AIStudioClient,
        request_ctx: SessionContext | None = None,
        has_yielded_data: bool = False,
    ) -> bool:
        if request_ctx is None and self.current_prepared is not None:
            request_ctx = self.current_prepared.ctx
        if not _is_request_generation_current(request_ctx):
            self.current_prepared = None
            self.pinned_ctx = None
            if not has_yielded_data:
                return True
            raise HTTPException(
                503, detail="Request credentials were replaced."
            ) from exc
        if has_yielded_data:
            raise HTTPException(
                403, detail={"message": str(exc), "type": "auth_error"}
            ) from exc

        diag = self._diagnostic_context(client, self.current_prepared, request_ctx)
        self.per_account_403_count += 1
        _record_request_rotator_event(
            "auth_error", model=model, request_ctx=request_ctx
        )

        # 0. 免费/试用 Pro 在付费模型上连续触发 2 次 403：大概率是该试用号无权调用该付费模型，
        #    直接自动标记该「账号×模型」不支持并秒切其他付费号，避免浪费后续 3 次重签与冷启动。
        active_acc, failed_id = _request_account(request_ctx)
        if (
            self.per_account_403_count >= 2
            and active_acc is not None
            and bool(getattr(active_acc, "is_trial", False))
            and failed_id
        ):
            is_paid_target = False
            try:
                from aistudio_api.infrastructure.gateway.model_discovery import (
                    model_discovery,
                )

                is_paid_target = model_discovery.is_paid_model(model)
            except Exception:
                is_paid_target = False
            if is_paid_target:
                rotator = runtime_state.rotator
                if rotator is not None:
                    rotator.record_model_unsupported(
                        failed_id,
                        model,
                        reason="试用/免费 Pro 账号在付费模型连续触发 403 权限拒绝",
                    )
                self.current_prepared = None
                self.pinned_ctx = None
                self.force_recreate_signer = False
                if (
                    self.total_403_failovers < self.max_403_failovers
                    and await try_switch_account(
                        model=model,
                        failed_account_id=failed_id,
                        expected_cookie_id=request_ctx.cookie_id
                        if request_ctx
                        else None,
                    )
                ):
                    self.total_403_failovers += 1
                    self.per_account_403_count = 0
                    logger.warning(
                        "试用 Pro 账号在付费模型 %s 连续 403，已单模型隔离并秒切备用付费账号 (%d/%d): %s",
                        model,
                        self.total_403_failovers,
                        self.max_403_failovers,
                        diag,
                    )
                    return True
                raise HTTPException(
                    403,
                    detail={
                        "message": f"当前试用 Pro 账号无法使用付费模型 {model}，且号池中暂无其他可用付费账号（该账号其他模型仍可正常使用）。",
                        "type": "model_unavailable_for_account",
                    },
                ) from exc

        # 1. 前 2 次 403: 重放已签名请求
        if self.per_account_403_count <= 2:
            # 本次快照由请求处理器绑定，不读取客户端共享的最近请求。
            self.force_recreate_signer = False
            logger.warning(
                "HTTP 403 重试 (%d/2 重放): model=%s, %s",
                self.per_account_403_count,
                model,
                diag,
            )
            return True

        # 2. 后 2 次 403: 重新生成 WAA 签名（默认不再用 Python httpx 调 accounts.google.com/RotateCookies，
        # 避免跨 TLS 指纹轮换 PSIDTS 触发 Google 设备风控登出）
        if self.per_account_403_count <= 4:
            self.current_prepared = None
            self.pinned_ctx = request_ctx
            if self.per_account_403_count == 3:
                from aistudio_api.infrastructure.gateway.model_defaults import (
                    get_configured_cookie_keepalive,
                )

                account_svc = runtime_state.account_service
                active_acc, _ = _request_account(request_ctx)
                if (
                    bool(
                        get_configured_cookie_keepalive().get(
                            "allow_direct_rotate", False
                        )
                    )
                    and account_svc is not None
                    and active_acc is not None
                    and hasattr(account_svc, "rotate_account_cookies")
                ):
                    try:
                        session = getattr(client, "session", None)
                        result = await account_svc.rotate_account_cookies(
                            active_acc.id, session
                        )
                        if result.get(
                            "stale"
                        ) is True or not _is_request_generation_current(request_ctx):
                            self.pinned_ctx = None
                            return True
                    except Exception:
                        pass
            self.force_recreate_signer = self.per_account_403_count == 3
            logger.warning(
                "HTTP 403 重试 (%d/2 重签): model=%s, force_recreate=%s, %s",
                self.per_account_403_count - 2,
                model,
                self.force_recreate_signer,
                diag,
            )
            return True

        # 3. 第 5 次 403: 切换备用账号（受单请求总切号上限约束，切号成功后归零单账号计数以恢复新号完整 5 级自愈）
        if self.per_account_403_count == 5:
            self.current_prepared = None
            self.pinned_ctx = None
            self.force_recreate_signer = True
            _, failed_id = _request_account(request_ctx)
            if self.total_403_failovers >= self.max_403_failovers:
                logger.error(
                    "HTTP 403 跨账号故障转移已达上限 (%d/%d)，停止重试: model=%s, %s",
                    self.total_403_failovers,
                    self.max_403_failovers,
                    model,
                    diag,
                )
                raise HTTPException(
                    403, detail={"message": str(exc), "type": "auth_error"}
                ) from exc
            if await try_switch_account(
                model=model,
                failed_account_id=failed_id,
                expected_cookie_id=request_ctx.cookie_id if request_ctx else None,
            ):
                account_svc = runtime_state.account_service
                curr_acc = (
                    account_svc.get_active_account()
                    if account_svc is not None
                    else None
                )
                curr_id = curr_acc.id if curr_acc is not None else None
                if (
                    account_svc is not None
                    and failed_id is not None
                    and curr_id == failed_id
                ):
                    logger.warning(
                        "HTTP 403 原地刷新同账号重试: model=%s, %s",
                        model,
                        diag,
                    )
                else:
                    self.total_403_failovers += 1
                    self.per_account_403_count = 0
                    logger.warning(
                        "HTTP 403 切换备用账号重试 (%d/%d): model=%s, %s",
                        self.total_403_failovers,
                        self.max_403_failovers,
                        model,
                        diag,
                    )
                return True
            logger.error(
                "HTTP 403 且无可用备用账号，停止重试: model=%s, %s", model, diag
            )
            raise HTTPException(
                403, detail={"message": str(exc), "type": "auth_error"}
            ) from exc

        raise HTTPException(
            403, detail={"message": str(exc), "type": "auth_error"}
        ) from exc


WIRE_TO_GEMINI_FINISH_REASON: dict[int, str] = {
    0: "FINISH_REASON_UNSPECIFIED",
    1: "STOP",
    2: "MAX_TOKENS",
    3: "SAFETY",
    4: "RECITATION",
    5: "OTHER",
    6: "LANGUAGE",
    7: "BLOCKLIST",
    8: "PROHIBITED_CONTENT",
    9: "SPII",
    10: "MALFORMED_FUNCTION_CALL",
    11: "IMAGE_SAFETY",
    12: "UNEXPECTED_TOOL_CALL",
    13: "TOO_MANY_TOOL_CALLS",
    14: "IMAGE_PROHIBITED_CONTENT",
    15: "IMAGE_OTHER",
    16: "NO_IMAGE",
    17: "IMAGE_RECITATION",
    18: "MISSING_THOUGHT_SIGNATURE",
}


def to_gemini_finish_reason(wire_code: int | str | None) -> str:
    if wire_code is None:
        return "STOP"
    if isinstance(wire_code, str):
        clean = wire_code.strip().upper()
        if not clean:
            return "STOP"
        if clean.isdigit():
            code_num = int(clean)
            if code_num == 22:
                return "STOP"
            return WIRE_TO_GEMINI_FINISH_REASON.get(
                code_num, "FINISH_REASON_UNSPECIFIED"
            )
        return clean
    if wire_code == 22:
        return "STOP"
    return WIRE_TO_GEMINI_FINISH_REASON.get(wire_code, "FINISH_REASON_UNSPECIFIED")


def clean_upstream_error_message(raw_msg: str) -> str:
    """Extract a clean, readable error message from Google/JSPB upstream error strings."""
    if not raw_msg:
        return ""
    text = raw_msg.strip()
    # 若不包含 JSPB/batchexecute 特征结构，直接保留原始错误文本
    if "[,[" not in text and "[null,[" not in text and not text.startswith("[,"):
        return text
    inner = text
    while True:
        m = re.match(r"^HTTP\s+\d+:\s*(.*)$", inner)
        if m:
            inner = m.group(1).strip()
        else:
            break
    _, msg = parse_upstream_grpc_error(inner)
    return msg or inner


def is_daily_quota_message(message: str) -> bool:
    """判断上游清理后的错误消息是否明确指向“日配额耗尽”。"""
    lowered = (message or "").casefold()
    return any(
        marker in lowered for marker in ("daily", "per day", "per_day", "perday")
    )


def active_account_cooldown_remaining(account_id: str | None, model: str) -> float:
    """查询账号在目标模型上的剩余冷却秒数，用于区分瞬时 RPM 限流与日配额耗尽。"""
    if not account_id:
        return 0.0
    rotator = runtime_state.rotator
    if rotator is None:
        return 0.0
    try:
        stats = rotator.get_account_stats(account_id)
        if stats is None:
            return 0.0
        return float(stats.get_cooldown_remaining(model))
    except Exception:
        return 0.0


# 网络/上游抖动类状态码：这类失败与账号额度无关，禁止写模型冷却
NETWORK_ERROR_STATUS = frozenset({408, 425, 500, 502, 503, 504})


def is_network_class_error(exc: Exception) -> bool:
    """判定异常是否属于网络/上游抖动（403 之外的 5xx、传输中断、超时）。

    这类故障只影响本次请求的连通性，不代表账号在该模型上的日额度耗尽，
    因此只能计入网络故障分并做「同账号退避 → 再轮询换号」处理。
    但特定高负载 503 仍计入额度且严禁重试，必须排除在外。
    """
    if isinstance(exc, ModelUnavailableForAccountError):
        return False
    if isinstance(exc, RegionNotSupportedError):
        return False
    if is_quota_counting_503_error(exc):
        return False
    if isinstance(exc, (TransportError, asyncio.TimeoutError, TimeoutError)):
        return True
    if isinstance(exc, RequestError):
        status = exc.status
        return status == 0 or status in NETWORK_ERROR_STATUS
    return False


_LAST_BROWSER_REFRESH = _session_recovery.LAST_LOCAL_SYNC
_LAST_BROWSER_NEEDS_LOGIN = _session_recovery.LAST_NEEDS_LOGIN
_LAST_FORCE_TAB_RECOVERY = _session_recovery.LAST_TAB_RECOVERY
_allow_force_tab_recovery = _session_recovery.allow_force_tab_recovery
_allow_browser_refresh = _session_recovery.allow_local_sync
recover_session_on_401 = _session_recovery.recover_session_on_401

_LAST_401_REFRESH: dict[str, float] = {}


def _allow_401_refresh(account_id: str, cooldown_seconds: float = 300.0) -> bool:
    """401 后的 Cookie 续期重试限流：同一账号 5 分钟内只允许一次，避免打转。"""
    import time as _time

    now = _time.time()
    last = _LAST_401_REFRESH.get(account_id, 0.0)
    if now - last < cooldown_seconds:
        return False
    _LAST_401_REFRESH[account_id] = now
    return True


def classify_gemini_error_payload(exc: Exception) -> tuple[int, str, str]:
    """Extract standard Gemini HTTP status code, message, and status string from an exception."""
    if isinstance(exc, SessionExpiredError):
        return (
            401,
            "All accounts have expired sessions. Please import fresh cookies.",
            "UNAUTHENTICATED",
        )
    if isinstance(exc, ModelUnavailableForAccountError):
        return 403, str(exc), "PERMISSION_DENIED"
    if isinstance(exc, RegionNotSupportedError):
        return 403, str(exc), "PERMISSION_DENIED"
    if isinstance(exc, AuthError):
        return 403, str(exc), "PERMISSION_DENIED"
    if isinstance(exc, UsageLimitExceeded):
        return 429, str(exc), "RESOURCE_EXHAUSTED"
    if isinstance(exc, (ValueError, RequestValidationError)):
        return 400, str(exc), "INVALID_ARGUMENT"
    if isinstance(exc, HTTPException):
        status = exc.status_code
        detail = exc.detail
        raw_msg = detail.get("message") if isinstance(detail, dict) else detail
        msg = str(raw_msg) if raw_msg is not None else ""
        clean_msg = clean_upstream_error_message(msg)
        status_map = {
            400: "INVALID_ARGUMENT",
            401: "UNAUTHENTICATED",
            403: "PERMISSION_DENIED",
            404: "NOT_FOUND",
            429: "RESOURCE_EXHAUSTED",
            500: "INTERNAL",
            502: "UNAVAILABLE",
            503: "UNAVAILABLE",
            504: "DEADLINE_EXCEEDED",
        }
        return (
            status,
            clean_msg,
            status_map.get(status, "INTERNAL" if status >= 500 else "UNKNOWN"),
        )
    if isinstance(exc, RequestError):
        status = exc.status if exc.status > 0 else 500
        clean_msg = clean_upstream_error_message(str(exc))
        status_map = {
            400: "INVALID_ARGUMENT",
            401: "UNAUTHENTICATED",
            403: "PERMISSION_DENIED",
            404: "NOT_FOUND",
            429: "RESOURCE_EXHAUSTED",
            500: "INTERNAL",
            502: "UNAVAILABLE",
            503: "UNAVAILABLE",
            504: "DEADLINE_EXCEEDED",
        }
        return (
            status,
            clean_msg,
            status_map.get(status, "INTERNAL" if status >= 500 else "UNKNOWN"),
        )
    if isinstance(exc, TimeoutError):
        return (
            504,
            str(exc) or "Upstream model response timed out.",
            "DEADLINE_EXCEEDED",
        )
    try:
        import httpx

        if isinstance(exc, httpx.TimeoutException):
            return (
                504,
                str(exc) or "Upstream model response timed out.",
                "DEADLINE_EXCEEDED",
            )
    except Exception:
        pass
    if isinstance(exc, TransportError):
        return 502, str(exc), "UNAVAILABLE"
    if isinstance(exc, AistudioError):
        return 500, str(exc), "INTERNAL"
    return 500, str(exc), "INTERNAL"


_WIRE_LEVEL_NAMES: dict[int, str] = {
    1: "low",
    2: "medium",
    3: "high",
    4: "minimal",
    5: "xhigh",
    6: "xhigh",
}


def _describe_thinking_level(
    req: GeminiGenerateContentRequest,
    *,
    normalized: NormalizedGeminiRequest | None = None,
    flags: EnhancementFlags | None = None,
) -> str:
    """提取本次调用实际生效的思考强度，仅用于实时调用监控展示。"""
    overrides = (
        getattr(normalized, "generation_config_overrides", None)
        if normalized is not None
        else None
    )
    if isinstance(overrides, dict) and "thinking_config" in overrides:
        wire_tc = overrides.get("thinking_config")
        if wire_tc is None:
            return "none"
        if isinstance(wire_tc, (list, tuple)):
            level_code = wire_tc[3] if len(wire_tc) > 3 else None
            if (
                isinstance(level_code, int)
                and not isinstance(level_code, bool)
                and level_code in _WIRE_LEVEL_NAMES
            ):
                return _WIRE_LEVEL_NAMES[level_code]
            budget_val = wire_tc[1] if len(wire_tc) > 1 else None
            if isinstance(budget_val, int) and not isinstance(budget_val, bool):
                if budget_val == -1:
                    return "auto"
                return "none" if budget_val <= 0 else f"budget:{budget_val}"
            return "auto"

    if flags is not None and flags.forced_thinking_level:
        return str(flags.forced_thinking_level).strip().lower()

    gen_cfg = getattr(req, "generationConfig", None)
    tc = getattr(gen_cfg, "thinkingConfig", None) if gen_cfg is not None else None
    if isinstance(tc, dict):
        raw_lvl = tc.get("thinkingLevel", tc.get("thinking_level", tc.get("level")))
        if isinstance(raw_lvl, int) and not isinstance(raw_lvl, bool):
            if raw_lvl in _WIRE_LEVEL_NAMES:
                return _WIRE_LEVEL_NAMES[raw_lvl]
        elif isinstance(raw_lvl, str) and raw_lvl.strip():
            norm = raw_lvl.strip().lower().replace("-", "_").replace(" ", "_")
            if norm == "none":
                return "low"
            if norm in ("off", "disable", "disabled", "0"):
                return "none"
            if norm in ("xhigh", "extra_high"):
                return "xhigh"
            if norm in ("low", "medium", "high", "minimal", "auto"):
                return norm
        raw_budget = tc.get(
            "thinkingBudget", tc.get("thinking_budget", tc.get("budget"))
        )
        if raw_budget is not None and not isinstance(raw_budget, bool):
            try:
                budget_num = int(str(raw_budget))
                return "none" if budget_num <= 0 else f"budget:{budget_num}"
            except (TypeError, ValueError):
                pass
        if tc.get("includeThoughts") is False or tc.get("include_thoughts") is False:
            return "none"
    elif isinstance(tc, (list, tuple)):
        level_code = tc[3] if len(tc) > 3 else None
        if (
            isinstance(level_code, int)
            and not isinstance(level_code, bool)
            and level_code in _WIRE_LEVEL_NAMES
        ):
            return _WIRE_LEVEL_NAMES[level_code]
        budget_val = tc[1] if len(tc) > 1 else None
        if isinstance(budget_val, int) and not isinstance(budget_val, bool):
            return "none" if budget_val <= 0 else f"budget:{budget_val}"

    eff = (
        getattr(gen_cfg, "reasoningEffort", None) if gen_cfg is not None else None
    ) or getattr(req, "reasoningEffort", None)
    if isinstance(eff, str) and eff.strip():
        norm_eff = eff.strip().lower().replace("-", "_").replace(" ", "_")
        if norm_eff == "none":
            return "low"
        if norm_eff in ("off", "disable", "disabled", "0"):
            return "none"
        if norm_eff in ("xhigh", "extra_high"):
            return "xhigh"
        if norm_eff in ("low", "medium", "high", "minimal", "auto"):
            return norm_eff

    return "auto"


def _effective_ordinary_max_attempts() -> int:
    """按用户配置的 auto_retry 返回普通失败总尝试上限（默认关闭 = 1 次，不重试）。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_auto_retry_settings,
    )

    cfg = get_configured_auto_retry_settings()
    if not cfg.get("enabled"):
        return 1
    raw_retries = cfg.get("max_retries", 0)
    retries = (
        int(raw_retries)
        if isinstance(raw_retries, int) and not isinstance(raw_retries, bool)
        else 0
    )
    return 1 + max(0, min(10, retries))


async def handle_attempt_exception(
    exc: Exception,
    *,
    attempt: int,
    model_path: str,
    normalized_model: str | None,
    request_ctx: SessionContext | None = None,
    has_yielded_data: bool = False,
    failover_attempt: int | None = None,
) -> bool:
    """Handle per-attempt error classification and account switching.

    Returns True if the operation should be retried, or raises HTTPException / re-raises.
    """
    target_model = normalized_model or model_path
    account_svc = runtime_state.account_service
    active_acc, failed_id = _request_account(request_ctx)
    # 把「本次尝试用的是哪个账号」写进上下文，后续 record_error 会自动带上
    from aistudio_api.infrastructure.utils.attempt_context import set_attempt_account

    set_attempt_account(
        account_id=failed_id
        or (getattr(active_acc, "id", None) if active_acc else None),
        email=getattr(active_acc, "email", None) if active_acc else None,
        auth_user=(
            getattr(active_acc, "auth_user", None)
            if active_acc is not None
            else (request_ctx.auth_user if request_ctx is not None else None)
        ),
        model=target_model,
        attempt=attempt,
    )
    if isinstance(exc, StaleSessionError):
        if not has_yielded_data:
            logger.info("请求凭据代际已更新，重新准备请求: model=%s", target_model)
            return True
        raise HTTPException(503, detail="Request credentials were replaced.") from exc
    if isinstance(exc, AuthError) and not _is_request_generation_current(request_ctx):
        if not has_yielded_data:
            logger.info("忽略旧 Cookie 代际的认证结果: account=%s", failed_id)
            return True
        raise HTTPException(503, detail="Request credentials were replaced.") from exc

    if isinstance(exc, ValueError):
        raise HTTPException(
            400, detail={"message": str(exc), "type": "bad_request"}
        ) from exc

    if isinstance(exc, SessionExpiredError):
        if not has_yielded_data and account_svc is not None and active_acc is not None:
            # 遇到 401 时先探活会话并尝试轮换滚动 Cookie，若拿到新 PSIDTS 则原地重试
            try:
                from aistudio_api.infrastructure.browser import (
                    extension_bridge,
                )

                ext_connected = extension_bridge.is_connected()
                # 按浏览器会话组（cookie_id）限流：同一浏览器下的多个子账号共享一份登录态，
                # 避免 401 时短短几秒内对同一个浏览器连发多次刷新指令触发 Google 风控。
                session_throttle_key = str(
                    getattr(active_acc, "cookie_id", None) or active_acc.id
                )

                if ext_connected:
                    rec = await recover_session_on_401(
                        account_id=active_acc.id,
                        cookie_id=getattr(active_acc, "cookie_id", None),
                        local_reason="401_recovery",
                        tab_reason="401_tab_recovery",
                        allow_tab_fallback=True,
                        accept_updated_on_tab=False,
                    )
                    if rec.recovered:
                        return True
                else:
                    from aistudio_api.infrastructure.gateway.model_defaults import (
                        get_configured_cookie_keepalive,
                    )

                    if bool(
                        get_configured_cookie_keepalive().get(
                            "allow_direct_rotate", False
                        )
                    ):
                        from aistudio_api.infrastructure.account.cookie_parser import (
                            load_cookies_from_auth_file,
                            probe_aistudio_session,
                        )

                        auth_path = account_svc.get_account_auth_path(active_acc.id)
                        cdict = (
                            load_cookies_from_auth_file(auth_path) if auth_path else {}
                        )
                        if cdict:
                            alive, _ = await probe_aistudio_session(cdict)
                            if not _is_request_generation_current(request_ctx):
                                return True
                            if alive and hasattr(account_svc, "rotate_account_cookies"):
                                session = (
                                    runtime_state.client.session
                                    if runtime_state.client
                                    else None
                                )
                                rot_res = await account_svc.rotate_account_cookies(
                                    active_acc.id, session
                                )
                                if rot_res.get(
                                    "stale"
                                ) is True or not _is_request_generation_current(
                                    request_ctx
                                ):
                                    return True
                                if rot_res.get("ok") and _allow_401_refresh(
                                    session_throttle_key
                                ):
                                    logger.info(
                                        "账号 %s 触发 401 后完成 Cookie 轮换(updated=%s)，原地重试",
                                        active_acc.id,
                                        rot_res.get("updated"),
                                    )
                                    return True
            except Exception as rot_err:
                logger.debug("401 Cookie 轮换/浏览器刷新异常: %s", rot_err)

        if not _is_request_generation_current(request_ctx):
            return True
        logger.warning("账号登录态已失效: account=%s, %s", failed_id, exc)
        if not has_yielded_data and await try_switch_account(
            model=target_model,
            failed_account_id=failed_id,
            is_session_expired=True,
            expected_cookie_id=request_ctx.cookie_id if request_ctx else None,
        ):
            shown_failover = (
                failover_attempt if failover_attempt is not None else attempt
            ) + 1
            logger.info("已切换账号重试 (%d/%d)", shown_failover, MAX_RETRIES)
            return True
        raise HTTPException(
            401,
            detail={
                "message": "All accounts encountered login redirect or expired sessions. Please import fresh cookies.",
                "type": "auth_error",
            },
        ) from exc

    if isinstance(exc, ModelUnavailableForAccountError):
        if not _is_request_generation_current(request_ctx):
            if not has_yielded_data:
                logger.info("忽略旧 Cookie 代际的模型不可用错误: account=%s", failed_id)
                return True
            raise HTTPException(
                503, detail="Request credentials were replaced."
            ) from exc
        rotator = runtime_state.rotator
        if rotator is not None and failed_id:
            rotator.record_model_unsupported(
                failed_id, target_model, reason=clean_upstream_error_message(str(exc))
            )
        logger.warning(
            "账号 %s 不支持模型 %s，已单模型隔离（不影响该号其他模型）: %s",
            failed_id or "unknown",
            target_model,
            exc,
        )
        if not has_yielded_data and await try_switch_account(
            model=target_model,
            failed_account_id=failed_id,
            expected_cookie_id=request_ctx.cookie_id if request_ctx else None,
        ):
            shown_failover = (
                failover_attempt if failover_attempt is not None else attempt
            ) + 1
            logger.info(
                "已自动切换至其他支持模型 %s 的账号重试 (%d/%d)",
                target_model,
                shown_failover,
                MAX_RETRIES,
            )
            return True
        raise HTTPException(
            403,
            detail={
                "message": (
                    f"号池中当前可用账号均不支持模型 {target_model}"
                    f"（常见于免费/试用 Pro 无法使用该旗舰模型）：{clean_upstream_error_message(str(exc))}"
                ),
                "type": "model_unavailable_for_account",
            },
        ) from exc

    if isinstance(exc, RegionNotSupportedError):
        # 代理出口地区不受支持与账号本身无关：严禁禁用账号、严禁记 auth_errors、严禁标需验证
        logger.warning(
            "出口节点地区不受 AI Studio 支持（已隔离保护，未禁用账号 %s）: %s",
            failed_id or "unknown",
            exc,
        )
        raise HTTPException(
            403,
            detail={
                "message": str(exc),
                "type": "region_not_supported",
            },
        ) from exc

    if isinstance(exc, (AccountVerificationRequiredError, AccountRestrictedError)):
        if not _is_request_generation_current(request_ctx):
            if not has_yielded_data:
                logger.info("忽略旧 Cookie 代际的验证/受限结果: account=%s", failed_id)
                return True
            raise HTTPException(
                503, detail="Request credentials were replaced."
            ) from exc
        _record_request_rotator_event(
            "auth_error", model=target_model, request_ctx=request_ctx
        )
        verification_needed = isinstance(exc, AccountVerificationRequiredError)
        if account_svc is not None and failed_id:
            auth_u = (
                active_acc.auth_user
                if active_acc is not None
                else (request_ctx.auth_user if request_ctx is not None else "0")
            )
            if verification_needed:
                # 打上「需人工验证」标记并停用；控制台会弹出提示和验证入口
                marked = account_svc.mark_needs_verification(failed_id, str(exc))
                logger.error(
                    "账号 %s (u/%s) 需要身份验证，已标记并停用 (needs_verification=%s)。"
                    "请用浏览器打开 https://aistudio.google.com 完成验证，"
                    "再到号池点「已完成验证」恢复。详情: %s",
                    failed_id,
                    auth_u,
                    bool(marked and marked.needs_verification),
                    exc,
                )
            else:
                disabled = account_svc.toggle_account_enabled(failed_id, False)
                logger.error(
                    "账号 %s (u/%s) 服务受限，已自动禁用 (disabled=%s): %s",
                    failed_id,
                    auth_u,
                    disabled is not None and not disabled.enabled,
                    exc,
                )
        if not has_yielded_data and await try_switch_account(
            model=target_model,
            failed_account_id=failed_id,
            expected_cookie_id=request_ctx.cookie_id if request_ctx else None,
        ):
            shown_failover = (
                failover_attempt if failover_attempt is not None else attempt
            ) + 1
            logger.info("已切换账号重试 (%d/%d)", shown_failover, MAX_RETRIES)
            return True
        if verification_needed:
            from aistudio_api.domain.errors import is_captcha_challenge_payload

            target = failed_id or "当前账号"
            captcha = is_captcha_challenge_payload(str(exc))
            if captcha:
                message = (
                    f"账号 {target} 触发了 Google reCAPTCHA 人机验证（手机扫码那种），"
                    "本请求已中止。请用浏览器（同一出口 IP）打开 "
                    "https://aistudio.google.com ，用手机扫描页面上的二维码完成验证，"
                    "通过后重新导出该账号 Cookie 并导入，再到号池点「已完成验证」。"
                )
            else:
                message = (
                    f"账号 {target} 需要完成 Google 身份验证，本请求已中止。"
                    "请用浏览器打开 https://aistudio.google.com 完成验证"
                    "（保持与导入 Cookie 时一致的网络出口），"
                    "然后到号池管理点「已完成验证」恢复该账号。"
                )
            raise HTTPException(
                403,
                detail={
                    "message": message,
                    "type": "account_verification_required",
                    "verification_kind": "captcha" if captcha else "account",
                    "verification_url": "https://aistudio.google.com/",
                    "account_id": failed_id,
                },
            ) from exc
        raise HTTPException(
            403, detail={"message": str(exc), "type": "auth_error"}
        ) from exc

    if isinstance(exc, AuthError):
        logger.warning("账号权限被拒绝 (HTTP 403): %s", exc)
        _record_request_rotator_event(
            "auth_error", model=target_model, request_ctx=request_ctx
        )

        raise HTTPException(
            403, detail={"message": str(exc), "type": "auth_error"}
        ) from exc

    if isinstance(exc, UsageLimitExceeded):
        upstream_detail = clean_upstream_error_message(str(exc))
        quota_info = getattr(exc, "quota_info", None)
        if quota_info is None:
            quota_info = parse_quota_error_info(
                upstream_detail, getattr(exc, "raw_body", "") or str(exc)
            )
        daily_flag = bool(
            quota_info.is_daily or is_daily_quota_message(upstream_detail)
        )
        zero_quota = is_zero_quota_limit_error(exc)
        runtime_state.record(target_model, "rate_limited")
        if (
            zero_quota
            and runtime_state.rotator is not None
            and failed_id
            and _is_request_generation_current(request_ctx)
        ):
            runtime_state.rotator.record_model_unsupported(
                failed_id,
                target_model,
                reason="上游返回该账号在此模型上的配额上限为 0 (limit=0)",
            )
        _record_request_rotator_event(
            "rate_limited",
            model=target_model,
            request_ctx=request_ctx,
            daily=daily_flag,
            quota_info=quota_info,
        )
        logger.warning(
            "账号触发 429 限流 [%s]: model=%s, retry_after=%s, detail=%s",
            quota_info.badge_label,
            target_model,
            f"{int(quota_info.retry_after_seconds)}s"
            if quota_info.retry_after_seconds is not None
            else "-",
            upstream_detail,
        )
        if not has_yielded_data and await try_switch_account(
            model=target_model,
            failed_account_id=failed_id,
            expected_cookie_id=request_ctx.cookie_id if request_ctx else None,
        ):
            shown_failover = (
                failover_attempt if failover_attempt is not None else attempt
            ) + 1
            logger.warning(
                "触发 429 限流 [%s]，切换账号重试 (%d/%d): model=%s",
                quota_info.badge_label,
                shown_failover,
                MAX_RETRIES,
                target_model,
            )
            return True
        cooldown_remaining = active_account_cooldown_remaining(failed_id, target_model)
        is_daily_quota = (
            daily_flag or cooldown_remaining > SHORT_RATE_LIMIT_COOLDOWN_SECONDS
        )
        if is_daily_quota:
            retry_note = (
                f" (~{int(cooldown_remaining)}s remaining)"
                if cooldown_remaining > 0
                else " Quota resets at 00:00 PST."
            )
            message = (
                f"All accounts reached daily quota [{quota_info.badge_label}] "
                f"for model '{target_model}'.{retry_note}"
            )
        else:
            retry_hint = (
                f"retry after ~{int(cooldown_remaining)}s"
                if cooldown_remaining > 0
                else "retry shortly"
            )
            message = (
                f"Rate limit exceeded [{quota_info.badge_label}] (HTTP 429, {retry_hint}): "
                f"{upstream_detail or 'upstream quota exhausted'}"
            )
        logger.warning(
            "模型 %s 所有账号均在冷却中 [%s] (cooldown_remaining=%ds, daily_quota=%s)",
            target_model,
            quota_info.badge_label,
            int(cooldown_remaining),
            is_daily_quota,
        )
        raise HTTPException(
            429,
            detail={
                "message": message,
                "type": "rate_limit_exceeded",
                "limit_badge": quota_info.badge_label,
                "limit_dimension": quota_info.dimension,
                "limit_unit": quota_info.unit,
            },
        ) from exc

    if (
        isinstance(exc, RequestError)
        and exc.status == 503
        and (
            is_quota_counting_503_payload(clean_upstream_error_message(str(exc)))
            or is_quota_counting_503_payload(str(exc))
        )
    ):
        clean_msg = clean_upstream_error_message(str(exc))
        message_with_hint = (
            f"{clean_msg} [{QUOTA_COUNTING_503_HINT}]"
            if clean_msg
            else QUOTA_COUNTING_503_HINT
        )
        runtime_state.record(target_model, "errors")
        _record_request_rotator_event(
            "error", model=target_model, request_ctx=request_ctx
        )
        logger.warning(
            "触发计入额度的 503 高负载错误，已禁止重试并立即报错: model=%s, account=%s, message=%s",
            target_model,
            failed_id or "unknown",
            clean_msg,
        )
        raise HTTPException(
            503,
            detail={"message": message_with_hint, "type": "upstream_overload"},
        ) from exc

    budget_attempts = _effective_ordinary_max_attempts()
    max_ordinary_retries = max(0, budget_attempts - 1)

    if (
        isinstance(exc, RequestError)
        and exc.status == 204
        and attempt < max_ordinary_retries
        and not has_yielded_data
    ):
        logger.warning("收到上游 204 空响应，立即重试")
        return True

    # 针对 Google 上游偶发且完全随机的 RPC 路由 404 (Ambiguous request for service '' and method '/GenerativeService.*')：
    # 此报错为上游端点偶发抖动，在未产生输出时当场立即重试（严禁切号以防浪费配额，其他 404 严格按原样报错抛出）
    if (
        is_transient_rpc_error(exc)
        and not has_yielded_data
        and attempt < max_ordinary_retries
    ):
        logger.warning(
            "上游 404 路由抖动，立即重试 (%d/%d): %s",
            attempt + 1,
            budget_attempts,
            clean_upstream_error_message(str(exc)),
        )
        return True
    if is_network_class_error(exc):
        from aistudio_api.application.account_rotator import get_network_policy

        policy = get_network_policy()
        try:
            same_retries = max(0, int(str(policy.get("same_account_retries", 2))))
        except (TypeError, ValueError):
            same_retries = 2
        same_retries = min(same_retries, max_ordinary_retries)
        try:
            backoff = max(0.0, float(str(policy.get("retry_backoff_seconds", 0.8))))
        except (TypeError, ValueError):
            backoff = 0.8

        # 第一阶：网络抖动先原地退避重试，不切号、不烧额度
        if not has_yielded_data and attempt < same_retries:
            delay = backoff * (2**attempt)
            _record_request_rotator_event(
                "network", model=target_model, request_ctx=request_ctx
            )
            logger.warning(
                "网络类异常，同账号退避重试 %.1fs (%d/%d): model=%s, %s",
                delay,
                attempt + 1,
                same_retries,
                target_model,
                clean_upstream_error_message(str(exc)) or exc,
            )
            if delay > 0:
                await asyncio.sleep(delay)
            return True

        # 第二阶：仍是网络类失败，轮询到下一个账号（只记网络故障分，不动模型额度）
        _record_request_rotator_event(
            "network", model=target_model, request_ctx=request_ctx
        )
        if not has_yielded_data and attempt < max_ordinary_retries:
            logger.warning(
                "网络类异常连续失败，轮询切换账号 (%d/%d): model=%s, %s",
                attempt + 1,
                budget_attempts,
                target_model,
                exc,
            )
            if await try_switch_account(
                model=target_model,
                failed_account_id=failed_id,
                expected_cookie_id=request_ctx.cookie_id if request_ctx else None,
            ):
                return True

        # 到这里说明网络类故障已耗尽预算：不再写 requests/errors 计数，
        # 避免"网络抖动"被算成模型额度消耗（额度口径只认真正的上游调用）。
        status_code, message, _ = classify_gemini_error_payload(exc)
        if status_code < 500:
            status_code = 502
        logger.warning("上游网络类故障（未消耗模型额度）: %s", exc)
        raise HTTPException(
            status_code, detail={"message": message, "type": "upstream_error"}
        ) from exc
    if isinstance(exc, RequestError):
        clean_msg = clean_upstream_error_message(str(exc))
        status_code = exc.status if exc.status > 0 else 500
        error_type = (
            "bad_request"
            if status_code == 400
            else "not_found"
            if status_code == 404
            else "upstream_error"
        )
        logger.warning(
            "上游返回请求错误: status=%d, message=%s", status_code, clean_msg
        )
        raise HTTPException(
            status_code, detail={"message": clean_msg, "type": error_type}
        ) from exc

    if isinstance(exc, AistudioError):
        runtime_state.record(target_model, "errors")
        _record_request_rotator_event(
            "error", model=target_model, request_ctx=request_ctx
        )
        logger.warning("服务端处理异常: %s", exc)
        raise HTTPException(
            500, detail={"message": str(exc), "type": "server_error"}
        ) from exc

    runtime_state.record(target_model, "errors")
    _record_request_rotator_event("error", model=target_model, request_ctx=request_ctx)
    logger.error("请求处理发生未捕获异常: %s", exc)
    logger.debug("异常堆栈详情:", exc_info=True)
    raise HTTPException(
        500, detail={"message": str(exc), "type": "server_error"}
    ) from exc


_THINKING_DOWNGRADE_PREFS: dict[str, tuple[str, ...]] = {
    "xhigh": ("high", "medium", "low"),
    "minimal": ("low", "medium", "high"),
    "low": ("minimal", "medium", "high"),
    "medium": ("high", "low", "minimal"),
    "high": ("medium", "low", "minimal"),
}


def _extract_requested_thinking_level_name(
    req: GeminiGenerateContentRequest,
) -> tuple[str | None, str]:
    """提取当前请求指定的思考档位小写名及来源 ('thinkingConfig' | 'reasoningEffort' | '')。"""
    gen_cfg = getattr(req, "generationConfig", None)
    tc = getattr(gen_cfg, "thinkingConfig", None) if gen_cfg is not None else None
    if isinstance(tc, dict):
        raw = (
            str(
                tc.get("thinkingLevel")
                or tc.get("thinking_level")
                or tc.get("level")
                or ""
            )
            .strip()
            .upper()
        )
        if raw in ("XHIGH", "EXTRA_HIGH", "EXTRA HIGH", "EXTRA-HIGH", "5", "6"):
            return "xhigh", "thinkingConfig"
        if raw in ("MINIMAL", "4"):
            return "minimal", "thinkingConfig"
        if raw in ("LOW", "1"):
            return "low", "thinkingConfig"
        if raw in ("MEDIUM", "2"):
            return "medium", "thinkingConfig"
        if raw in ("HIGH", "3"):
            return "high", "thinkingConfig"
    eff = (
        str(
            (getattr(gen_cfg, "reasoningEffort", None) if gen_cfg is not None else None)
            or getattr(req, "reasoningEffort", None)
            or ""
        )
        .strip()
        .upper()
    )
    if eff in ("XHIGH", "EXTRA_HIGH", "EXTRA HIGH", "EXTRA-HIGH"):
        return "xhigh", "reasoningEffort"
    if eff in ("MINIMAL", "LOW", "MEDIUM", "HIGH"):
        return eff.lower(), "reasoningEffort"
    return None, ""


def _downgrade_unsupported_thinking_level(
    req: GeminiGenerateContentRequest,
    exc: Exception,
    *,
    model_id: str | None = None,
    tried_levels: set[str] | None = None,
) -> tuple[GeminiGenerateContentRequest, str, str] | None:
    """若上游 400 拒绝某思考档位，被动记录该档位不支持并自动调整到最近可用档位重试一次（零额外探活）。"""
    if not isinstance(exc, RequestError):
        return None
    msg = str(exc).lower()
    if "not supported" not in msg and "unsupported" not in msg:
        return None

    active_level, source = _extract_requested_thinking_level_name(req)
    if not active_level:
        return None

    level_tokens = (
        ("xhigh", "extra_high", "extra-high")
        if active_level == "xhigh"
        else (active_level,)
    )
    if "thinking" not in msg and not any(tok in msg for tok in level_tokens):
        return None
    if (
        "thinking" in msg
        and "level" not in msg
        and not any(tok in msg for tok in level_tokens)
    ):
        return None
    if tried_levels is not None and active_level in tried_levels:
        return None
    if tried_levels is not None:
        tried_levels.add(active_level)

    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    if model_id:
        model_discovery.record_unsupported_thinking_level(model_id, active_level)
        supported, default_lvl, _ = model_discovery.get_supported_thinking_levels(
            model_id
        )
    else:
        supported, default_lvl = ["low", "medium", "high"], "high"

    fallback_level: str | None = None
    for cand in _THINKING_DOWNGRADE_PREFS.get(active_level, ("high", "medium", "low")):
        if (
            cand != active_level
            and (not supported or cand in supported)
            and (tried_levels is None or cand not in tried_levels)
        ):
            fallback_level = cand
            break
    if (
        fallback_level is None
        and default_lvl
        and default_lvl != active_level
        and (tried_levels is None or default_lvl not in tried_levels)
    ):
        fallback_level = default_lvl

    gen_cfg = getattr(req, "generationConfig", None)
    if gen_cfg is None:
        return None

    if source == "thinkingConfig":
        tc = getattr(gen_cfg, "thinkingConfig", None)
        if not isinstance(tc, dict):
            return None
        if fallback_level:
            next_tc = dict(tc)
            next_tc["thinkingLevel"] = fallback_level.upper()
            next_tc.pop("thinking_level", None)
            next_tc.pop("level", None)
            next_cfg = gen_cfg.model_copy(update={"thinkingConfig": next_tc})
            return (
                req.model_copy(update={"generationConfig": next_cfg}),
                active_level,
                fallback_level,
            )
        next_cfg = gen_cfg.model_copy(
            update={"thinkingConfig": None, "reasoningEffort": None}
        )
        return (
            req.model_copy(
                update={"generationConfig": next_cfg, "reasoningEffort": None}
            ),
            active_level,
            "auto",
        )

    if fallback_level:
        next_cfg = gen_cfg.model_copy(
            update={"reasoningEffort": fallback_level.upper()}
        )
        return (
            req.model_copy(
                update={
                    "generationConfig": next_cfg,
                    "reasoningEffort": fallback_level.upper(),
                }
            ),
            active_level,
            fallback_level,
        )
    next_cfg = gen_cfg.model_copy(update={"reasoningEffort": None})
    return (
        req.model_copy(update={"generationConfig": next_cfg, "reasoningEffort": None}),
        active_level,
        "auto",
    )


def _downgrade_extra_high_if_unsupported(
    req: GeminiGenerateContentRequest, exc: Exception
) -> GeminiGenerateContentRequest | None:
    """兼容包装：若上游拒绝 XHIGH / EXTRA_HIGH 思考档位，则自动降级到 HIGH。"""
    res = _downgrade_unsupported_thinking_level(req, exc)
    return res[0] if res is not None else None


def _drop_max_output_tokens_if_unsupported(
    req: GeminiGenerateContentRequest, exc: Exception
) -> GeminiGenerateContentRequest | None:
    """若上游返回 400 提示当前模型不支持 max_output_tokens，则自动去掉该参数重试一次。"""
    if not isinstance(exc, RequestError):
        return None
    msg = str(exc).lower()
    if (
        "max_output_tokens" not in msg and "maxoutputtokens" not in msg
    ) or "not supported" not in msg:
        return None
    gen_cfg = getattr(req, "generationConfig", None)
    if gen_cfg is None or getattr(gen_cfg, "maxOutputTokens", None) is None:
        return None
    next_cfg = gen_cfg.model_copy(update={"maxOutputTokens": None})
    return req.model_copy(update={"generationConfig": next_cfg})


def _is_pinned_ctx_usable(pinned_ctx: SessionContext | None, model: str | None) -> bool:
    """校验 403 同号重试锁定的会话是否仍然启用、未过期且未触发人工验证。"""
    if pinned_ctx is None:
        return False
    acc_meta, acc_id = _request_account(pinned_ctx)
    if acc_meta is not None:
        if not acc_meta.enabled or bool(getattr(acc_meta, "needs_verification", False)):
            return False
        if not _is_request_generation_current(pinned_ctx):
            return False
    return not (
        acc_id
        and runtime_state.rotator is not None
        and not runtime_state.rotator.is_account_available(acc_id, model=model)
    )


def _reset_auth_manager_after_retry(
    auth_manager: Auth403RetryManager,
    exc: Exception,
    prev_account_id: str | None,
) -> None:
    """重试前清理已签名缓存；仅在确实发生跨账号切换时归零单账号 403 计数，避免同账号网络退避重置 403 阶梯。"""
    account_svc = runtime_state.account_service
    curr_acc = account_svc.get_active_account() if account_svc is not None else None
    curr_account_id = curr_acc.id if curr_acc is not None else None
    switched_account = (
        curr_account_id is not None and curr_account_id != prev_account_id
    ) or isinstance(
        exc,
        (
            UsageLimitExceeded,
            ModelUnavailableForAccountError,
            AccountVerificationRequiredError,
            AccountRestrictedError,
        ),
    )
    if switched_account:
        auth_manager.reset_for_new_account()
    else:
        auth_manager.current_prepared = None
        auth_manager.pinned_ctx = None


async def _do_generate_content(
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient,
) -> GeminiGenerateContentResponse:
    from aistudio_api.infrastructure.utils import activity_log
    from aistudio_api.infrastructure.utils.attempt_context import (
        current_attempt_account,
    )

    last_error: Exception | None = None
    auth_manager = Auth403RetryManager()
    budget_attempts = _effective_ordinary_max_attempts()
    total_attempts = (
        budget_attempts
        + AUTH_403_MAX_RETRIES * (auth_manager.max_403_failovers + 1)
        + MAX_RETRIES
    )
    ordinary_attempt = 0
    failover_attempts = 0
    tried_thinking_downgrades: set[str] = set()

    for attempt in range(total_attempts):
        if ordinary_attempt >= budget_attempts:
            break
        try:
            ensured_ctx = await ensure_active_account(attempt, model=model_path)
        except HTTPException:
            # 池级无可用账号等业务拒绝直接透传，保持原有语义
            raise
        except Exception as bind_exc:
            # 账号绑定/凭据解析/签名进程启动失败：同样归入网络类故障，不消耗模型额度
            last_error = bind_exc
            bind_ctx = _request_context_snapshot(client)
            _, prev_bind_id = _request_account(bind_ctx)
            if await handle_attempt_exception(
                bind_exc,
                attempt=ordinary_attempt,
                model_path=model_path,
                normalized_model=None,
                request_ctx=bind_ctx,
                failover_attempt=failover_attempts,
            ):
                if isinstance(
                    bind_exc,
                    (
                        UsageLimitExceeded,
                        ModelUnavailableForAccountError,
                        AccountVerificationRequiredError,
                        AccountRestrictedError,
                        SessionExpiredError,
                        StaleSessionError,
                        AuthError,
                    ),
                ):
                    failover_attempts += 1
                    if failover_attempts >= MAX_RETRIES:
                        break
                else:
                    ordinary_attempt += 1
                if isinstance(bind_exc, SessionExpiredError):
                    auth_manager.force_recreate_signer = True
                _reset_auth_manager_after_retry(auth_manager, bind_exc, prev_bind_id)
                continue
            raise
        if auth_manager.pinned_ctx is not None and not _is_pinned_ctx_usable(
            auth_manager.pinned_ctx, model_path
        ):
            auth_manager.pinned_ctx = None
            auth_manager.current_prepared = None
        effective_ctx = auth_manager.pinned_ctx or (
            ensured_ctx
            if isinstance(ensured_ctx, SessionContext)
            else _request_context_snapshot(client)
        )
        normalized = None
        request_ctx: SessionContext = effective_ctx
        try:
            normalized = normalize_gemini_request(req, model_path)
            activity_log.update_current_thinking(
                _describe_thinking_level(req, normalized=normalized)
            )
            logger.info(
                "非流式请求: model=%s, 轮数=%d, 尝试=%d/%d",
                normalized.model,
                len(req.contents),
                attempt + 1,
                total_attempts,
            )
            force_recreate = auth_manager.force_recreate_signer
            auth_manager.force_recreate_signer = False
            reused_cached_prepared = (
                auth_manager.current_prepared is not None
                and not force_recreate
                and _is_prepared_binding_current(auth_manager.current_prepared)
            )
            t_sign_start = time.perf_counter()
            prepared = await _prepare_content_request(
                client,
                normalized,
                auth_manager.current_prepared,
                force_recreate_signer=force_recreate,
                ctx=effective_ctx,
            )
            sign_elapsed_ms = (time.perf_counter() - t_sign_start) * 1000.0
            sign_pool_state = (
                "cached"
                if reused_cached_prepared
                else str(
                    getattr(
                        getattr(getattr(client, "session", None), "_signer", None),
                        "last_pool_state",
                        "",
                    )
                    or ""
                )
                or None
            )
            request_ctx = prepared.ctx or effective_ctx
            auth_manager.current_prepared = prepared
            _acc_meta, _acc_id = _request_account(request_ctx)
            _curr_acc = current_attempt_account() or {}
            _bound_id = _acc_id or _curr_acc.get("account_id")
            _same_acc = bool(_acc_id and _acc_id == _curr_acc.get("account_id"))
            _bound_email = (
                getattr(_acc_meta, "email", None)
                if _acc_meta is not None
                else (
                    _curr_acc.get("account_email") if _same_acc or not _acc_id else None
                )
            )
            _bound_auth_user = (
                getattr(_acc_meta, "auth_user", None)
                if _acc_meta is not None
                else (_curr_acc.get("auth_user") if _same_acc or not _acc_id else None)
            )
            set_attempt_account(
                account_id=_bound_id,
                auth_user=_bound_auth_user,
                email=_bound_email,
                model=normalized.model,
            )
            activity_log.mark_account(
                account_id=_bound_id,
                account_email=_bound_email,
                auth_user=_bound_auth_user,
                attempt=attempt + 1,
            )
            activity_log.mark_upstream_start(
                model=normalized.model,
                attempt=attempt + 1,
                sign_ms=sign_elapsed_ms,
                sign_pool_state=sign_pool_state,
            )
            output = await client.generate_content(
                model=normalized.model, prepared=prepared
            )
            activity_log.mark_first_token(detail="上游返回完整响应", kind="complete")
            auth_manager.current_prepared = None

            final_fr = to_gemini_finish_reason(
                output.candidates[0].finish_reason if output.candidates else None
            )
            if final_fr.upper() in _CLIENT_SUPPRESSED_FINISH_REASONS:
                logger.warning(
                    "上游以 %s 结束（非流式），客户端侧收敛为 STOP", final_fr
                )
                final_fr = "STOP"
            _record_request_rotator_event(
                "success",
                model=normalized.model,
                request_ctx=request_ctx,
                usage=output.usage,
            )
            runtime_state.record(
                normalized.model,
                "success",
                usage=output.usage,
                finish_reason=final_fr,
            )
            pt = output.usage.get("prompt_tokens") if output.usage else 0
            ct = output.usage.get("completion_tokens") if output.usage else 0
            logger.info(
                "非流式完成: model=%s, finish=%s, in=%s, out=%s",
                normalized.model,
                final_fr,
                pt,
                ct,
            )
            cand = output.candidates[0] if output.candidates else None
            return GeminiGenerateContentResponse(
                candidates=[
                    GeminiCandidateResponse(
                        content=GeminiContentResponse(
                            parts=to_gemini_parts(
                                output.text,
                                function_calls=output.function_calls,
                                function_responses=output.function_responses,
                                thinking=output.thinking,
                                images=output.images,
                                reasoning_images=output.reasoning_images,
                                thinking_signature=cand.thinking_signature
                                if cand
                                else "",
                                text_signature=cand.text_signature if cand else "",
                                standalone_signature=(
                                    cand.standalone_signature if cand else ""
                                ),
                            ),
                        ),
                        finishReason=final_fr,
                        index=0,
                    )
                ],
                usageMetadata=to_gemini_usage_metadata(output.usage),
                modelVersion=normalized.model,
                responseId=output.response_id or None,
            )
        except Exception as exc:
            last_error = exc
            downgraded = _downgrade_unsupported_thinking_level(
                req,
                exc,
                model_id=model_path,
                tried_levels=tried_thinking_downgrades,
            )
            if downgraded is not None:
                req, rej_lvl, fb_lvl = downgraded
                logger.info(
                    "模型 %s 上游暂不支持 %s 思考档位，已被动记录并自动调整为 %s 重试",
                    model_path,
                    rej_lvl.upper(),
                    fb_lvl.upper(),
                )
                activity_log.update_current_thinking(fb_lvl)
                auth_manager.current_prepared = None
                continue
            stripped_max = _drop_max_output_tokens_if_unsupported(req, exc)
            if stripped_max is not None:
                logger.info(
                    "模型 %s 上游不支持 max_output_tokens，已自动移除该参数重试",
                    model_path,
                )
                req = stripped_max
                auth_manager.current_prepared = None
                continue
            if isinstance(exc, AuthError) and not isinstance(
                exc,
                (
                    SessionExpiredError,
                    AccountVerificationRequiredError,
                    AccountRestrictedError,
                ),
            ):
                target_m = normalized.model if normalized else model_path
                if await auth_manager.handle_403(
                    exc, model=target_m, client=client, request_ctx=request_ctx
                ):
                    continue
                raise
            _, prev_req_id = _request_account(request_ctx)
            if await handle_attempt_exception(
                exc,
                attempt=ordinary_attempt,
                model_path=model_path,
                normalized_model=normalized.model if normalized else None,
                request_ctx=request_ctx,
                failover_attempt=failover_attempts,
            ):
                # 403 与 429/账号故障切换单独计数，不占用普通失败重试预算。
                if isinstance(
                    exc,
                    (
                        UsageLimitExceeded,
                        ModelUnavailableForAccountError,
                        AccountVerificationRequiredError,
                        AccountRestrictedError,
                        SessionExpiredError,
                        StaleSessionError,
                        AuthError,
                    ),
                ):
                    failover_attempts += 1
                    if failover_attempts >= MAX_RETRIES:
                        break
                else:
                    ordinary_attempt += 1
                if isinstance(exc, SessionExpiredError):
                    auth_manager.force_recreate_signer = True
                _reset_auth_manager_after_retry(auth_manager, exc, prev_req_id)
                continue
            raise

    # 耗尽预算时保留最后一次故障类型，不能统一伪装成配额耗尽。
    error = last_error or TransportError("Request retry budget exhausted.")
    status_code, message, _ = classify_gemini_error_payload(error)
    raise HTTPException(status_code, detail={"message": message}) from error


async def _close_generation_task(
    task: asyncio.Task[GeminiGenerateContentResponse],
) -> None:
    # 响应结束时等待后台任务释放资源，任何清理错误都不能覆盖原响应错误。
    with CancelScope(shield=True):
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class _RequestStreamingResponse(StreamingResponse):
    """在真实 ASGI 生命周期结束时关闭迭代器和非流式生成任务。"""

    def __init__(
        self,
        content: AsyncGenerator[str | bytes, None],
        *,
        media_type: str,
        generation_task: asyncio.Task[GeminiGenerateContentResponse] | None = None,
    ) -> None:
        super().__init__(
            content,
            media_type=media_type,
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        self._iterator = content
        self._generation_task = generation_task

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # 首响应头就断开时，尚未启动的 body iterator 不会执行自身 finally。
            with CancelScope(shield=True):
                try:
                    await self._iterator.aclose()
                finally:
                    if self._generation_task is not None:
                        await _close_generation_task(self._generation_task)


async def handle_gemini_generate_content(
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient,
    *,
    stream: bool,
    flags: EnhancementFlags | None = None,
    allow_keepalive: bool = True,
    record_error_log: bool = True,
):
    effective_flags = flags if flags is not None else resolve_flags(model_id=model_path)
    # 兜底：请求一进来就把「当前活跃账号」写入报错上下文，流式首轮失败也能归因到号
    from aistudio_api.infrastructure.utils.attempt_context import set_attempt_account

    _entry_acc = (
        runtime_state.account_service.get_active_account()
        if runtime_state.account_service is not None
        else None
    )
    set_attempt_account(
        account_id=_entry_acc.id if _entry_acc else None,
        email=_entry_acc.email if _entry_acc else None,
        auth_user=_entry_acc.auth_user if _entry_acc else None,
        model=effective_flags.model_hint or model_path,
    )
    resolved_path = await resolve_model_path(
        effective_flags.model_hint or model_path, client
    )
    req = apply_flags_to_request(req, effective_flags, model_id=resolved_path)  # type: ignore[assignment]
    if stream:
        # 抗截断 / 假流式同源：上游一次取回完整响应，网关再切片成 SSE 合成流。
        # ``-流式`` 显式要求真流式直通（force_stream），优先级最高。
        if not effective_flags.force_stream and (
            effective_flags.fake_stream
            or (
                effective_flags.anti_truncation
                and effective_flags.explicit_anti_truncation
            )
        ):
            return _build_gemini_fake_stream(
                client=client,
                req=req,
                model_path=resolved_path,
                flags=effective_flags,
                record_error_log=record_error_log,
            )
        return _build_gemini_streaming_response(
            client=client,
            req=req,
            model_path=resolved_path,
            flags=effective_flags,
            record_error_log=record_error_log,
        )
    if not allow_keepalive:
        return await generate_complete(resolved_path, req, client, effective_flags)
    from aistudio_api.infrastructure.utils.attempt_context import create_tracked_task

    # 启动非流式生成任务并提供防 524 代理超时的保活机制 (NONSTREAM_KEEPALIVE)
    gen_task = create_tracked_task(
        generate_complete(resolved_path, req, client, effective_flags)
    )
    try:
        # 前 10 秒直接等待结果；绝大多数请求在此期间返回标准对象
        return await asyncio.wait_for(asyncio.shield(gen_task), timeout=10.0)
    except asyncio.CancelledError:
        # shield 不能让已断开的客户端留下后台生成任务。
        await _close_generation_task(gen_task)
        raise
    except TimeoutError as exc:
        if gen_task.done():
            sync_attempt_account_from_task(gen_task)
            code, msg, status_str = classify_gemini_error_payload(exc)
            raise HTTPException(
                status_code=code,
                detail={"message": msg, "type": status_str},
            ) from exc
        logger.info(
            "非流式请求耗时超过 10s，激活 HTTP 换行保活流: model=%s", model_path
        )

        async def keepalive_stream():
            try:
                yield b"\n"
                while not gen_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(gen_task), timeout=10.0)
                        break
                    except TimeoutError:
                        yield b"\n"
                res = await gen_task
                yield res.model_dump_json(by_alias=True, exclude_none=True).encode(
                    "utf-8"
                )
            except Exception as exc:
                from aistudio_api.infrastructure.utils.error_log import record_error

                sync_attempt_account_from_task(gen_task)
                code, msg, status_str = classify_gemini_error_payload(exc)
                err_rec = record_error(
                    path=f"/v1beta/{model_path}:generateContent",
                    method="POST",
                    status=code,
                    message=msg,
                    code=status_str,
                    model=model_path,
                    detail=getattr(exc, "detail", None),
                    exc=exc,
                    source="gemini_keepalive",
                )
                err_payload = {
                    "error": {
                        "code": code,
                        "message": msg,
                        "status": status_str,
                        "error_id": err_rec["id"],
                    }
                }
                yield json.dumps(err_payload, ensure_ascii=False).encode("utf-8")
            finally:
                await _close_generation_task(gen_task)

        return _RequestStreamingResponse(
            keepalive_stream(),
            media_type="application/json",
            generation_task=gen_task,
        )


def format_sse_event(
    event_type: str,
    text: object,
    *,
    model_version: str | None = None,
    response_id: str | None = None,
    thought_signature: str | None = None,
) -> str | None:
    """Format a single Gemini streaming event into SSE chunk string."""
    if not text:
        return None

    parts: list[dict[str, object]] = []
    if event_type == "body":
        p: dict[str, object] = {"text": str(text)}
        if thought_signature:
            p["thoughtSignature"] = thought_signature
        parts.append(p)
    elif event_type == "thinking":
        p = {"text": str(text), "thought": True}
        if thought_signature:
            p["thoughtSignature"] = thought_signature
        parts.append(p)
    elif event_type == "tool_calls":
        fc_list = text if isinstance(text, list) else []
        parts = [
            part.model_dump(mode="json", exclude_none=True)
            for part in to_gemini_parts("", function_calls=fc_list)
        ]
    elif event_type == "images":
        img_list = text if isinstance(text, list) else []
        parts = [
            part.model_dump(mode="json", exclude_none=True)
            for part in to_gemini_parts("", images=img_list)
        ]
    elif event_type == "reasoning_images":
        r_img_list = text if isinstance(text, list) else []
        parts = [
            part.model_dump(mode="json", exclude_none=True)
            for part in to_gemini_parts("", reasoning_images=r_img_list)
        ]
    elif event_type == "thought_signature":
        parts = [{"thoughtSignature": str(text)}]
    else:
        return None

    if (
        thought_signature
        and parts
        and event_type in ("tool_calls", "images", "reasoning_images")
    ):
        existing_signature = parts[0].get("thoughtSignature")
        if not existing_signature:
            parts[0]["thoughtSignature"] = thought_signature
        elif existing_signature != thought_signature:
            # 独立签名不能覆盖工具或图片自己的签名，按原顺序保留独立 Part。
            parts.insert(0, {"thoughtSignature": thought_signature})
    payload: dict[str, object] = {
        "candidates": [{"content": {"role": "model", "parts": parts}, "index": 0}]
    }
    if model_version:
        payload["modelVersion"] = model_version
    if response_id:
        payload["responseId"] = response_id
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def format_sse_usage(
    final_usage: dict[str, object] | None,
    *,
    finish_reason: str = "STOP",
    model_version: str | None = None,
    response_id: str | None = None,
) -> str:
    """Format final completion usage metadata into SSE chunk string."""
    effective_usage = final_usage or {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }
    usage_dict = to_gemini_usage_metadata(effective_usage).model_dump(
        mode="json", exclude_none=True
    )
    payload: dict[str, object] = {
        "candidates": [
            {
                "content": {"role": "model", "parts": []},
                "finishReason": finish_reason,
                "index": 0,
            }
        ],
        "usageMetadata": usage_dict,
    }
    if model_version:
        payload["modelVersion"] = model_version
    if response_id:
        payload["responseId"] = response_id
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def format_sse_error(exc: Exception) -> str:
    """Format exception into standard Gemini SSE error chunk."""
    code, msg, status_str = classify_gemini_error_payload(exc)
    return (
        "data: "
        + json.dumps(
            {
                "error": {
                    "code": code,
                    "message": msg,
                    "status": status_str,
                }
            },
            ensure_ascii=False,
        )
        + "\n\n"
    )


_GEMINI_FAKE_STREAM_KEEPALIVE_SECONDS = 5.0


def _build_gemini_fake_stream(
    *,
    client: AIStudioClient,
    req: GeminiGenerateContentRequest,
    model_path: str,
    flags: EnhancementFlags,
    record_error_log: bool = True,
) -> StreamingResponse:
    """Gemini 原生协议的「假流式」：非流式取全量，再切块按 SSE 推出去。"""
    from aistudio_api.application.enhancements import (
        sleep_seconds_for_chunk,
        split_text_for_stream,
    )
    from aistudio_api.infrastructure.utils import activity_log as _act_log_mod

    _fake_req_meta = _act_log_mod.current_request_context()
    _fake_protocol_snap = _act_log_mod.current_protocol()

    async def stream_fake():
        from aistudio_api.infrastructure.utils import activity_log
        from aistudio_api.infrastructure.utils.attempt_context import (
            current_attempt_account,
            sync_attempt_account_from_task,
        )

        _fake_acc = current_attempt_account() or {}
        _fake_id = activity_log.begin(
            model=model_path,
            mode=(
                "抗截断"
                if (
                    flags.anti_truncation
                    and flags.explicit_anti_truncation
                    and not flags.fake_stream
                )
                else "假流式"
            ),
            protocol=_fake_req_meta.get("protocol") or _fake_protocol_snap,
            thinking=_describe_thinking_level(req, flags=flags),
            stream=True,
            message_count=len(req.contents),
            requested_model=_fake_req_meta.get("requested_model"),
            path=_fake_req_meta.get("path"),
            client_ip=_fake_req_meta.get("client_ip"),
            api_key_label=_fake_req_meta.get("api_key_label"),
            received_at=_fake_req_meta.get("received_at"),
            account_id=_fake_acc.get("account_id"),
            account_email=_fake_acc.get("account_email"),
            auth_user=_fake_acc.get("auth_user"),
        )
        activity_finished = False
        gen_task: asyncio.Task[GeminiGenerateContentResponse] | None = None
        try:
            from aistudio_api.infrastructure.utils.attempt_context import (
                create_tracked_task,
            )

            gen_task = create_tracked_task(
                generate_complete(model_path, req, client, flags, track_activity=False)
            )
            keepalive_chunk = (
                "data: "
                + json.dumps(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [{"text": ""}],
                                },
                                "index": 0,
                            }
                        ],
                        "modelVersion": model_path,
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )
            keepalive_interval = max(0.01, float(_GEMINI_FAKE_STREAM_KEEPALIVE_SECONDS))
            while not gen_task.done():
                done, _ = await asyncio.wait({gen_task}, timeout=keepalive_interval)
                if not done:
                    yield keepalive_chunk
            resp = await gen_task
            target_model = resp.modelVersion or model_path
            response_id = resp.responseId
            delay = sleep_seconds_for_chunk(flags)
            # 先按原顺序保留思考链（thought=True）与推理图片，避免假流式丢掉思维过程
            for candidate in resp.candidates:
                for part in candidate.content.parts:
                    if getattr(part, "thought", False):
                        if part.text:
                            t_chunk = format_sse_event(
                                "thinking",
                                part.text,
                                model_version=target_model,
                                response_id=response_id,
                                thought_signature=part.thoughtSignature,
                            )
                            if t_chunk:
                                yield t_chunk
                        elif part.inlineData is not None:
                            payload_img = {
                                "candidates": [
                                    {
                                        "content": {
                                            "role": "model",
                                            "parts": [
                                                part.model_dump(
                                                    mode="json", exclude_none=True
                                                )
                                            ],
                                        },
                                        "index": 0,
                                    }
                                ],
                                "modelVersion": target_model,
                            }
                            if response_id:
                                payload_img["responseId"] = response_id
                            yield (
                                "data: "
                                + json.dumps(payload_img, ensure_ascii=False)
                                + "\n\n"
                            )
            text_sig: str | None = None
            for candidate in resp.candidates:
                for part in candidate.content.parts:
                    if part.text and not part.thought and part.thoughtSignature:
                        text_sig = part.thoughtSignature
                        break
                if text_sig:
                    break
            text = response_text(resp)
            pieces = (
                ([text] if text else [])
                if (delay <= 0 or flags.chunk_chars <= 0)
                else split_text_for_stream(text, flags.chunk_chars)
            )
            for idx, piece in enumerate(pieces):
                chunk = format_sse_event(
                    "body",
                    piece,
                    model_version=target_model,
                    response_id=response_id,
                    thought_signature=text_sig if idx == 0 else None,
                )
                if chunk:
                    yield chunk
                if delay > 0:
                    await asyncio.sleep(delay)
            # 工具调用 / 图片 / 独立签名等非正文部件一次性补发
            for candidate in resp.candidates:
                extra = [
                    part
                    for part in candidate.content.parts
                    if not getattr(part, "thought", False)
                    and (
                        part.functionCall is not None
                        or part.inlineData is not None
                        or (part.thoughtSignature is not None and not part.text)
                    )
                ]
                if extra:
                    payload = {
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        part.model_dump(mode="json", exclude_none=True)
                                        for part in extra
                                    ],
                                },
                                "index": 0,
                            }
                        ],
                        "modelVersion": target_model,
                    }
                    if response_id:
                        payload["responseId"] = response_id
                    yield "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
            usage = (
                resp.usageMetadata.model_dump(mode="json", exclude_none=True)
                if resp.usageMetadata is not None
                else None
            )
            final_payload: dict[str, object] = {
                "candidates": [
                    {
                        "content": {"role": "model", "parts": []},
                        "finishReason": (
                            resp.candidates[0].finishReason
                            if resp.candidates
                            else "STOP"
                        ),
                        "index": 0,
                    }
                ]
            }
            if usage:
                final_payload["usageMetadata"] = usage
            if target_model:
                final_payload["modelVersion"] = target_model
            if response_id:
                final_payload["responseId"] = response_id
            end_fake_acc = (
                sync_attempt_account_from_task(gen_task)
                or current_attempt_account()
                or _fake_acc
            )
            fake_finish_reason = (
                resp.candidates[0].finishReason if resp.candidates else "STOP"
            )
            activity_finished = True
            activity_log.finish(
                _fake_id,
                status="ok",
                http_status=200,
                prompt_tokens=resp.usageMetadata.promptTokenCount
                if resp.usageMetadata
                else 0,
                completion_tokens=resp.usageMetadata.candidatesTokenCount
                if resp.usageMetadata
                else 0,
                reasoning_tokens=getattr(resp.usageMetadata, "thoughtsTokenCount", 0)
                if resp.usageMetadata
                else 0,
                cached_tokens=getattr(resp.usageMetadata, "cachedContentTokenCount", 0)
                if resp.usageMetadata
                else 0,
                total_tokens=resp.usageMetadata.totalTokenCount
                if resp.usageMetadata
                else 0,
                model=target_model,
                finish_reason=fake_finish_reason,
                account_id=end_fake_acc.get("account_id"),
                account_email=end_fake_acc.get("account_email"),
                auth_user=end_fake_acc.get("auth_user"),
            )
            yield "data: " + json.dumps(final_payload, ensure_ascii=False) + "\n\n"
        except Exception as exc:
            from aistudio_api.infrastructure.utils.error_log import record_error

            logger.warning("假流式(Gemini)生成失败: %s", exc)
            # 从独立生成子任务上下文回传实际使用的账号，确保 activity_log 与 record_error 均带真实账号归因
            end_fake_acc = (
                sync_attempt_account_from_task(gen_task)
                or current_attempt_account()
                or _fake_acc
            )
            err_status, err_msg, _ = classify_gemini_error_payload(exc)
            activity_finished = True
            activity_log.finish(
                _fake_id,
                status="error",
                http_status=err_status,
                error=f"{type(exc).__name__}: {exc}",
                model=model_path,
                account_id=end_fake_acc.get("account_id"),
                account_email=end_fake_acc.get("account_email"),
                auth_user=end_fake_acc.get("auth_user"),
            )
            if record_error_log:
                record_error(
                    path=f"/v1beta/models/{model_path}:streamGenerateContent",
                    method="POST",
                    status=err_status,
                    message=err_msg or str(exc),
                    code="fake_stream_error",
                    model=model_path,
                    exc=exc,
                    source="gemini_fake_stream",
                )
            yield format_sse_error(exc)
        finally:
            if gen_task is not None:
                await _close_generation_task(gen_task)
            if not activity_finished:
                end_acc = (
                    sync_attempt_account_from_task(gen_task)
                    or current_attempt_account()
                    or _fake_acc
                )
                activity_log.finish(
                    _fake_id,
                    status="aborted",
                    error="客户端断开或任务已取消",
                    model=model_path,
                    account_id=end_acc.get("account_id"),
                    account_email=end_acc.get("account_email"),
                    auth_user=end_acc.get("auth_user"),
                )

    return _RequestStreamingResponse(
        stream_fake(),
        media_type="text/event-stream",
    )


def _build_gemini_streaming_response(
    *,
    client: AIStudioClient,
    req: GeminiGenerateContentRequest,
    model_path: str,
    flags: EnhancementFlags | None = None,
    record_error_log: bool = True,
) -> StreamingResponse:
    from aistudio_api.infrastructure.utils import activity_log as _act_log_mod

    _stream_req_meta = _act_log_mod.current_request_context()
    _stream_protocol_snap = _act_log_mod.current_protocol()

    async def stream_with_retries():
        from aistudio_api.infrastructure.utils import activity_log
        from aistudio_api.infrastructure.utils.attempt_context import (
            current_attempt_account,
        )

        _act_acc = current_attempt_account() or {}
        # 走到这里说明是真流式直通（抗截断 / 假流式已由合成流通道处理）
        _act_mode = "假流式" if (flags and flags.fake_stream) else "流式"
        _act_id = activity_log.begin(
            model=model_path,
            mode=_act_mode,
            protocol=_stream_req_meta.get("protocol") or _stream_protocol_snap,
            thinking=_describe_thinking_level(req, flags=flags),
            stream=True,
            message_count=len(req.contents),
            requested_model=_stream_req_meta.get("requested_model"),
            path=_stream_req_meta.get("path"),
            client_ip=_stream_req_meta.get("client_ip"),
            api_key_label=_stream_req_meta.get("api_key_label"),
            received_at=_stream_req_meta.get("received_at"),
            account_id=_act_acc.get("account_id"),
            account_email=_act_acc.get("account_email"),
            auth_user=_act_acc.get("auth_user"),
        )
        _act_usage: dict[str, object] = {}
        _act_status = "ok"
        _act_error: str | None = None
        normalized = None
        request_ctx: SessionContext | None = None
        active_req = req
        stream_start_time = time.perf_counter()
        streamed_text_parts: list[str] = []
        activity_finished = False
        try:
            logger.info(
                "流式请求: model=%s, 轮数=%d",
                model_path,
                len(active_req.contents),
            )
            final_usage: dict[str, object] | None = None
            final_finish_reason: str = "STOP"
            latest_response_id: str | None = None
            buffered_thought_sig: str | None = None
            stream_completed = False
            last_stream_error: Exception | None = None
            auth_manager = Auth403RetryManager()
            budget_attempts = _effective_ordinary_max_attempts()
            total_attempts = (
                budget_attempts
                + AUTH_403_MAX_RETRIES * (auth_manager.max_403_failovers + 1)
                + MAX_RETRIES
            )
            ordinary_attempt = 0
            failover_attempts = 0
            tried_thinking_downgrades: set[str] = set()
            for stream_attempt in range(total_attempts):
                if ordinary_attempt >= budget_attempts:
                    break
                has_yielded_data = False
                last_stream_error = None
                final_usage = None
                final_finish_reason = "STOP"
                latest_response_id = None
                buffered_thought_sig = None
                try:
                    ensured_ctx = await ensure_active_account(
                        stream_attempt, model=model_path
                    )
                except HTTPException:
                    raise
                except Exception as bind_exc:
                    # 绑定/签名阶段失败按网络类故障处理，不消耗模型额度
                    last_stream_error = bind_exc
                    bind_ctx = _request_context_snapshot(client)
                    _, prev_bind_id = _request_account(bind_ctx)
                    if await handle_attempt_exception(
                        bind_exc,
                        attempt=ordinary_attempt,
                        model_path=model_path,
                        normalized_model=None,
                        request_ctx=bind_ctx,
                        failover_attempt=failover_attempts,
                    ):
                        if isinstance(
                            bind_exc,
                            (
                                UsageLimitExceeded,
                                ModelUnavailableForAccountError,
                                AccountVerificationRequiredError,
                                AccountRestrictedError,
                                SessionExpiredError,
                                StaleSessionError,
                                AuthError,
                            ),
                        ):
                            failover_attempts += 1
                            if failover_attempts >= MAX_RETRIES:
                                break
                        else:
                            ordinary_attempt += 1
                        if isinstance(bind_exc, SessionExpiredError):
                            auth_manager.force_recreate_signer = True
                        _reset_auth_manager_after_retry(
                            auth_manager, bind_exc, prev_bind_id
                        )
                        continue
                    raise
                if auth_manager.pinned_ctx is not None and not _is_pinned_ctx_usable(
                    auth_manager.pinned_ctx, model_path
                ):
                    auth_manager.pinned_ctx = None
                    auth_manager.current_prepared = None
                effective_ctx = auth_manager.pinned_ctx or (
                    ensured_ctx
                    if isinstance(ensured_ctx, SessionContext)
                    else _request_context_snapshot(client)
                )
                normalized = normalize_gemini_request(active_req, model_path)
                activity_log.update_current_thinking(
                    _describe_thinking_level(
                        active_req, normalized=normalized, flags=flags
                    )
                )
                request_ctx = effective_ctx
                try:
                    force_recreate = auth_manager.force_recreate_signer
                    auth_manager.force_recreate_signer = False
                    reused_cached_prepared = (
                        auth_manager.current_prepared is not None
                        and not force_recreate
                        and _is_prepared_binding_current(auth_manager.current_prepared)
                    )
                    t_sign_start = time.perf_counter()
                    prepared = await _prepare_content_request(
                        client,
                        normalized,
                        auth_manager.current_prepared,
                        force_recreate_signer=force_recreate,
                        ctx=effective_ctx,
                    )
                    sign_elapsed_ms = (time.perf_counter() - t_sign_start) * 1000.0
                    sign_pool_state = (
                        "cached"
                        if reused_cached_prepared
                        else str(
                            getattr(
                                getattr(
                                    getattr(client, "session", None), "_signer", None
                                ),
                                "last_pool_state",
                                "",
                            )
                            or ""
                        )
                        or None
                    )
                    request_ctx = prepared.ctx or effective_ctx
                    auth_manager.current_prepared = prepared
                    _acc_meta, _acc_id = _request_account(request_ctx)
                    _curr_acc = current_attempt_account() or {}
                    _bound_id = _acc_id or _curr_acc.get("account_id")
                    _same_acc = bool(_acc_id and _acc_id == _curr_acc.get("account_id"))
                    _bound_email = (
                        getattr(_acc_meta, "email", None)
                        if _acc_meta is not None
                        else (
                            _curr_acc.get("account_email")
                            if _same_acc or not _acc_id
                            else None
                        )
                    )
                    _bound_auth_user = (
                        getattr(_acc_meta, "auth_user", None)
                        if _acc_meta is not None
                        else (
                            _curr_acc.get("auth_user")
                            if _same_acc or not _acc_id
                            else None
                        )
                    )
                    set_attempt_account(
                        account_id=_bound_id,
                        auth_user=_bound_auth_user,
                        email=_bound_email,
                        model=normalized.model,
                    )
                    activity_log.mark_account(
                        _act_id,
                        account_id=_bound_id,
                        account_email=_bound_email,
                        auth_user=_bound_auth_user,
                        attempt=stream_attempt + 1,
                    )
                    activity_log.mark_upstream_start(
                        _act_id,
                        model=normalized.model,
                        attempt=stream_attempt + 1,
                        sign_ms=sign_elapsed_ms,
                        sign_pool_state=sign_pool_state,
                    )
                    async with aclosing(
                        client.stream_generate_content(
                            model=normalized.model, prepared=prepared
                        )
                    ) as events:
                        async for event_type, text in events:
                            if event_type == "usage":
                                final_usage = text if isinstance(text, dict) else None
                            elif event_type == "finish_reason":
                                if text not in (None, 0, 22):
                                    final_finish_reason = (
                                        to_gemini_finish_reason(text)
                                        if isinstance(text, int)
                                        else str(text)
                                    )
                            elif event_type == "response_id":
                                latest_response_id = str(text)
                            elif event_type == "thought_signature":
                                if buffered_thought_sig:
                                    # 连续的独立签名按到达顺序输出，不能互相覆盖。
                                    chunk = format_sse_event(
                                        "thought_signature",
                                        buffered_thought_sig,
                                        model_version=normalized.model,
                                        response_id=latest_response_id,
                                    )
                                    if chunk:
                                        has_yielded_data = True
                                        yield chunk
                                buffered_thought_sig = str(text)
                            elif event_type == "done":
                                continue
                            else:
                                chunk = format_sse_event(
                                    event_type,
                                    text,
                                    model_version=normalized.model,
                                    response_id=latest_response_id,
                                    thought_signature=buffered_thought_sig,
                                )
                                if chunk:
                                    buffered_thought_sig = None
                                    if not has_yielded_data:
                                        ttft_ms = (
                                            time.perf_counter() - stream_start_time
                                        ) * 1000
                                        activity_log.mark_first_token(
                                            _act_id,
                                            detail=(
                                                "思考首包"
                                                if event_type == "thinking"
                                                else "正文首包"
                                            ),
                                            kind=(
                                                "thinking"
                                                if event_type == "thinking"
                                                else "body"
                                            ),
                                        )
                                        logger.info(
                                            "流式首包到达: model=%s, ttft=%.1fms",
                                            normalized.model,
                                            ttft_ms,
                                        )
                                    if event_type == "body" and isinstance(text, str):
                                        streamed_text_parts.append(text)
                                    has_yielded_data = True
                                    yield chunk
                    if buffered_thought_sig:
                        chunk = format_sse_event(
                            "thought_signature",
                            buffered_thought_sig,
                            model_version=normalized.model,
                            response_id=latest_response_id,
                        )
                        buffered_thought_sig = None
                        if chunk:
                            has_yielded_data = True
                            yield chunk
                    auth_manager.current_prepared = None
                    stream_completed = True
                    break
                except Exception as exc:
                    last_stream_error = exc
                    downgraded = _downgrade_unsupported_thinking_level(
                        active_req,
                        exc,
                        model_id=model_path,
                        tried_levels=tried_thinking_downgrades,
                    )
                    if downgraded is not None and not has_yielded_data:
                        active_req, rej_lvl, fb_lvl = downgraded
                        logger.info(
                            "流式请求模型 %s 上游暂不支持 %s 思考档位，已被动记录并自动调整为 %s 重试",
                            model_path,
                            rej_lvl.upper(),
                            fb_lvl.upper(),
                        )
                        activity_log.update_current_thinking(fb_lvl)
                        auth_manager.current_prepared = None
                        continue
                    stripped_max = _drop_max_output_tokens_if_unsupported(
                        active_req, exc
                    )
                    if stripped_max is not None and not has_yielded_data:
                        logger.info(
                            "流式请求模型 %s 上游不支持 max_output_tokens，已自动移除该参数重试",
                            model_path,
                        )
                        active_req = stripped_max
                        auth_manager.current_prepared = None
                        continue
                    if (
                        isinstance(exc, AuthError)
                        and not isinstance(
                            exc,
                            (
                                SessionExpiredError,
                                AccountVerificationRequiredError,
                                AccountRestrictedError,
                            ),
                        )
                        and not has_yielded_data
                    ):
                        target_m = normalized.model if normalized else model_path
                        if await auth_manager.handle_403(
                            exc,
                            model=target_m,
                            client=client,
                            request_ctx=request_ctx,
                            has_yielded_data=has_yielded_data,
                        ):
                            continue
                        raise
                    _, prev_stream_id = _request_account(request_ctx)
                    if await handle_attempt_exception(
                        exc,
                        attempt=ordinary_attempt,
                        model_path=model_path,
                        normalized_model=normalized.model if normalized else None,
                        request_ctx=request_ctx,
                        has_yielded_data=has_yielded_data,
                        failover_attempt=failover_attempts,
                    ):
                        if isinstance(
                            exc,
                            (
                                UsageLimitExceeded,
                                ModelUnavailableForAccountError,
                                AccountVerificationRequiredError,
                                AccountRestrictedError,
                                SessionExpiredError,
                                StaleSessionError,
                                AuthError,
                            ),
                        ):
                            failover_attempts += 1
                            if failover_attempts >= MAX_RETRIES:
                                break
                        else:
                            ordinary_attempt += 1
                        if isinstance(exc, SessionExpiredError):
                            auth_manager.force_recreate_signer = True
                        _reset_auth_manager_after_retry(
                            auth_manager, exc, prev_stream_id
                        )
                        continue
                    raise

            if not stream_completed and last_stream_error is not None:
                raise last_stream_error
            target_model = normalized.model if normalized else model_path

            # 上游零正文（安全拦截 / 空候选 / 首包后立刻结束）：仅在开启自动重试时用非流式补一次；
            # 默认关闭时不再自动重试，直接给出兜底提示并收敛成 STOP。
            recovered_via_complete = False
            if not has_yielded_data:
                recovered_parts: list[dict[str, object]] = []
                recovered_text_len = 0
                recovered_resp = None
                if budget_attempts > 1:
                    try:
                        recovered_resp = await _do_generate_content(
                            model_path, active_req, client
                        )
                        recovered_via_complete = True
                    except Exception as rec_exc:
                        logger.warning(
                            "流式空响应补偿失败: model=%s, error=%s",
                            model_path,
                            rec_exc,
                        )
                        recovered_resp = None
                if recovered_resp is not None:
                    for cand in recovered_resp.candidates or []:
                        if not cand.content or not cand.content.parts:
                            continue
                        for part in cand.content.parts:
                            dumped = part.model_dump(mode="json", exclude_none=True)
                            if dumped:
                                recovered_parts.append(dumped)
                                if not part.thought and isinstance(part.text, str):
                                    streamed_text_parts.append(part.text)
                                    recovered_text_len += len(part.text)
                    if recovered_resp.usageMetadata is not None:
                        final_usage = _accumulate_usage(
                            final_usage, recovered_resp.usageMetadata
                        )
                if recovered_parts:
                    rec_payload: dict[str, object] = {
                        "candidates": [
                            {
                                "content": {"role": "model", "parts": recovered_parts},
                                "index": 0,
                            }
                        ]
                    }
                    if target_model:
                        rec_payload["modelVersion"] = target_model
                    if latest_response_id:
                        rec_payload["responseId"] = latest_response_id
                    yield (
                        "data: " + json.dumps(rec_payload, ensure_ascii=False) + "\n\n"
                    )
                    logger.info(
                        "流式空响应补偿成功: model=%s, parts=%d, 字符=%d",
                        target_model,
                        len(recovered_parts),
                        recovered_text_len,
                    )
                else:
                    chunk = format_sse_event(
                        "body",
                        EMPTY_RESPONSE_FALLBACK_TEXT,
                        model_version=target_model,
                        response_id=latest_response_id,
                    )
                    if chunk:
                        streamed_text_parts.append(EMPTY_RESPONSE_FALLBACK_TEXT)
                        yield chunk
                    logger.warning(
                        "流式多次空响应，返回兜底提示: model=%s, finish=%s",
                        target_model,
                        final_finish_reason,
                    )
                final_finish_reason = "STOP"
                has_yielded_data = True

            if str(final_finish_reason).upper() in _CLIENT_SUPPRESSED_FINISH_REASONS:
                # 内容已经补发（或已走兜底提示），再把安全中止原因透给客户端只会
                # 让客户端把整轮对话判成失败，这里统一收敛成 STOP。
                logger.warning(
                    "上游以 %s 结束且正文已补偿，客户端侧收敛为 STOP",
                    final_finish_reason,
                )
                final_finish_reason = "STOP"

            if not recovered_via_complete:
                # 若上面已通过 _do_generate_content 补偿成功，其内部已记过一次 rotator 与 runtime_state 用量，
                # 此处不再重复记第二次！
                _record_request_rotator_event(
                    "success",
                    model=target_model,
                    request_ctx=request_ctx,
                    usage=final_usage,
                )
                if normalized is not None:
                    runtime_state.record(
                        normalized.model,
                        "success",
                        usage=final_usage,
                        finish_reason=final_finish_reason,
                    )
            elapsed_total_ms = (time.perf_counter() - stream_start_time) * 1000
            pt = final_usage.get("prompt_tokens") if final_usage else 0
            ct = final_usage.get("completion_tokens") if final_usage else 0
            logger.info(
                "流式完成: model=%s, 耗时=%.1fms, finish=%s, in=%s, out=%s",
                target_model,
                elapsed_total_ms,
                final_finish_reason,
                pt,
                ct,
            )
            end_acc_meta, end_acc_id = _request_account(request_ctx)
            end_ctx = current_attempt_account() or _act_acc
            _comp_details = (
                final_usage.get("completion_tokens_details")
                if isinstance(final_usage, dict)
                else None
            )
            _reasoning_tok = (
                int(str(_comp_details.get("reasoning_tokens") or 0))
                if isinstance(_comp_details, dict)
                else 0
            )
            _prompt_details = (
                final_usage.get("prompt_tokens_details")
                if isinstance(final_usage, dict)
                else None
            )
            _cached_tok = (
                int(
                    str(
                        final_usage.get("cached_tokens")
                        or (
                            _prompt_details.get("cached_tokens")
                            if isinstance(_prompt_details, dict)
                            else 0
                        )
                        or 0
                    )
                )
                if isinstance(final_usage, dict)
                else 0
            )
            activity_finished = True
            activity_log.finish(
                _act_id,
                status="ok",
                http_status=200,
                prompt_tokens=int(str(final_usage.get("prompt_tokens") or 0))
                if final_usage
                else 0,
                completion_tokens=int(str(final_usage.get("completion_tokens") or 0))
                if final_usage
                else 0,
                reasoning_tokens=_reasoning_tok,
                cached_tokens=_cached_tok,
                total_tokens=int(str(final_usage.get("total_tokens") or 0))
                if final_usage
                else 0,
                model=target_model,
                finish_reason=final_finish_reason,
                account_id=end_acc_id or end_ctx.get("account_id"),
                account_email=getattr(end_acc_meta, "email", None)
                or end_ctx.get("account_email"),
                auth_user=getattr(end_acc_meta, "auth_user", None)
                or end_ctx.get("auth_user"),
            )
            yield format_sse_usage(
                final_usage,
                finish_reason=final_finish_reason,
                model_version=target_model,
                response_id=latest_response_id,
            )
        except Exception as exc:
            from aistudio_api.infrastructure.utils.error_log import record_error

            logger.warning("流式生成异常: model=%s, error=%s", model_path, exc)
            end_acc_meta, end_acc_id = _request_account(request_ctx)
            end_ctx = current_attempt_account() or _act_acc
            err_status, err_msg, _ = classify_gemini_error_payload(exc)
            activity_finished = True
            activity_log.finish(
                _act_id,
                status="error",
                http_status=err_status,
                error=f"{type(exc).__name__}: {exc}",
                model=normalized.model if normalized else model_path,
                account_id=end_acc_id or end_ctx.get("account_id"),
                account_email=getattr(end_acc_meta, "email", None)
                or end_ctx.get("account_email"),
                auth_user=getattr(end_acc_meta, "auth_user", None)
                or end_ctx.get("auth_user"),
            )
            if record_error_log:
                record_error(
                    path=f"/v1beta/models/{model_path}:streamGenerateContent",
                    method="POST",
                    status=err_status,
                    message=err_msg or str(exc),
                    code="stream_error",
                    model=model_path,
                    exc=exc,
                    source="gemini_stream",
                )
            yield format_sse_error(exc)
        finally:
            if not activity_finished:
                end_acc_meta, end_acc_id = _request_account(request_ctx)
                end_ctx = current_attempt_account() or _act_acc
                activity_log.finish(
                    _act_id,
                    status="aborted",
                    error="客户端断开或任务已取消",
                    model=normalized.model if normalized else model_path,
                    account_id=end_acc_id or end_ctx.get("account_id"),
                    account_email=getattr(end_acc_meta, "email", None)
                    or end_ctx.get("account_email"),
                    auth_user=getattr(end_acc_meta, "auth_user", None)
                    or end_ctx.get("auth_user"),
                )

    return _RequestStreamingResponse(
        stream_with_retries(),
        media_type="text/event-stream",
    )


async def handle_gemini_decisions(
    req: GeminiCreateDecisionRequest,
    client: AIStudioClient,
) -> GeminiCreateDecisionResponse:
    last_error: Exception | None = None
    auth_manager = Auth403RetryManager()
    budget_attempts = _effective_ordinary_max_attempts()
    total_attempts = (
        budget_attempts
        + AUTH_403_MAX_RETRIES * (auth_manager.max_403_failovers + 1)
        + MAX_RETRIES
    )
    ordinary_attempt = 0
    failover_attempts = 0
    raw_model = req.model or "gemini-decision-1"
    norm_model = raw_model if raw_model.startswith("models/") else f"models/{raw_model}"
    questions_dict: dict[str, dict[str, object]] = {
        key: val.model_dump(mode="json", exclude_none=True)
        for key, val in req.questions.items()
    }

    for attempt in range(total_attempts):
        if ordinary_attempt >= budget_attempts:
            break
        ensured_ctx = await ensure_active_account(attempt, model=norm_model)
        if auth_manager.pinned_ctx is not None and not _is_pinned_ctx_usable(
            auth_manager.pinned_ctx, norm_model
        ):
            auth_manager.pinned_ctx = None
            auth_manager.current_prepared = None
        effective_ctx = auth_manager.pinned_ctx or (
            ensured_ctx
            if isinstance(ensured_ctx, SessionContext)
            else _request_context_snapshot(client)
        )
        request_ctx: SessionContext = effective_ctx
        try:
            logger.info(
                "Decisions 请求: model=%s, questions=%d, 尝试=%d/%d",
                norm_model,
                len(questions_dict),
                attempt + 1,
                total_attempts,
            )
            force_recreate = auth_manager.force_recreate_signer
            auth_manager.force_recreate_signer = False
            prepared = auth_manager.current_prepared
            if (
                prepared is not None
                and not force_recreate
                and not _is_prepared_binding_current(prepared)
            ):
                # 与生成接口一致，切号、禁用或凭据更新后不能重放缓存签名。
                prepared = None
            if prepared is None or force_recreate:
                if (
                    isinstance(effective_ctx, SessionContext)
                    and effective_ctx.auth_file
                ):
                    prepared = await client.prepare_decision_request(
                        model=norm_model,
                        raw_input=req.input,
                        questions=questions_dict,
                        temperature=req.temperature,
                        force_recreate_signer=force_recreate,
                        ctx=effective_ctx,
                    )
                else:
                    prepared = await client.prepare_decision_request(
                        model=norm_model,
                        raw_input=req.input,
                        questions=questions_dict,
                        temperature=req.temperature,
                        force_recreate_signer=force_recreate,
                    )
            request_ctx = prepared.ctx or effective_ctx
            auth_manager.current_prepared = prepared
            result = await client.create_decision(
                model=norm_model,
                prepared=prepared,
            )
            auth_manager.current_prepared = None

            raw_usage = result.get("usage")
            usage_map = raw_usage if isinstance(raw_usage, dict) else {}
            prompt_tokens = int(str(usage_map.get("total_input_tokens") or 0))
            total_tokens = int(str(usage_map.get("total_tokens") or prompt_tokens))
            rotator_usage: dict[str, object] = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": 0,
                "total_tokens": total_tokens,
            }
            _record_request_rotator_event(
                "success",
                model=norm_model,
                request_ctx=request_ctx,
                usage=rotator_usage,
            )
            runtime_state.record(
                norm_model,
                "success",
                usage=rotator_usage,
                finish_reason="STOP",
            )
            raw_answers = result.get("answers")
            answers = raw_answers if isinstance(raw_answers, dict) else {}
            raw_mods = usage_map.get("input_tokens_by_modality")
            modalities = [
                GeminiDecisionModalityUsage(
                    modality=str(item.get("modality") or "text"),
                    tokens=int(str(item.get("tokens") or 0)),
                )
                for item in (raw_mods if isinstance(raw_mods, list) else [])
                if isinstance(item, dict)
            ]
            return GeminiCreateDecisionResponse(
                answers=answers,
                usage=GeminiDecisionUsageResponse(
                    total_input_tokens=prompt_tokens,
                    input_tokens_by_modality=modalities,
                    total_output_tokens=0,
                    total_tokens=total_tokens,
                ),
            )
        except Exception as exc:
            last_error = exc
            if isinstance(exc, AuthError) and not isinstance(
                exc,
                (
                    SessionExpiredError,
                    AccountVerificationRequiredError,
                    AccountRestrictedError,
                ),
            ):
                if await auth_manager.handle_403(
                    exc, model=norm_model, client=client, request_ctx=request_ctx
                ):
                    continue
                raise
            _, prev_dec_id = _request_account(request_ctx)
            if await handle_attempt_exception(
                exc,
                attempt=ordinary_attempt,
                model_path=norm_model,
                normalized_model=norm_model,
                request_ctx=request_ctx,
                failover_attempt=failover_attempts,
            ):
                if isinstance(
                    exc,
                    (
                        UsageLimitExceeded,
                        ModelUnavailableForAccountError,
                        AccountVerificationRequiredError,
                        AccountRestrictedError,
                        SessionExpiredError,
                        StaleSessionError,
                        AuthError,
                    ),
                ):
                    failover_attempts += 1
                    if failover_attempts >= MAX_RETRIES:
                        break
                else:
                    ordinary_attempt += 1
                if isinstance(exc, SessionExpiredError):
                    auth_manager.force_recreate_signer = True
                _reset_auth_manager_after_retry(auth_manager, exc, prev_dec_id)
                continue
            raise

    # 普通预算耗尽后保留实际故障，不能将会话失效或传输失败改报日配额。
    error = last_error or TransportError("Request retry budget exhausted.")
    status_code, message, _ = classify_gemini_error_payload(error)
    raise HTTPException(status_code, detail={"message": message}) from error


async def handle_gemini_count_tokens(
    model_path: str,
    req: GeminiCountTokensRequest,
    client: AIStudioClient,
) -> GeminiCountTokensResponse:
    if req.generateContentRequest is not None:
        effective_req = req.generateContentRequest
    elif req.contents is not None:
        effective_req = GeminiGenerateContentRequest(
            contents=req.contents,
            systemInstruction=req.systemInstruction,
            tools=req.tools,
        )
    else:
        raise HTTPException(
            400,
            detail={
                "message": "contents or generateContentRequest is required",
                "type": "bad_request",
            },
        )

    if (
        effective_req.systemInstruction is not None
        and effective_req.systemInstruction.parts
    ) or effective_req.tools:
        # 当前计数 RPC 只承载 contents，拒绝静默丢弃会影响计数的字段。
        raise HTTPException(
            400,
            detail={
                "message": "countTokens currently supports contents only; systemInstruction and tools are not supported.",
                "type": "bad_request",
            },
        )

    flags = resolve_flags(model_id=model_path)
    resolved_model_path = await resolve_model_path(
        flags.model_hint or model_path, client
    )
    normalized = normalize_gemini_request(effective_req, resolved_model_path)
    last_error: Exception | None = None
    budget_attempts = _effective_ordinary_max_attempts()
    total_attempts = budget_attempts + MAX_RETRIES
    ordinary_attempt = 0
    failover_attempts = 0
    for attempt in range(total_attempts):
        if ordinary_attempt >= budget_attempts:
            break
        ensured_ctx = await ensure_active_account(attempt, model=normalized.model)
        # 在请求进入客户端前绑定实际账号，失败时不读取已切换的全局会话。
        request_ctx = (
            ensured_ctx
            if isinstance(ensured_ctx, SessionContext)
            else _request_context_snapshot(client)
        )
        try:
            if isinstance(ensured_ctx, SessionContext):
                res = await client.count_tokens(
                    model=normalized.model,
                    contents=normalized.contents,
                    ctx=ensured_ctx,
                )
            else:
                res = await client.count_tokens(
                    model=normalized.model,
                    contents=normalized.contents,
                )
            raw_cached = res.get("cachedContentTokenCount")
            cached_count = (
                int(str(raw_cached))
                if raw_cached is not None and not isinstance(raw_cached, bool)
                else None
            )
            raw_details = res.get("promptTokensDetails")
            details = (
                [d for d in raw_details if isinstance(d, dict)]
                if isinstance(raw_details, list)
                else None
            )
            return GeminiCountTokensResponse(
                totalTokens=int(str(res.get("totalTokens") or 0)),
                cachedContentTokenCount=cached_count,
                promptTokensDetails=details,
            )
        except Exception as exc:
            last_error = exc
            if await handle_attempt_exception(
                exc,
                attempt=ordinary_attempt,
                model_path=model_path,
                normalized_model=normalized.model,
                request_ctx=request_ctx,
            ):
                if isinstance(
                    exc,
                    (
                        UsageLimitExceeded,
                        ModelUnavailableForAccountError,
                        AccountVerificationRequiredError,
                        AccountRestrictedError,
                        SessionExpiredError,
                        StaleSessionError,
                        AuthError,
                    ),
                ):
                    failover_attempts += 1
                    if failover_attempts >= MAX_RETRIES:
                        break
                else:
                    ordinary_attempt += 1
                continue
            raise

    error = last_error or TransportError("Request retry budget exhausted.")
    status_code, message, _ = classify_gemini_error_payload(error)
    raise HTTPException(status_code, detail={"message": message}) from error
