"""Domain errors for AI Studio interactions."""

from __future__ import annotations

import json
import re

from .jspb_utils import normalize_sparse_jspb
from .quota_error_parser import QuotaErrorInfo, parse_quota_error_info


class AistudioError(Exception):
    pass


class AuthError(AistudioError):
    pass


class SessionExpiredError(AuthError):
    """明确被 Google 重定向至登录页（Cookie 真正失效）。"""


class AccountVerificationRequiredError(AuthError):
    """账号被 Google 要求完成身份验证 (aistudio.google.com/verify-account)。"""


class AccountRestrictedError(AuthError):
    """账号在 AI Studio 服务受限 (servicerestricted / 账户受限)。"""


class RegionNotSupportedError(AistudioError):
    """当前出口代理节点地区不受 Google AI Studio 支持（与账号本身无关，绝不禁用账号）。"""


class ModelUnavailableForAccountError(AistudioError):
    """当前账号的订阅权益/权限不支持调用该具体模型（仅隔离该账号×该模型，不连累该号其他模型）。"""


class StaleSessionError(AistudioError):
    """请求持有的凭据代际已被重新导入替换，重试时不得惩罚当前账号。"""


class UsageLimitExceeded(AistudioError):
    def __init__(
        self,
        message: str = "",
        *,
        quota_info: QuotaErrorInfo | None = None,
        raw_body: str = "",
    ) -> None:
        self.quota_info = quota_info
        self.raw_body = raw_body
        super().__init__(message)


class RequestError(AistudioError):
    def __init__(self, status: int, message: str = ""):
        self.status = status
        super().__init__(f"HTTP {status}: {message}" if message else f"HTTP {status}")


class TransportError(RuntimeError):
    """Upstream HTTP or WAA proof transport failure before completion."""


GRPC_CODE_TO_HTTP: dict[int, int] = {
    1: 499,  # CANCELLED
    2: 500,  # UNKNOWN
    3: 400,  # INVALID_ARGUMENT
    4: 504,  # DEADLINE_EXCEEDED
    5: 404,  # NOT_FOUND
    6: 409,  # ALREADY_EXISTS
    7: 403,  # PERMISSION_DENIED
    8: 429,  # RESOURCE_EXHAUSTED
    9: 400,  # FAILED_PRECONDITION
    10: 409,  # ABORTED
    11: 400,  # OUT_OF_RANGE
    12: 501,  # UNIMPLEMENTED
    13: 500,  # INTERNAL
    14: 503,  # UNAVAILABLE
    15: 500,  # DATA_LOSS
    16: 401,  # UNAUTHENTICATED
}


def parse_upstream_grpc_error(raw_response: str) -> tuple[int | None, str]:
    """Parse Google JSPB/JSON error structures into (grpc_code, message)."""
    if not raw_response:
        return None, ""
    text = raw_response.strip()
    normalized = normalize_sparse_jspb(text)

    try:
        data = json.loads(normalized)
        if isinstance(data, list):

            def _find_grpc(obj: object) -> tuple[int | None, str] | None:
                if isinstance(obj, list):
                    if (
                        len(obj) >= 2
                        and isinstance(obj[0], int)
                        and not isinstance(obj[0], bool)
                        and 1 <= obj[0] <= 16
                        and isinstance(obj[1], str)
                        and obj[1]
                    ):
                        return obj[0], obj[1]
                    for item in obj:
                        res = _find_grpc(item)
                        if res is not None:
                            return res
                elif isinstance(obj, dict):
                    err = obj.get("error")
                    if isinstance(err, dict) and "message" in err:
                        code = err.get("code")
                        return (
                            int(code)
                            if isinstance(code, int)
                            and not isinstance(code, bool)
                            and 1 <= code <= 16
                            else None
                        ), str(err["message"])
                return None

            found = _find_grpc(data)
            if found is not None:
                return found
        elif isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict) and err.get("message"):
                code = err.get("code")
                grpc_c = (
                    int(code)
                    if isinstance(code, int)
                    and not isinstance(code, bool)
                    and 1 <= code <= 16
                    else None
                )
                return grpc_c, str(err["message"])
    except Exception:
        pass

    return None, text


def is_html_payload(text: str, content_type: str = "") -> bool:
    """检测上游响应是否为 HTML 页面（边缘风控拦截页或登录跳转页）。"""
    ct_lower = content_type.lower()
    if "text/html" in ct_lower or "application/xhtml" in ct_lower:
        return True
    head = text.lstrip()[:120].lower()
    return head.startswith(("<!doctype html", "<html"))


def is_login_redirect_payload(text: str) -> bool:
    """检测响应文本是否包含 Google 登录页或欢迎页重定向特征。

    以 ``)]}'`` 或 ``[`` 开头的 JSPB/JSON 响应体属于数据流（含截断数据），
    绝不可能是 Google 登录跳转 HTML 页面，避免回复提到登录网址时被误判 401。
    """
    stripped = text.lstrip()
    if stripped.startswith((")]}'", "[")):
        return False
    lower = text[:2000].lower()
    return (
        "servicelogin" in lower
        or "accounts.google.com/v3/signin" in lower
        or "aistudio.google.com/welcome" in lower
    )


def is_captcha_challenge_payload(text: str) -> bool:
    """检测上游是否弹出了 reCAPTCHA / 人机验证（常见于「请扫描二维码，以验证您是真人」）。

    Google 的风控挑战有几种形态：
    - JSON/纯文本里出现 ``recaptcha`` / ``captcha`` / ``challenge`` / ``unusual traffic``；
    - 跳到 ``google.com/sorry/index`` 的拦截页；
    - 中文提示「验证您是真人」「扫描此二维码」「人机验证」。
    """
    if not text:
        return False
    lower = text.lower()
    return (
        "recaptcha" in lower
        or "captcha" in lower
        or "unusual traffic" in lower
        or "/sorry/index" in lower
        or "google.com/sorry" in lower
        or "challenge_required" in lower
        or "verify you are human" in lower
        or "验证您是真人" in text
        or "验证您是人类" in text
        or "扫描此二维码" in text
        or "人机验证" in text
        or "异常流量" in text
    )


def is_account_verification_required_payload(text: str) -> bool:
    """检测上游错误是否要求账号先通过身份验证才能继续使用 Gemini API。"""
    if not text:
        return False
    if is_captcha_challenge_payload(text):
        return True
    lower = text.lower()
    return (
        "must be verified" in lower
        or "must verify" in lower
        or "verify your identity" in lower
        or "verification required" in lower
        or "verify-account" in lower
        or "docs/verification#verify-account" in lower
        or "需要验证" in text
        or "身份验证" in text
    )


def is_region_restricted_payload(text: str) -> bool:
    """检测响应或 WAA 诊断是否表明当前代理出口地区不受 AI Studio 支持（非账号本身封禁）。"""
    if not text:
        return False
    lower = text.lower()
    return (
        "user location is not supported" in lower
        or "available-regions" in lower
        or "not available in your country" in lower
        or "not available in your region" in lower
        or "region is not supported" in lower
        or "country/region" in lower
        or "不支持当前出口地区" in text
        or "当前出口节点地区不受" in text
    )


def is_account_restricted_payload(text: str) -> bool:
    """检测响应或 WAA 诊断是否表明账号本身被 AI Studio 服务级限制拦截。"""
    if not text:
        return False
    if is_region_restricted_payload(text):
        return False
    lower = text.lower()
    return (
        "servicerestricted" in lower
        or "myaccount.google.com/restrictions" in lower
        or "account is restricted" in lower
    )


_ZERO_QUOTA_LIMIT_RE = re.compile(
    r"(?:\bquota\s+limit\s+(?:is|=)\s*0\b|\blimit\s*(?:of|:|is|=)\s*0\b(?!\.\d)|\bfree_tier_requests\b[^.\n]{0,40}\blimit\s*:\s*0\b)",
    re.IGNORECASE,
)


_PARAM_VALIDATION_MARKERS: tuple[str, ...] = (
    "invalid json payload",
    "invalid value at",
    "unknown name",
    "cannot find field",
    "fieldviolations",
    "function_declarations",
    "generatecontentrequest.",
    "tools[",
    "contents[",
    "generation_config.",
    "generationconfig.",
    "system_instruction",
    "json schema",
)

_QUOTED_ECHO_RE = re.compile(
    r'"(?:\\.|[^"\\])*"|`[^`\n]*`|(?<![A-Za-z0-9])\'(?:\\.|[^\'\\])*\'(?![A-Za-z0-9])'
)


def _is_param_validation_error_payload(text: str) -> bool:
    """识别 Google 400 请求参数/字段校验报错（其消息常回显用户工具名或参数内容）。"""
    if not text:
        return False
    lower = text.lower()
    return any(marker in lower for marker in _PARAM_VALIDATION_MARKERS)


def _strip_quoted_echoes(text: str) -> str:
    """剥离报错正文中用引号回显的用户文本/工具名/参数值，避免其中的片段触发权限误判。"""
    if not text:
        return ""
    return _QUOTED_ECHO_RE.sub(" ", text)


def is_model_unavailable_for_account_payload(text: str) -> bool:
    """识别上游明确拒绝当前账号使用指定模型的权限/权益错误（绝不误伤普通 WAA 403 或瞬时路由 404）。"""
    if not text:
        return False
    if (
        is_region_restricted_payload(text)
        or is_account_verification_required_payload(text)
        or is_account_restricted_payload(text)
    ):
        return False
    lower = text.lower()
    if "ambiguous request for service" in lower:
        return False
    hints = (
        "not available for your",
        "not available on your",
        "unavailable for your",
        "does not have access to this model",
        "do not have access to this model",
        "no access to this model",
        "no access to model",
        "model is not available for",
        "model is not supported for your",
        "model is not enabled for your",
        "not eligible for this model",
        "not entitled to access",
        "not entitled to use",
        "requires a paid",
        "requires google ai pro",
        "requires google ai ultra",
        "requires a google ai",
        "requires subscription",
        "paid subscription required",
        "paid plan required",
        "upgrade to google ai",
        "upgrade your plan",
        "restricted to paid",
        "not available for trial",
        "trial accounts cannot",
        "access to this model is restricted",
    )
    return any(h in lower for h in hints)


def is_zero_quota_limit_error(exc: UsageLimitExceeded) -> bool:
    """识别 429 配额错误中明确标明上限为 0（例如免费/试用号在该模型上 limit: 0）的情况。"""
    quota_info = getattr(exc, "quota_info", None)
    if quota_info is not None:
        limit_val = getattr(quota_info, "limit", None)
        if limit_val is not None and limit_val == 0:
            return True
    raw_text = f"{exc}\n{getattr(exc, 'raw_body', '') or ''}"
    return bool(_ZERO_QUOTA_LIMIT_RE.search(raw_text))


def is_quota_counting_503_payload(text: str) -> bool:
    """识别计入账号额度的上游高负载 503 报错文本。"""
    if not text:
        return False
    lower = text.lower()
    return (
        "this model is currently experiencing high demand" in lower
        or "spikes in demand are usually temporary" in lower
        or "the model is overloaded" in lower
    )


def is_quota_counting_503_error(exc: Exception) -> bool:
    """判断异常是否为需要计入额度且禁止重试的特定高负载 503 错误。"""
    return (
        isinstance(exc, RequestError)
        and exc.status == 503
        and is_quota_counting_503_payload(str(exc))
    )


def classify_error(
    status: int, body: str, content_type: str = ""
) -> AistudioError | TransportError:
    grpc_code, msg = parse_upstream_grpc_error(body)
    clean_msg = msg or body[:200]
    effective_status = GRPC_CODE_TO_HTTP.get(grpc_code, status) if grpc_code else status
    is_html = is_html_payload(body, content_type)
    # 参数类 400 错误（如工具名含 solve_captcha 或提示词引用登录网址）绝不能误判为登录失效或人机验证停号
    is_param_error = (not is_html) and (grpc_code == 3 or effective_status == 400)

    if not is_param_error and is_login_redirect_payload(body):
        return SessionExpiredError("登录态已失效: 被重定向至 Google 登录页")
    # reCAPTCHA / 人机验证判定：跳过 400 参数类报错，避免工具名/字段名含 captcha 误停正常账号
    if not is_param_error and is_captcha_challenge_payload(body):
        return AccountVerificationRequiredError(
            f"账号触发 Google reCAPTCHA 人机验证（需手机扫码确认） (HTTP {status})"
        )
    if is_region_restricted_payload(clean_msg) or is_region_restricted_payload(body):
        return RegionNotSupportedError(
            f"当前出口节点地区不受 AI Studio 支持，请切换代理节点后重试: {clean_msg}"
        )
    if grpc_code == 8 or status == 429:
        quota_info = parse_quota_error_info(clean_msg, body)
        return UsageLimitExceeded(
            f"配额耗尽: {clean_msg}",
            quota_info=quota_info,
            raw_body=body,
        )
    if grpc_code == 16 or status == 401:
        return SessionExpiredError(f"认证失效 (HTTP 401): {clean_msg}")
    if grpc_code == 7 or status == 403:
        if is_account_verification_required_payload(
            clean_msg
        ) or is_account_verification_required_payload(body):
            return AccountVerificationRequiredError(
                f"账号需要身份验证 (HTTP 403): {clean_msg}"
            )
        if is_account_restricted_payload(clean_msg) or is_account_restricted_payload(
            body
        ):
            return AccountRestrictedError(f"账号服务受限 (HTTP 403): {clean_msg}")
        if is_model_unavailable_for_account_payload(
            clean_msg
        ) or is_model_unavailable_for_account_payload(body):
            return ModelUnavailableForAccountError(
                f"当前账号无权使用该模型 (HTTP 403): {clean_msg}"
            )
        return AuthError(f"权限被拒绝 (HTTP 403): {clean_msg}")
    if (
        not is_html
        and effective_status in (400, 404)
        and not _is_param_validation_error_payload(clean_msg)
        and not _is_param_validation_error_payload(body)
    ):
        # 仅在剥离引号内回显的用户工具名/参数值之后再判断权限提示词，避免 400 参数报错误把账号隔离
        sanitized_msg = _strip_quoted_echoes(clean_msg)
        is_unavailable = is_model_unavailable_for_account_payload(sanitized_msg)
        if not is_unavailable and not msg:
            is_unavailable = is_model_unavailable_for_account_payload(
                _strip_quoted_echoes(body)
            )
        if is_unavailable:
            return ModelUnavailableForAccountError(
                f"当前账号无权使用该模型 (HTTP {effective_status}): {clean_msg}"
            )
    if is_html:
        return TransportError(f"上游返回 HTML 错误页 (HTTP {status})")
    return RequestError(effective_status, clean_msg)


def is_transient_rpc_error(exc: Exception) -> bool:
    """识别 Google 上游偶发且完全随机的 RPC 路由 404 (Ambiguous request for service)。"""
    if isinstance(exc, RequestError) and exc.status == 404:
        err = str(exc).lower()
        return "ambiguous request for service" in err and "generatecontent" in err
    return False


def is_transport_error(exc: Exception) -> bool:
    """识别由于传输中断、签名超时或连接异常引起的网关传输故障。"""
    if isinstance(exc, TransportError):
        return True
    if isinstance(exc, (RuntimeError, TimeoutError)):
        err = str(exc).lower()
        return any(
            k in err
            for k in (
                "timeout",
                "closed",
                "aborted",
                "snapshot",
                "connection",
            )
        )
    return False
