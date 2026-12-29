"""解析 Google 账号 Cookie（支持 JSON 数组、Netscape 格式与 Header KV），并提供多账号探活。"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx

from aistudio_api.domain.jspb_utils import normalize_sparse_jspb
from aistudio_api.infrastructure.utils.common import mask_email
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("cookie_parser")

_CRED_CACHE_LOCK = threading.RLock()
_META_CACHE: dict[Path, tuple[int, int, dict[str, object]]] = {}
_AUTH_COOKIE_CACHE: dict[Path, tuple[int, int, dict[str, str]]] = {}


class AccountProbeError(RuntimeError):
    """账号探活因网络/代理异常失败（区别于全部返回 401 的登录态失效）。"""


DEFAULT_API_KEY = "AIzaSyDdP816MREB3SkjZO04QXbjsigfcI0GWOs"
DEFAULT_EXT_BIN = "CAASAUIwATgEQABQBFgDYgJKUHAAeAGQAQCYAQE="
DEFAULT_ORIGIN = "https://aistudio.google.com"
DEFAULT_USER_AGENT = "grpc-web-javascript/0.1"
DEFAULT_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:159.0) Gecko/20100101 Firefox/159.0"
)

BENEFIT_TIER_TO_NAME: dict[int, str] = {
    0: "Free",
    1: "Pro",
    2: "Ultra",
    3: "Plus",
}

BENEFIT_TIER_TO_HEADER: dict[str, str] = {
    "Pro": "TIER1",
    "Ultra": "TIER2",
    "Ultra_20X": "TIER2",
    "Plus": "TIER0",
}

_CANONICAL_TIERS: dict[str, str] = {
    "free": "Free",
    "tier0": "Free",
    "plus": "Plus",
    "ai plus": "Plus",
    "google ai plus": "Plus",
    "pro": "Pro",
    "tier1": "Pro",
    "ai pro": "Pro",
    "google ai pro": "Pro",
    "ultra": "Ultra",
    "tier2": "Ultra",
    "ai ultra": "Ultra",
    "google ai ultra": "Ultra",
    "ultra_20x": "Ultra_20X",
    "ultra 20x": "Ultra_20X",
    "ultra20x": "Ultra_20X",
}


def normalize_benefit_tier(tier: str | None) -> str:
    """Normalize benefit tier string into canonical name (Free / Plus / Pro / Ultra / Ultra_20X)."""
    if not tier:
        return "Free"
    return _CANONICAL_TIERS.get(tier.strip().lower(), "Free")


def _parse_tier_scalar(val: object) -> str | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return BENEFIT_TIER_TO_NAME.get(int(val))
    if isinstance(val, str):
        stripped = val.strip()
        if not stripped:
            return None
        if stripped.isdigit():
            return BENEFIT_TIER_TO_NAME.get(int(stripped))
        low = stripped.lower()
        if low in _CANONICAL_TIERS:
            return _CANONICAL_TIERS[low]
    return None


def _parse_bool_flag(val: object) -> bool | None:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(int(val))
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes"):
            return True
        if low in ("0", "false", "no"):
            return False
    return None


def parse_benefit_tier_details(raw_data: object) -> dict[str, object]:
    """解析 GetAiStudioBenefitTier 响应，同时提取订阅等级与试用/非付费标记。

    Google AI Studio 前端原型字段（已从官方生产 JS 实测对齐）：
    - Field 1 (index 0): benefitTier (0=Free, 1=Pro, 2=Ultra, 3=Plus)
    - Field 3 (index 2): isPaid (1/true=正式付费, 0/false=试用/免费赠送 Pro/Ultra)
    当 tier 为 Pro / Ultra 且 isPaid 明确为 0/false 时，判定为 is_trial=True。
    """
    if isinstance(raw_data, str):
        text = normalize_sparse_jspb(raw_data)
        try:
            raw_data = json.loads(text)
        except Exception:
            low = raw_data.strip().lower()
            is_trial_hint = ":trial" in low
            clean = normalize_benefit_tier(raw_data.split(":", 1)[0])
            return {
                "tier": clean,
                "is_trial": bool(
                    is_trial_hint and clean in ("Pro", "Ultra", "Ultra_20X")
                ),
            }

    if isinstance(raw_data, dict):
        parsed_tier = "Free"
        is_trial_hint = False
        for key in ("benefitTier", "benefit_tier", "tier", "g1Tier"):
            raw_val = raw_data.get(key)
            if isinstance(raw_val, str) and ":trial" in raw_val.lower():
                is_trial_hint = True
                raw_val = raw_val.split(":", 1)[0]
            parsed = _parse_tier_scalar(raw_val)
            if parsed is not None:
                parsed_tier = parsed
                break
        is_trial = False
        if parsed_tier in ("Pro", "Ultra", "Ultra_20X"):
            explicit_trial = _parse_bool_flag(
                raw_data.get("isTrial")
                if "isTrial" in raw_data
                else raw_data.get("is_trial")
            )
            explicit_paid = _parse_bool_flag(
                raw_data.get("isPaid")
                if "isPaid" in raw_data
                else raw_data.get("is_paid")
            )
            if explicit_trial is not None:
                is_trial = explicit_trial
            elif explicit_paid is not None:
                is_trial = not explicit_paid
            else:
                is_trial = is_trial_hint
        return {"tier": parsed_tier, "is_trial": is_trial}

    if not isinstance(raw_data, list) or not raw_data:
        return {"tier": "Free", "is_trial": False}

    arr: list[object] = raw_data
    first = arr[0]
    parsed = _parse_tier_scalar(first)
    # 兼容嵌套单层数组 [[1, null, 0]]
    if parsed is None and isinstance(first, list) and first:
        arr = first
        parsed = _parse_tier_scalar(arr[0])

    tier = parsed or "Free"
    is_trial = False
    if tier in ("Pro", "Ultra", "Ultra_20X") and len(arr) >= 3:
        is_paid = _parse_bool_flag(arr[2])
        if is_paid is False:
            is_trial = True
    return {"tier": tier, "is_trial": is_trial}


def parse_benefit_tier_response(raw_data: object) -> str:
    """解析 GetAiStudioBenefitTier 响应数组为标准权益名称 (Free / Pro / Ultra / Plus)。"""
    return str(parse_benefit_tier_details(raw_data).get("tier") or "Free")


def get_tier_header_value(
    tier: str | None, *, is_trial: bool = False
) -> str | None:
    """根据账号权益等级与试用状态返回官方对齐的 X-AIStudio-G1-Tier 请求头取值。"""
    if not tier:
        return None
    raw_str = str(tier).strip()
    trial_flag = bool(is_trial)
    if ":trial" in raw_str.lower():
        trial_flag = True
        raw_str = raw_str.split(":", 1)[0]
    clean = normalize_benefit_tier(raw_str)
    base = BENEFIT_TIER_TO_HEADER.get(clean)
    if not base:
        return None
    if trial_flag and clean in ("Pro", "Ultra", "Ultra_20X"):
        return f"{base}:TRIAL"
    return base


# 外部导入时过滤的遥测与设备绑定 Cookie。
DISCARDABLE_IMPORT_COOKIE_NAMES: frozenset[str] = frozenset(
    {
        "_ga",
        "_gid",
        "_gat",
        "_gcl_au",
        "1P_JAR",
        "DV",
        "AEC",
        "NID",
        "OSID",
        "__Secure-OSID",
    }
)

ACCOUNT_HOST_ONLY_COOKIES: frozenset[str] = frozenset(
    {
        "LSID",
        "__Host-1PLSID",
        "__Host-3PLSID",
        "__Host-GAPS",
        "ACCOUNT_CHOOSER",
    }
)

_ALLOWED_HOST_COOKIES: frozenset[str] = frozenset(
    {
        "__Host-1PLSID",
        "__Host-3PLSID",
    }
)

MINIMAL_COOKIE_WHITELIST: frozenset[str] = frozenset(
    {
        "SID",
        "HSID",
        "SSID",
        "APISID",
        "SAPISID",
        "__Secure-1PSID",
        "__Secure-3PSID",
        "__Secure-1PAPISID",
        "__Secure-3PAPISID",
        "__Secure-1PSIDTS",
        "__Secure-3PSIDTS",
        "SIDCC",
        "__Secure-1PSIDCC",
        "__Secure-3PSIDCC",
    }
)

ROTATE_COOKIE_WHITELIST: frozenset[str] = (
    MINIMAL_COOKIE_WHITELIST | ACCOUNT_HOST_ONLY_COOKIES
)

ROTATING_SESSION_COOKIE_NAMES: tuple[str, ...] = (
    "__Secure-1PSIDTS",
    "__Secure-3PSIDTS",
    "SIDCC",
    "__Secure-1PSIDCC",
    "__Secure-3PSIDCC",
)

# 导入前自检：每组内任意一个存在即视为通过（与 calculate_sapisid_hash 的取值顺序一致）
COOKIE_CHECK_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("SAPISID 鉴权", ("SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID", "APISID")),
    ("登录态 SID", ("SID", "__Secure-1PSID", "__Secure-3PSID")),
    ("XSSI 校验", ("HSID", "SSID")),
)


def check_login_cookies(cookies: dict[str, str]) -> dict[str, object]:
    """检查导入的 Cookie 是否具备调用 AI Studio 所需的核心登录字段。

    返回 ``{"ok": bool, "missing": [...], "recommended": [...], "has_rotating": bool}``。
    只在导入时做提示，不阻断导入（用户可能想先存着，稍后补 Cookie）。
    """
    missing: list[str] = []
    for label, names in COOKIE_CHECK_GROUPS:
        if not any(cookies.get(name) for name in names):
            missing.append(label)
    recommended = [
        name
        for name in ("__Secure-1PSIDTS", "__Secure-3PSID", "SIDCC")
        if not cookies.get(name)
    ]
    has_rotating = any(cookies.get(name) for name in ROTATING_SESSION_COOKIE_NAMES)
    return {
        "ok": not missing,
        "missing": missing,
        "recommended": recommended,
        "has_rotating": has_rotating,
    }


def filter_minimal_cookies(
    cookies: dict[str, str], *, include_account_host: bool = False
) -> dict[str, str]:
    """过滤保留核心鉴权 Cookie；默认排除 accounts.google.com 专属 Cookie。"""
    allowed = (
        ROTATE_COOKIE_WHITELIST if include_account_host else MINIMAL_COOKIE_WHITELIST
    )
    return {k: v for k, v in cookies.items() if k in allowed and v}


def compute_session_anchor(cookies: dict[str, str]) -> str:
    """提取浏览器会话锚点（用于识别同一窗口下的多登子账号 u/0..u/N）。"""
    if not cookies:
        return ""
    return (
        cookies.get("SAPISID")
        or cookies.get("__Secure-3PAPISID")
        or cookies.get("__Secure-1PAPISID")
        or cookies.get("SID")
        or cookies.get("__Secure-3PSID")
        or ""
    )


def apply_set_cookies(
    cookies: dict[str, str],
    set_cookie_headers: list[str] | tuple[str, ...],
) -> list[str]:
    """将 HTTP 响应 Set-Cookie 头合并至 cookies 字典，返回发生变更的 Cookie 名称列表。"""
    updated: list[str] = []
    if not set_cookie_headers:
        return updated
    for raw in set_cookie_headers:
        if not raw or not isinstance(raw, str):
            continue
        parts = [s.strip() for s in raw.split(";")]
        if not parts or not parts[0]:
            continue
        nv, attrs = parts[0], parts[1:]
        eq = nv.find("=")
        if eq <= 0:
            continue
        name = nv[:eq].strip()
        val = nv[eq + 1 :].strip()
        if not name or not val or val == "deleted":
            continue
        if name not in ROTATE_COOKIE_WHITELIST:
            continue
        attr_str = "; ".join(attrs)
        if re.search(r"domain=[^;]*gstatic\.com", attr_str, re.IGNORECASE):
            continue
        if re.search(r"expires=[^;]*19[789]\d", attr_str, re.IGNORECASE):
            continue
        if re.search(r"max-age\s*=\s*(?:0|-\d+)", attr_str, re.IGNORECASE):
            continue
        if cookies.get(name) != val:
            cookies[name] = val
            updated.append(name)
    return updated


def parse_raw_cookies(raw: object) -> dict[str, str]:
    """万能 Cookie 解析器，支持：
    1. JSON 数组（EditThisCookie / Cookie-Editor 导出：`[{"name": "...", "value": "..."}, ...]`）
    2. JSON 对象（`{"cookies": [...]}` 或 `{"cookies": {"k": "v"}}`）
    3. Netscape / curl 格式（7 列 Tab 分隔）
    4. HTTP 请求头格式（`Cookie: k1=v1; k2=v2` 或带换行的多行键值对）
    """
    parsed: dict[str, str] = {}
    if not raw:
        return parsed

    text = raw.strip() if isinstance(raw, str) else json.dumps(raw)

    if re.match(r"^cookie:\s*", text, re.IGNORECASE):
        text = re.sub(r"^cookie:\s*", "", text, flags=re.IGNORECASE)

    # 1. 尝试 JSON 格式
    if text.startswith(("{", "[")):
        try:
            obj = json.loads(text)
            if isinstance(obj, list):
                for item in obj:
                    if (
                        isinstance(item, dict)
                        and item.get("name")
                        and item.get("value") is not None
                    ):
                        k = str(item["name"]).strip()
                        v = str(item["value"]).strip()
                        if k and v:
                            parsed[k] = v
                if parsed:
                    return parsed
            elif isinstance(obj, dict):
                if isinstance(obj.get("cookie"), str):
                    text = obj["cookie"]
                elif isinstance(obj.get("cookies"), str):
                    text = obj["cookies"]
                elif isinstance(obj.get("cookies"), list):
                    for item in obj["cookies"]:
                        if (
                            isinstance(item, dict)
                            and item.get("name")
                            and item.get("value") is not None
                        ):
                            k = str(item["name"]).strip()
                            v = str(item["value"]).strip()
                            if k and v:
                                parsed[k] = v
                    if parsed:
                        return parsed
                elif isinstance(obj.get("cookies"), dict):
                    for k, v in obj["cookies"].items():
                        if k and v is not None:
                            parsed[str(k).strip()] = str(v).strip()
                    return parsed
                elif obj and all(
                    isinstance(k, str) and isinstance(v, str) for k, v in obj.items()
                ):
                    for k, v in obj.items():
                        if k.strip() and v.strip():
                            parsed[k.strip()] = v.strip()
                    if parsed:
                        return parsed
        except Exception:
            pass

    # 2. 按行与分号拆分解析
    lines = re.split(r"[\r\n;]+", text)
    ignored_keys = {
        "domain",
        "path",
        "expires",
        "samesite",
        "secure",
        "httponly",
        "priority",
        "hostonly",
    }

    for line in lines:
        trimmed = line.strip()
        if not trimmed:
            continue
        # Netscape Cookie 格式中 HttpOnly Cookie 行以 "#HttpOnly_" 开头，不能当作注释跳过
        if trimmed.lower().startswith("#httponly_"):
            trimmed = trimmed[len("#httponly_") :].strip()
        if not trimmed or trimmed.startswith("#"):
            continue

        # Netscape 7 列 Tab 分隔
        if "\t" in trimmed:
            cols = trimmed.split("\t")
            if len(cols) >= 7:
                k = cols[5].strip() if len(cols) > 5 else ""
                v = cols[6].strip() if len(cols) > 6 else ""
                if k and v and k.lower() not in ignored_keys:
                    parsed[k] = v
                continue

        # 标准 KV：name=value
        if "=" in trimmed:
            k, _, v = trimmed.partition("=")
            k = k.strip()
            v = v.strip()
            k = re.sub(r"^cookie:\s*", "", k, flags=re.IGNORECASE)
            if (v.startswith('"') and v.endswith('"')) or (
                v.startswith("'") and v.endswith("'")
            ):
                v = v[1:-1]
            if k and v and k.lower() not in ignored_keys:
                parsed[k] = v

    return parsed


def calculate_sapisid_hash(
    cookies: dict[str, str], origin: str = DEFAULT_ORIGIN
) -> str:
    """计算 Google SAPISIDHASH 鉴权头部。"""
    sapisid = (
        cookies.get("SAPISID")
        or cookies.get("__Secure-3PAPISID")
        or cookies.get("APISID")
        or ""
    )
    if not sapisid:
        return ""

    ts = int(time.time())

    def calc_hash(val: str) -> str:
        return hashlib.sha1(f"{ts} {val} {origin}".encode()).hexdigest()

    parts = [f"SAPISIDHASH {ts}_{calc_hash(sapisid)}"]
    one = cookies.get("__Secure-1PAPISID") or sapisid
    parts.append(f"SAPISID1PHASH {ts}_{calc_hash(one)}")
    three = cookies.get("__Secure-3PAPISID") or sapisid
    parts.append(f"SAPISID3PHASH {ts}_{calc_hash(three)}")
    return " ".join(parts)


def build_makersuite_headers(
    cookies: dict[str, str] | None = None,
    *,
    auth_user: str = "0",
    tier: str | None = None,
    is_trial: bool = False,
    include_visit_id: bool = False,
) -> dict[str, str]:
    """Build standard Google AI Studio MakerSuiteService RPC headers."""
    headers: dict[str, str] = {
        "Content-Type": "application/json+protobuf",
        "X-User-Agent": DEFAULT_USER_AGENT,
        "X-Goog-Api-Key": DEFAULT_API_KEY,
        "X-Goog-AuthUser": str(auth_user or "0"),
        "X-Goog-Ext-519733851-bin": DEFAULT_EXT_BIN,
        "Origin": DEFAULT_ORIGIN,
        "Referer": f"{DEFAULT_ORIGIN}/",
        "User-Agent": DEFAULT_BROWSER_USER_AGENT,
    }
    if include_visit_id:
        headers["X-AIStudio-Visit-Id"] = f"v1_{uuid.uuid4()}"
    tier_header = get_tier_header_value(tier, is_trial=is_trial)
    if tier_header:
        headers["X-AIStudio-G1-Tier"] = tier_header
    if cookies:
        auth_header = calculate_sapisid_hash(cookies)
        if auth_header:
            headers["Authorization"] = auth_header
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items() if v)
    return headers


def parse_cookie_string(
    raw: object, *, discard_transient: bool = True
) -> dict[str, object]:
    """将任意格式 Cookie 解析为持久化字典 `{"cookies": [{"name","value","domain"?}]}`。

    保留 ``domain`` 很重要：``LSID`` 这类**持久登录凭据**属于 ``accounts.google.com`` 域，
    丢了域信息就没法在浏览器里还原登录态，会话一旦被判废就再也救不回来。
    """
    cookie_dict = parse_raw_cookies(raw)
    domains = _extract_cookie_domains(raw)
    cookies: list[dict[str, str]] = []
    for name, value in cookie_dict.items():
        if name.startswith("__Host-") and name not in _ALLOWED_HOST_COOKIES:
            continue
        if discard_transient and (
            name in DISCARDABLE_IMPORT_COOKIE_NAMES
            or name.startswith(("_ga_", "_gcl_"))
        ):
            continue
        item: dict[str, str] = {"name": name, "value": value}
        domain = domains.get(name)
        if domain:
            item["domain"] = domain
        cookies.append(item)
    return {"cookies": cookies}


def _extract_cookie_domains(raw: object) -> dict[str, str]:
    """从 Cookie-Editor / storage_state 结构里取出每个 cookie 的 domain。"""
    result: dict[str, str] = {}
    try:
        data = raw if not isinstance(raw, str) else json.loads(raw)
    except Exception:
        return result
    items: list[object] = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        if isinstance(data.get("cookies"), list):
            items = data["cookies"]
        elif data.get("name"):
            items = [data]
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        domain = item.get("domain") or item.get("host_key") or item.get("hostOnly")
        if isinstance(name, str) and isinstance(domain, str) and domain:
            result[name] = domain
    return result


def invalidate_meta_cache(auth_file: str | Path | None = None) -> None:
    """Clear meta.json cache globally or for a specific auth_file / meta.json path."""
    with _CRED_CACHE_LOCK:
        if auth_file is None:
            _META_CACHE.clear()
        else:
            try:
                p = Path(auth_file).resolve()
                meta_path = p if p.name == "meta.json" else (p.parent / "meta.json")
                _META_CACHE.pop(meta_path, None)
            except Exception:
                _META_CACHE.clear()


def invalidate_auth_cookie_cache(auth_file: str | Path | None = None) -> None:
    """Clear cached auth.json cookies globally or for a specific path."""
    with _CRED_CACHE_LOCK:
        if auth_file is None:
            _AUTH_COOKIE_CACHE.clear()
        else:
            try:
                _AUTH_COOKIE_CACHE.pop(Path(auth_file).resolve(), None)
            except Exception:
                _AUTH_COOKIE_CACHE.clear()


def _read_meta_dict(auth_file: str | Path | None) -> dict[str, object]:
    """Read meta.json adjacent to auth_file with (mtime_ns, size) caching."""
    if not auth_file:
        return {}
    try:
        p = Path(auth_file).resolve()
        meta_path = p if p.name == "meta.json" else (p.parent / "meta.json")
        st = meta_path.stat()
        with _CRED_CACHE_LOCK:
            cached = _META_CACHE.get(meta_path)
            if (
                cached is not None
                and cached[0] == st.st_mtime_ns
                and cached[1] == st.st_size
            ):
                return cached[2]
        parsed = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            with _CRED_CACHE_LOCK:
                if len(_META_CACHE) > 512:
                    _META_CACHE.clear()
                _META_CACHE[meta_path] = (st.st_mtime_ns, st.st_size, parsed)
            return parsed
    except Exception:
        pass
    return {}


def get_auth_user_from_meta(auth_file: str | Path | None) -> str:
    """Read auth_user index from meta.json adjacent to auth_file."""
    meta = _read_meta_dict(auth_file)
    return str(meta.get("auth_user") or "0") if meta else "0"


def get_cookie_id_from_meta(auth_file: str | Path | None) -> str:
    """读取导入代际；旧版元数据缺少 cookie_id 时使用空串。"""
    meta = _read_meta_dict(auth_file)
    return str(meta.get("cookie_id") or "") if meta else ""


def get_tier_from_meta(auth_file: str | Path | None) -> str:
    """Read benefit tier from meta.json adjacent to auth_file."""
    meta = _read_meta_dict(auth_file)
    return normalize_benefit_tier(str(meta.get("tier") or "Free")) if meta else "Free"


def get_is_trial_from_meta(auth_file: str | Path | None) -> bool:
    """Read trial/non-paid subscription flag from meta.json adjacent to auth_file."""
    meta = _read_meta_dict(auth_file)
    if not meta:
        return False
    tier = normalize_benefit_tier(str(meta.get("tier") or "Free"))
    if tier not in ("Pro", "Ultra", "Ultra_20X"):
        return False
    return bool(meta.get("is_trial") or False)


def load_cookies_from_auth_file(auth_file: str | Path | None) -> dict[str, str]:
    """Read cookies from auth_file into a name-value dictionary with (mtime_ns, size) caching."""
    if not auth_file:
        return {}
    try:
        resolved = Path(auth_file).resolve()
        st = resolved.stat()
    except OSError:
        return {}
    with _CRED_CACHE_LOCK:
        cached = _AUTH_COOKIE_CACHE.get(resolved)
        if (
            cached is not None
            and cached[0] == st.st_mtime_ns
            and cached[1] == st.st_size
        ):
            return dict(cached[2])
    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
        cookies = data.get("cookies") or []
        parsed_map: dict[str, str] = {}
        if isinstance(cookies, list):
            parsed_map = {
                str(c.get("name") or ""): str(c.get("value") or "")
                for c in cookies
                if isinstance(c, dict) and c.get("name")
            }
        elif isinstance(cookies, dict):
            parsed_map = {str(k): str(v) for k, v in cookies.items() if k}
        with _CRED_CACHE_LOCK:
            if len(_AUTH_COOKIE_CACHE) > 512:
                _AUTH_COOKIE_CACHE.clear()
            _AUTH_COOKIE_CACHE[resolved] = (st.st_mtime_ns, st.st_size, parsed_map)
        return dict(parsed_map)
    except Exception as e:
        logger.warning("读取 Cookie 文件失败 (%s): %s", auth_file, e)
    return {}


def _extract_auth_user_from_url(url: str, fallback: str) -> str:
    m = re.search(r"/u/(\d{1,2})(?:/|$|\?)", str(url or ""))
    return m.group(1) if m else str(fallback or "0")


def _clean_html_email(raw: str) -> str:
    return raw.replace("&#64;", "@").replace("&amp;", "&").strip().lower()


def parse_emails_from_ogs_html(
    html_text: str, default_auth_user: str = "0"
) -> dict[str, str]:
    """从 Google OGS Widget 或 AI Studio HTML 中提取 u/{index} 对应的真实邮箱字典。"""
    mapping: dict[str, str] = {}
    if not html_text:
        return mapping
    # 优先提取显式带 data-au 的槽位（兼容同一标签内存在其他属性、单/双引号与任意属性顺序）
    for m in re.finditer(
        r"""<[^>]*?\bdata-au=["'](\d{1,2})["'][^>]*?\bdata-email=["']([^"'@\s]+(?:@|&#64;)[^"'\s]+)["']""",
        html_text,
        re.IGNORECASE,
    ):
        email = _clean_html_email(m.group(2))
        if "@" in email:
            mapping[m.group(1)] = email
    for m in re.finditer(
        r"""<[^>]*?\bdata-email=["']([^"'@\s]+(?:@|&#64;)[^"'\s]+)["'][^>]*?\bdata-au=["'](\d{1,2})["']""",
        html_text,
        re.IGNORECASE,
    ):
        email = _clean_html_email(m.group(1))
        if "@" in email:
            mapping[m.group(2)] = email
    # 仅在显式 data-au 未给出 default_auth_user 时，才用 oPEP7c 补齐主账号槽位
    default_key = str(default_auth_user or "0")
    if default_key not in mapping:
        m_primary = re.search(r'"oPEP7c"\s*:\s*"([^"@\s]+@[^"\s]+)"', html_text)
        if m_primary:
            mapping[default_key] = _clean_html_email(m_primary.group(1))
    return mapping


async def probe_account_emails_map(
    raw_or_dict: object,
    auth_user: str = "0",
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, str]:
    """通过 Google OneGoogleWidget / AI Studio 页面探测全部已登录子账号的邮箱映射。"""
    cookie_dict = (
        raw_or_dict
        if isinstance(raw_or_dict, dict)
        and all(isinstance(v, str) for v in raw_or_dict.values())
        else parse_raw_cookies(raw_or_dict)
    )
    if not cookie_dict:
        return {}

    import httpx

    from aistudio_api.config import settings

    u_index = str(auth_user or "0")
    # 严格过滤掉设备绑定与遥测 Cookie（OSID/AEC/NID/DV/__Host-GAPS 等），避免跨浏览器指纹触发 Google 风控
    minimal_cookies = filter_minimal_cookies(cookie_dict) or cookie_dict
    cookie_header = "; ".join(f"{k}={v}" for k, v in minimal_cookies.items())
    headers = {
        "User-Agent": DEFAULT_BROWSER_USER_AGENT,
        "Cookie": cookie_header,
    }

    async def _do_fetch(http_client: httpx.AsyncClient) -> dict[str, str]:
        resp = await http_client.get(
            f"https://ogs.google.com/u/{u_index}/widget/account",
            headers=headers,
        )
        if resp.status_code == 200:
            actual_u = _extract_auth_user_from_url(str(resp.url), u_index)
            emails = parse_emails_from_ogs_html(resp.text, actual_u)
            if emails:
                return emails
        resp_ai = await http_client.get(
            f"https://aistudio.google.com/u/{u_index}/prompts/new_chat",
            headers=headers,
        )
        if resp_ai.status_code == 200:
            actual_u = _extract_auth_user_from_url(str(resp_ai.url), u_index)
            return parse_emails_from_ogs_html(resp_ai.text, actual_u)
        return {}

    try:
        if client is not None:
            return await _do_fetch(client)
        from aistudio_api.infrastructure.gateway.ssl_context import (
            get_shared_ssl_context,
        )

        async with httpx.AsyncClient(
            timeout=8.0,
            proxy=settings.proxy_url,
            follow_redirects=True,
            verify=get_shared_ssl_context(http2=False),
        ) as new_client:
            return await _do_fetch(new_client)
    except Exception as e:
        logger.debug("探测子账号 u/%s 邮箱失败: %s", u_index, e)
    return {}


async def probe_account_email(
    raw_or_dict: object,
    auth_user: str = "0",
    *,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """探测单个指定 auth_user 的登录邮箱。"""
    u_index = str(auth_user or "0")
    emails_map = await probe_account_emails_map(
        raw_or_dict, auth_user=u_index, client=client
    )
    if u_index in emails_map:
        return emails_map[u_index]
    if u_index != "0":
        root_map = await probe_account_emails_map(
            raw_or_dict, auth_user="0", client=client
        )
        if u_index in root_map:
            return root_map[u_index]
    return None


async def probe_account_benefit_details(
    raw_or_dict: object,
    auth_user: str = "0",
    *,
    client: httpx.AsyncClient | None = None,
    default: str | None = "Free",
) -> dict[str, object]:
    """通过 GetAiStudioBenefitTier RPC 探测指定子账号的订阅权益等级与试用状态。"""
    fallback: dict[str, object] = {
        "tier": default,
        "is_trial": False if default is not None else None,
    }
    cookie_dict = (
        raw_or_dict
        if isinstance(raw_or_dict, dict)
        and all(isinstance(v, str) for v in raw_or_dict.values())
        else parse_raw_cookies(raw_or_dict)
    )
    if not cookie_dict:
        return fallback

    import httpx

    from aistudio_api.config import settings

    u_index = str(auth_user or "0")
    rpc_cookies = filter_minimal_cookies(cookie_dict) or cookie_dict
    headers = build_makersuite_headers(
        rpc_cookies,
        auth_user=u_index,
        include_visit_id=True,
    )
    tier_url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/GetAiStudioBenefitTier"
    try:
        if client is not None:
            resp = await client.post(tier_url, headers=headers, content="[]")
            if resp.status_code == 200:
                return parse_benefit_tier_details(resp.text)
            logger.warning(
                "探测子账号 u/%s 权益等级返回 HTTP %d: %s",
                u_index,
                resp.status_code,
                resp.text[:160],
            )
            return fallback
        from aistudio_api.infrastructure.gateway.ssl_context import (
            get_shared_ssl_context,
        )

        async with httpx.AsyncClient(
            timeout=10.0,
            proxy=settings.proxy_url,
            http2=True,
            verify=get_shared_ssl_context(http2=True),
        ) as new_cli:
            resp = await new_cli.post(tier_url, headers=headers, content="[]")
            if resp.status_code == 200:
                return parse_benefit_tier_details(resp.text)
            logger.warning(
                "探测子账号 u/%s 权益等级返回 HTTP %d: %s",
                u_index,
                resp.status_code,
                resp.text[:160],
            )
    except Exception as e:
        logger.warning("探测子账号 u/%s 权益等级失败: %s", u_index, e)
    return fallback


async def probe_account_benefit_tier(
    raw_or_dict: object,
    auth_user: str = "0",
    *,
    client: httpx.AsyncClient | None = None,
    default: str | None = "Free",
) -> str | None:
    """通过 GetAiStudioBenefitTier RPC 探测指定子账号的订阅权益等级。"""
    details = await probe_account_benefit_details(
        raw_or_dict,
        auth_user=auth_user,
        client=client,
        default=default,
    )
    tier = details.get("tier")
    return str(tier) if tier is not None else None


async def warmup_aistudio_session(
    cookies: dict[str, str],
    *,
    client: httpx.AsyncClient | None = None,
    user_agent: str | None = None,
) -> dict[str, object]:
    """带着 Cookie 访问 aistudio.google.com，接收 Google 下发的滚动凭据。

    与 ``probe_aistudio_session`` 的区别：这里会把响应里的 ``Set-Cookie`` 合并回
    ``cookies``（原地修改），并返回 ``{"ok", "status", "alive", "updated"}``。
    Google 的会话保活主要靠这种「持续有访问」来延后失效时间。
    """
    if not cookies:
        return {"ok": False, "status": 0, "alive": False, "updated": []}

    import httpx

    from aistudio_api.config import settings

    min_cookies = filter_minimal_cookies(cookies)
    if not min_cookies:
        return {"ok": False, "status": 0, "alive": False, "updated": []}
    header = "; ".join(f"{k}={v}" for k, v in min_cookies.items())
    headers = {
        "Cookie": header,
        "User-Agent": user_agent or DEFAULT_BROWSER_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    async def _do(http_client: httpx.AsyncClient) -> dict[str, object]:
        resp = await http_client.get(
            "https://aistudio.google.com/", headers=headers, follow_redirects=False
        )
        alive = True
        if 300 <= resp.status_code < 400:
            loc = resp.headers.get("location") or ""
            if re.search(r"/welcome\b|ServiceLogin|accounts\.google\.com", loc, re.I):
                alive = False
        updated = apply_set_cookies(cookies, resp.headers.get_list("set-cookie"))
        return {
            "ok": resp.status_code in (200, 204) or alive,
            "status": resp.status_code,
            "alive": alive,
            "updated": updated,
        }

    try:
        if client is not None:
            return await _do(client)
        from aistudio_api.infrastructure.gateway.ssl_context import (
            get_shared_ssl_context,
        )

        async with httpx.AsyncClient(
            timeout=15.0,
            proxy=settings.proxy_url,
            follow_redirects=False,
            verify=get_shared_ssl_context(http2=False),
        ) as new_client:
            return await _do(new_client)
    except Exception as exc:
        return {
            "ok": False,
            "status": 0,
            "alive": True,
            "updated": [],
            "error": str(exc),
        }


async def probe_aistudio_session(
    raw_or_dict: object,
    *,
    client: httpx.AsyncClient | None = None,
    user_agent: str | None = None,
) -> tuple[bool, str]:
    """探测 AI Studio 登录会话是否仍然存活。

    访问 https://aistudio.google.com/（不跟随重定向）：
    - 200 OK：会话存活 -> (True, "ok")
    - 302 跳转至 /welcome 或 ServiceLogin：会话已登出/失效 -> (False, "signed_out")
    - 其他状态或网络抖动：默认视为存活，避免误杀有效凭据。
    """
    cookie_dict = (
        raw_or_dict
        if isinstance(raw_or_dict, dict)
        and all(isinstance(v, str) for v in raw_or_dict.values())
        else parse_raw_cookies(raw_or_dict)
    )
    min_cookies = filter_minimal_cookies(cookie_dict)
    if not min_cookies:
        return False, "no_cookies"

    import httpx

    from aistudio_api.config import settings

    cookie_header = "; ".join(f"{k}={v}" for k, v in min_cookies.items())
    headers = {
        "Cookie": cookie_header,
        "User-Agent": user_agent or DEFAULT_BROWSER_USER_AGENT,
    }

    async def _do_probe(http_client: httpx.AsyncClient) -> tuple[bool, str]:
        resp = await http_client.get(
            "https://aistudio.google.com/",
            headers=headers,
            follow_redirects=False,
        )
        if 300 <= resp.status_code < 400:
            loc = resp.headers.get("location") or ""
            if re.search(
                r"/welcome\b|ServiceLogin|accounts\.google\.com", loc, re.IGNORECASE
            ):
                return False, "signed_out"
            return True, "redirect"
        if resp.status_code == 200:
            return True, "ok"
        return True, f"http_{resp.status_code}"

    try:
        if client is not None:
            return await _do_probe(client)
        from aistudio_api.infrastructure.gateway.ssl_context import (
            get_shared_ssl_context,
        )

        async with httpx.AsyncClient(
            timeout=10.0,
            proxy=settings.proxy_url,
            follow_redirects=False,
            verify=get_shared_ssl_context(http2=False),
        ) as new_client:
            return await _do_probe(new_client)
    except Exception as e:
        return True, f"probe_error:{e}"


async def rotate_google_cookies(
    cookies: dict[str, str],
    *,
    client: httpx.AsyncClient | None = None,
    user_agent: str | None = None,
    timeout: float = 15.0,
) -> dict[str, object]:
    """调用 accounts.google.com/RotateCookies 刷新短效滚动凭据 (__Secure-1PSIDTS / SIDCC)。

    若调用成功，原地更新传入的 cookies 字典并返回 {"ok": True, "status": 200, "updated": [...]}。
    """
    if not cookies:
        return {"ok": False, "status": 0, "updated": []}

    has_rotation_seed = any(
        cookies.get(k)
        for k in (
            "LSID",
            "__Host-1PLSID",
            "__Host-3PLSID",
            "__Secure-1PSIDTS",
            "__Secure-3PSIDTS",
        )
    )
    if not has_rotation_seed:
        return {"ok": False, "status": 0, "updated": [], "skipped": "missing_seed"}

    import httpx

    from aistudio_api.config import settings

    rotate_cookies_map = filter_minimal_cookies(cookies, include_account_host=True)
    cookie_header = "; ".join(f"{k}={v}" for k, v in rotate_cookies_map.items())
    if not cookie_header:
        return {"ok": False, "status": 0, "updated": []}

    effective_ua = user_agent or DEFAULT_BROWSER_USER_AGENT
    headers = {
        "Cookie": cookie_header,
        "User-Agent": effective_ua,
        "Content-Type": "application/json",
        "Origin": "https://accounts.google.com",
        "Referer": "https://accounts.google.com/RotateCookiesPage",
    }
    body = '[null,"-1234567890",0]'

    async def _do_rotate(http_client: httpx.AsyncClient) -> dict[str, object]:
        resp = await http_client.post(
            "https://accounts.google.com/RotateCookies",
            headers=headers,
            content=body,
        )
        set_cookies = resp.headers.get_list("set-cookie")
        updated = apply_set_cookies(cookies, set_cookies)
        return {
            "ok": resp.status_code == 200,
            "status": resp.status_code,
            "updated": updated,
        }

    try:
        if client is not None:
            return await _do_rotate(client)
        from aistudio_api.infrastructure.gateway.ssl_context import (
            get_shared_ssl_context,
        )

        async with httpx.AsyncClient(
            timeout=timeout,
            proxy=settings.proxy_url,
            verify=get_shared_ssl_context(http2=False),
        ) as new_client:
            return await _do_rotate(new_client)
    except Exception as e:
        logger.debug("请求 RotateCookies 失败: %s", e)
        return {"ok": False, "status": 0, "updated": [], "error": str(e)}


async def probe_google_accounts_infinite(
    raw_or_dict: object,
    *,
    max_fails_in_a_row: int = 1,
    max_accounts: int = 20,
    fallback_emails_map: dict[str, str] | None = None,
) -> list[dict[str, object]]:
    """一路向下探测多账号登录索引（u/0, u/1, u/2...），直到探测失败为止。

    Raises:
        AccountProbeError: 发生网络/代理异常，或上游返回非预期 HTTP 状态。全部返回 401 的
            正常会话失效仍返回空列表，避免把“Cookie 过期”误报成“代理故障”。
    """
    cookie_dict = (
        raw_or_dict
        if isinstance(raw_or_dict, dict)
        and all(isinstance(v, str) for v in raw_or_dict.values())
        else parse_raw_cookies(raw_or_dict)
    )
    if not cookie_dict:
        return []

    import httpx

    from aistudio_api.config import settings

    valid_accounts: list[dict[str, object]] = []
    proxy_url = settings.proxy_url
    proxy_label = proxy_url or "直连/TUN"
    last_rpc_error: str | None = None
    last_unexpected_status: int | None = None

    auth_user_idx = 0
    consecutive_failures = 0
    try:
        from aistudio_api.infrastructure.gateway.ssl_context import (
            get_shared_ssl_context,
        )

        async with httpx.AsyncClient(
            timeout=10.0,
            proxy=proxy_url,
            verify=get_shared_ssl_context(http2=False),
        ) as client:
            try:
                emails_map = await probe_account_emails_map(
                    cookie_dict, auth_user="0", client=client
                )
            except Exception as e:
                emails_map = {}
                logger.warning(
                    "探活子账号 u/0 邮箱请求异常（当前代理：%s）：%s",
                    proxy_label,
                    e,
                )
            if isinstance(fallback_emails_map, dict):
                for fb_u, fb_em in fallback_emails_map.items():
                    fb_u_str = str(fb_u or "").strip()
                    fb_em_str = str(fb_em or "").strip().lower()
                    if (
                        re.fullmatch(r"\d{1,2}", fb_u_str)
                        and "@" in fb_em_str
                        and fb_u_str not in emails_map
                    ):
                        emails_map[fb_u_str] = fb_em_str
            limit_accounts = max(1, min(50, int(max_accounts)))
            while auth_user_idx < limit_accounts:
                u_index = str(auth_user_idx)
                headers = build_makersuite_headers(
                    cookie_dict,
                    auth_user=u_index,
                    include_visit_id=True,
                )
                url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/ListModels"
                try:
                    resp = await client.post(url, headers=headers, content="[]")
                    # 200 (OK) 与 400 (Bad Request on param but authed) 表示此账号 Session 存在；
                    # 401/403 不再视为有效登录账号，防止全员返回 403 时无限探测并误入大量无效槽位。
                    if resp.status_code in (200, 400):
                        consecutive_failures = 0
                        detected_tier = "Free"
                        detected_is_trial = False
                        tier_url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/GetAiStudioBenefitTier"
                        try:
                            tier_resp = await client.post(
                                tier_url, headers=headers, content="[]"
                            )
                            if tier_resp.status_code == 200:
                                tier_details = parse_benefit_tier_details(
                                    tier_resp.text
                                )
                                detected_tier = str(tier_details.get("tier") or "Free")
                                detected_is_trial = bool(
                                    tier_details.get("is_trial") or False
                                )
                        except Exception:
                            pass
                        detected_email = emails_map.get(u_index)
                        if not detected_email:
                            try:
                                extra_map = await probe_account_emails_map(
                                    cookie_dict, auth_user=u_index, client=client
                                )
                                emails_map.update(extra_map)
                                detected_email = emails_map.get(u_index)
                            except Exception:
                                pass
                        valid_accounts.append(
                            {
                                "auth_user": u_index,
                                "status_code": resp.status_code,
                                "name": f"Google Account (u/{u_index})",
                                "email": detected_email,
                                "tier": detected_tier,
                                "is_trial": detected_is_trial,
                            }
                        )
                        logger.info(
                            "探活子账号 u/%s 成功: 状态码=%d, 邮箱=%s, 等级=%s%s",
                            u_index,
                            resp.status_code,
                            mask_email(detected_email) if detected_email else "无",
                            detected_tier,
                            " (试用)" if detected_is_trial else "",
                        )
                    elif resp.status_code == 401:
                        consecutive_failures += 1
                        logger.debug("子账号 u/%s 未授权 (HTTP 401)", u_index)
                    elif resp.status_code == 403:
                        # 单个子账号可能是未开通 AI Studio 的组织/企业号：跳过该序号继续探测后续 u/N，
                        # 不增加 consecutive_failures，仅靠 limit_accounts 上限防止死循环。
                        last_unexpected_status = 403
                        logger.warning(
                            "子账号 u/%s 返回 HTTP 403（可能未开通 AI Studio 或无权限），已跳过继续探测后续序号",
                            u_index,
                        )
                    else:
                        consecutive_failures += 1
                        last_unexpected_status = resp.status_code
                        logger.warning(
                            "子账号 u/%s 探活返回非预期 HTTP %d（当前代理：%s），"
                            "请检查该端口是否真的是 HTTP/SOCKS 代理",
                            u_index,
                            resp.status_code,
                            proxy_label,
                        )
                except Exception as e:
                    consecutive_failures += 1
                    last_rpc_error = f"{type(e).__name__}: {e}"
                    logger.warning(
                        "子账号 u/%s 探活网络异常（当前代理：%s）：%s",
                        u_index,
                        proxy_label,
                        e,
                    )

                if consecutive_failures >= max_fails_in_a_row:
                    break

                auth_user_idx += 1
    except AccountProbeError:
        raise
    except Exception as e:
        raise AccountProbeError(
            f"账号探活失败（当前代理：{proxy_label}）：{type(e).__name__}: {e}"
        ) from e

    if not valid_accounts:
        if last_rpc_error:
            raise AccountProbeError(
                f"账号探活失败（当前代理：{proxy_label}）：{last_rpc_error}"
            )
        if last_unexpected_status is not None:
            raise AccountProbeError(
                f"账号探活失败（当前代理：{proxy_label}）：上游返回非预期 HTTP "
                f"{last_unexpected_status}，请检查代理端口是否指向真实的 HTTP/SOCKS 代理"
            )
    return valid_accounts
