"""实时调用活动表：记录每笔请求的完整时间轴、首包/总耗时、路由模型、账号与 token 明细。

用途与控制台「实时调用记录」面板对应：

- ``set_request_context()`` 在 HTTP 入口登记收到请求时间、路径、客户端 IP、API Key 标签与原始模型名；
- ``begin()`` 在请求进入模型调用时登记一条「进行中」记录（前端可显示实时并发数与实时等待耗时）；
- ``mark_account()`` / ``mark_upstream_start()`` / ``mark_first_token()`` / ``add_event()`` 记录各阶段时间节点；
- ``finish()`` 在拿到响应/异常后补齐结果、结束原因、token、生成速度与完整耗时；
- ``snapshot()`` 返回当前进行中的数量 + 最近若干条历史（按时间倒序）。

记录只放内存（环形缓冲），重启即清空；历史 token 汇总仍由 rotator 负责。
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections import deque
from contextvars import ContextVar, Token
from typing import Any

_CAPACITY = max(20, min(2000, int(os.getenv("AISTUDIO_ACTIVITY_BUFFER", "200") or 200)))
_STALE_SECONDS = 600.0
_MAX_EVENTS_PER_ENTRY = 20

_entries: deque[dict[str, Any]] = deque(maxlen=_CAPACITY)
_by_id: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()
_active_count = 0
_protocol: ContextVar[str] = ContextVar("aistudio_protocol", default="gemini")
_current_entry_id: ContextVar[str | None] = ContextVar(
    "aistudio_activity_entry_id", default=None
)
_request_meta: ContextVar[dict[str, Any] | None] = ContextVar(
    "aistudio_activity_request_meta", default=None
)


def _fmt_hms(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts))


def _fmt_hms_ms(ts: float) -> str:
    ms = round((ts - int(ts)) * 1000)
    sec = int(ts)
    if ms >= 1000:
        sec += 1
        ms -= 1000
    return f"{time.strftime('%H:%M:%S', time.localtime(sec))}.{ms:03d}"


def _fmt_full_ms(ts: float) -> str:
    ms = round((ts - int(ts)) * 1000)
    sec = int(ts)
    if ms >= 1000:
        sec += 1
        ms -= 1000
    return f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(sec))}.{ms:03d}"


def mask_api_key(token: str | None, note: str | None = None) -> str | None:
    """将 API Key 转为安全的展示标签（优先备注名，否则仅保留前后脱敏片段）。"""
    clean_note = (note or "").strip()
    clean_tok = (token or "").strip()
    if clean_note:
        return clean_note[:40]
    if not clean_tok:
        return None
    if len(clean_tok) <= 10:
        return f"{clean_tok[:3]}***"
    return f"{clean_tok[:6]}...{clean_tok[-4:]}"


def set_protocol(protocol: str) -> None:
    """由路由层声明当前请求走的是哪套协议（gemini / openai）。"""
    _protocol.set(protocol or "gemini")


def current_protocol() -> str:
    return _protocol.get() or "gemini"


def current_entry_id() -> str | None:
    return _current_entry_id.get()


def current_request_context() -> dict[str, Any]:
    """返回当前请求上下文的浅拷贝，便于在 StreamingResponse 构造阶段同步捕获。"""
    return dict(_request_meta.get() or {})


def normalize_client_ip(raw: str | None) -> str | None:
    """规范化客户端 IP：剥离端口与 IPv6 映射前缀，本地回环统一归一化为 127.0.0.1。"""
    if not raw:
        return None
    text = str(raw).strip().strip('"').strip("'")
    if not text:
        return None
    # 处理 [IPv6]:port 或 [IPv6]
    if text.startswith("["):
        end = text.find("]")
        if end > 1:
            text = text[1:end].strip()
    elif text.count(":") == 1 and "." in text:
        # IPv4:port
        host_part, port_part = text.rsplit(":", 1)
        if port_part.isdigit():
            text = host_part.strip()
    if text.lower() == "localhost":
        return "127.0.0.1"
    # 剥离 IPv6 zone id（如 fe80::1%eth0）
    zone_stripped = text.split("%", 1)[0]
    try:
        import ipaddress

        ip_obj = ipaddress.ip_address(zone_stripped)
        if isinstance(ip_obj, ipaddress.IPv6Address):
            if ip_obj.ipv4_mapped is not None:
                ip_obj = ip_obj.ipv4_mapped
            elif ip_obj.is_loopback:
                return "127.0.0.1"
        if isinstance(ip_obj, ipaddress.IPv4Address) and str(ip_obj) == "127.0.0.1":
            return "127.0.0.1"
        return str(ip_obj)[:64]
    except ValueError:
        return text[:64]


# 仅供自动化测试注入（tests/conftest.py）；正式运行恒为空，避免外部伪造 "testclient" 之类的来源名冒充本机。
_TEST_PEER_NAMES: frozenset[str] = frozenset()

_CONTAINER_NETS_TTL = 60.0
_container_nets_cache: tuple[float, tuple[Any, ...]] = (0.0, ())


def _parse_proc_net_route(text: str) -> tuple[Any, ...]:
    """从 /proc/net/route 解析本容器直连的 IPv4 子网（Gateway 为 0 的非默认路由）。"""
    import ipaddress

    nets: list[Any] = []
    for line in text.splitlines()[1:]:
        cols = line.split()
        if len(cols) < 8 or cols[0] == "lo" or cols[2] != "00000000":
            continue
        try:
            dest = int.from_bytes(bytes.fromhex(cols[1]), "little")
            mask = int.from_bytes(bytes.fromhex(cols[7]), "little")
            if not mask:
                continue
            nets.append(
                ipaddress.ip_network(
                    f"{ipaddress.IPv4Address(dest)}/{ipaddress.IPv4Address(mask)}",
                    strict=False,
                )
            )
        except ValueError:
            continue
    return tuple(nets)


def _is_docker_bridge_ip(addr: Any) -> bool:
    """容器内运行时，只把本容器所在网桥子网视作可信反代（局域网其它设备直连时不得伪造转发头）。"""
    global _container_nets_cache
    from pathlib import Path

    # network_mode: host 时容器直接看到宿主机网卡，此时“直连子网”就是真实局域网，绝不能信任
    if not Path("/.dockerenv").exists() or Path("/sys/class/net/docker0").exists():
        return False
    if not addr.is_private:
        return False
    now = time.monotonic()
    stamp, nets = _container_nets_cache
    if not stamp or now - stamp > _CONTAINER_NETS_TTL:
        try:
            with Path("/proc/net/route").open(encoding="ascii", errors="ignore") as fh:
                nets = _parse_proc_net_route(fh.read())
        except OSError:
            nets = ()
        _container_nets_cache = (now, nets)
    return any(addr.version == net.version and addr in net for net in nets)


def _is_trusted_proxy_ip(peer_ip: str | None) -> bool:
    """判断直连 TCP 对端是否属于显式配置的可信反向代理（仅信 AISTUDIO_TRUSTED_PROXIES，用于 Host/Proto 信任边界）。"""
    if not peer_ip:
        return False
    extra = os.getenv("AISTUDIO_TRUSTED_PROXIES", "").strip()
    if not extra or extra.lower() in ("none", "off", "false", "0"):
        return False
    import ipaddress

    try:
        addr = ipaddress.ip_address(peer_ip)
    except ValueError:
        return False
    for item in extra.split(","):
        tok = item.strip()
        if not tok:
            continue
        try:
            if "/" in tok:
                net = ipaddress.ip_network(tok, strict=False)
                if addr.version == net.version and addr in net:
                    return True
            elif addr == ipaddress.ip_address(tok):
                return True
        except ValueError:
            continue
    return False


def _is_trusted_ip_forward_peer(peer_ip: str | None) -> bool:
    """判断直连 TCP 对端是否允许解析 X-Forwarded-For / X-Real-IP / X-Forwarded-Proto。

    安全策略：
    - 显式配置 AISTUDIO_TRUSTED_PROXIES 时严格按配置判断（设为 none / off 可连本机回环与容器网桥一并禁用）；
    - 未配置（或为空）时：
      1) 默认信任本机回环（127.0.0.1 / ::1），让同机运行的 cloudflared / frpc / Nginx / Caddy 正常工作；
      2) 若当前确实运行在 Docker 桥接容器内（存在 /.dockerenv 且非 network_mode: host），同时默认信任
         本容器直连私有网桥子网（_is_docker_bridge_ip），避免宿主机/同网桥反代导致所有访客撞成同一个
         172.x 触发误锁 429 或 HTTPS 反代 CSRF 403；
      3) 绝不默认信任宿主机局域网或公网直连 IP。
    """
    if not peer_ip:
        return False
    raw_env = os.getenv("AISTUDIO_TRUSTED_PROXIES")
    if raw_env is not None and raw_env.strip():
        return _is_trusted_proxy_ip(peer_ip)
    if _is_loopback_ip(peer_ip):
        return True
    import ipaddress

    try:
        addr = ipaddress.ip_address(peer_ip)
    except ValueError:
        return False
    return _is_docker_bridge_ip(addr)


def _is_loopback_ip(ip_str: str | None) -> bool:
    if not ip_str:
        return False
    if ip_str == "127.0.0.1":
        return True
    import ipaddress

    try:
        return ipaddress.ip_address(ip_str).is_loopback
    except ValueError:
        return False


_LAN_PRIVATE_V4_NETS: tuple[Any, ...] = ()
_LAN_PRIVATE_V6_NETS: tuple[Any, ...] = ()


def _get_lan_private_nets() -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    global _LAN_PRIVATE_V4_NETS, _LAN_PRIVATE_V6_NETS
    if not _LAN_PRIVATE_V4_NETS:
        import ipaddress

        _LAN_PRIVATE_V4_NETS = (
            ipaddress.IPv4Network("10.0.0.0/8"),
            ipaddress.IPv4Network("172.16.0.0/12"),
            ipaddress.IPv4Network("192.168.0.0/16"),
            ipaddress.IPv4Network("169.254.0.0/16"),
        )
        _LAN_PRIVATE_V6_NETS = (
            ipaddress.IPv6Network("fc00::/7"),
            ipaddress.IPv6Network("fe80::/10"),
        )
    return _LAN_PRIVATE_V4_NETS, _LAN_PRIVATE_V6_NETS


def _is_lan_private_ip(ip_str: str | None) -> bool:
    """严格判断是否为标准局域网私网 IP（仅 RFC1918 / ULA / Link-Local），避免 Python is_private 误放保留网段，并排除回环与容器 Docker 网桥。"""
    if not ip_str:
        return False
    import ipaddress

    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if addr.is_loopback or addr.is_multicast or addr.is_unspecified:
        return False
    if _is_docker_bridge_ip(addr):
        return False
    v4_nets, v6_nets = _get_lan_private_nets()
    if isinstance(addr, ipaddress.IPv4Address):
        return any(addr in net for net in v4_nets)
    return any(addr in net for net in v6_nets)


def _ip_from_forward_headers(headers: Any) -> str | None:
    """按 X-Forwarded-For → X-Real-IP → Forwarded 的顺序取真实来源（仅在直连对端可信时调用）。"""

    def _pick(hops: list[str]) -> str | None:
        # 从右向左跳过可信代理，取最右侧首个不可信 IP，防止客户端在最前面伪造 127.0.0.1
        for hop in reversed(hops):
            if not _is_trusted_ip_forward_peer(hop):
                return hop
        return hops[0] if hops else None

    def _clean(raw: str) -> str | None:
        norm = normalize_client_ip(raw)
        return norm if norm and norm.lower() != "unknown" else None

    xff = (headers.get("x-forwarded-for") or "").strip()
    if xff:
        picked = _pick([ip for part in xff.split(",") if (ip := _clean(part))])
        if picked:
            return picked

    xri = _clean(headers.get("x-real-ip") or "")
    if xri:
        return xri

    fwd_hops: list[str] = []
    for item in (headers.get("forwarded") or "").split(","):
        for kv in item.split(";"):
            k, sep, v = kv.strip().partition("=")
            if sep and k.strip().lower() == "for" and (ip := _clean(v)):
                fwd_hops.append(ip)
    return _pick(fwd_hops)


def extract_client_ip(request: Any) -> str | None:
    """安全提取客户端真实 IP：仅当直连 TCP 对端属于可信代理/隧道时才解析转发头，杜绝公网直连伪造 127.0.0.1。"""
    if request is None:
        return None
    client = getattr(request, "client", None)
    raw_peer = getattr(client, "host", None) if client is not None else None
    peer_ip = normalize_client_ip(str(raw_peer)) if raw_peer else None

    # 非可信代理直连（例如公网扫描器直连 VPS 端口）：严禁采信客户端自带的任何转发头！
    if not _is_trusted_ip_forward_peer(peer_ip):
        return peer_ip

    headers = getattr(request, "headers", None)
    if headers is None:
        return peer_ip

    forwarded_ip = _ip_from_forward_headers(headers)
    # 仅在管理员显式设置 AISTUDIO_TRUST_CF_HEADERS=1 时采信 Cloudflare 转发头，绝不因缺省 XFF 而隐式采信 CF-Ray/CF-Connecting-IP
    trust_cf = os.getenv("AISTUDIO_TRUST_CF_HEADERS", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    if trust_cf:
        for hdr in ("cf-connecting-ip", "true-client-ip"):
            norm = normalize_client_ip(headers.get(hdr) or "")
            if norm and not _is_loopback_ip(norm):
                return norm

    return forwarded_ip or peer_ip


# 出现以下任一请求头，说明请求经过了反向代理 / 隧道 / CDN，而不是本机浏览器直接访问
_PROXY_HINT_HEADERS: tuple[str, ...] = (
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-forwarded-port",
    "x-forwarded-server",
    "x-real-ip",
    "x-client-ip",
    "x-original-host",
    "forwarded",
    "via",
    "cdn-loop",
    "cf-ray",
    "cf-connecting-ip",
    "true-client-ip",
)
# 无法辨认真实来源（经过反代但没有可用的转发头）时使用的占位值；它不是合法 IP，永远不会命中白名单
UNKNOWN_CLIENT_IP = "unknown"


def is_local_hostname(host_header: str | None) -> bool:
    """Host 头是否指向本机地址（挡住 DNS 重绑定，以及透传域名的反向代理）。"""
    text = str(host_header or "").strip().lower()
    if not text:
        return False
    if text.startswith("["):
        host = text[1:].partition("]")[0]
    else:
        host = text.rsplit(":", 1)[0] if text.count(":") == 1 else text
    host = host.rstrip(".")
    if host in ("localhost", "0.0.0.0") or host.endswith(".localhost"):
        return True
    extra = os.getenv("AISTUDIO_LOCAL_HOSTNAMES", "")
    if host in {x.strip().lower() for x in extra.split(",") if x.strip()}:
        return True
    return _is_loopback_ip(host)


def is_local_or_lan_hostname(host_header: str | None) -> bool:
    """Host 头是否指向本机地址或局域网私网 IP / .local / .lan 主机名（严防公网域名反代透传与 DNS 重绑定）。"""
    if is_local_hostname(host_header):
        return True
    text = str(host_header or "").strip().lower()
    if not text:
        return False
    if text.startswith("["):
        host = text[1:].partition("]")[0]
    else:
        host = text.rsplit(":", 1)[0] if text.count(":") == 1 else text
    host = host.rstrip(".")
    if not host:
        return False
    if host.endswith((".local", ".lan")):
        return True
    return _is_lan_private_ip(host)


def is_direct_local_request(request: Any) -> bool:
    """是否为“本机程序直接访问本机地址”。

    免密模式只对这种请求开放。仅凭对端是 127.0.0.1 并不够：同机的 Nginx / frp / 隧道转发外网请求时，
    对端同样是 127.0.0.1；恶意网页也能通过 DNS 重绑定让浏览器访问 127.0.0.1。
    """
    client = getattr(request, "client", None)
    peer = str(getattr(client, "host", None) or "")
    if peer not in _TEST_PEER_NAMES and not _is_loopback_ip(normalize_client_ip(peer)):
        return False
    headers = getattr(request, "headers", None)
    if headers is None:
        return False
    if any(headers.get(name) for name in _PROXY_HINT_HEADERS):
        return False
    # 浏览器与常见 SDK 只用 HTTP/1.1 及以上；Nginx 的 proxy_pass 默认用 HTTP/1.0 且不带任何来源头
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict) and str(scope.get("http_version") or "") == "1.0":
        return False
    return is_local_hostname(headers.get("host"))


def is_direct_lan_or_local_request(request: Any) -> bool:
    """是否为“本机或局域网设备直接连接”（严格排除公网、反向代理、内网穿透隧道与公网域名）。"""
    if is_direct_local_request(request):
        return True
    client = getattr(request, "client", None)
    raw_peer = str(getattr(client, "host", None) or "")
    peer_ip = normalize_client_ip(raw_peer) if raw_peer else None
    if not _is_lan_private_ip(peer_ip):
        return False
    headers = getattr(request, "headers", None)
    if headers is None:
        return False
    if any(headers.get(name) for name in _PROXY_HINT_HEADERS):
        return False
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict) and str(scope.get("http_version") or "") == "1.0":
        return False
    return is_local_or_lan_hostname(headers.get("host"))


def resolve_access_ip(request: Any) -> str:
    """权限判断专用的来源 IP：看起来是本机、但其实经过了代理的请求一律视为来源不明。"""
    client_ip = extract_client_ip(request) or UNKNOWN_CLIENT_IP
    if _is_loopback_ip(client_ip) and not is_direct_local_request(request):
        return UNKNOWN_CLIENT_IP
    return client_ip


def _safe_utf8_str(value: Any) -> str | None:
    """清理孤立 UTF-16 代理项（例如半个 emoji），避免 JSONResponse 序列化永久 500。"""
    if value is None:
        return None
    text = str(value)
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-8", errors="replace").decode("utf-8")


def set_request_context(
    *,
    received_at: float | None = None,
    path: str | None = None,
    method: str | None = None,
    client_ip: str | None = None,
    api_key_label: str | None = None,
    requested_model: str | None = None,
    protocol: str | None = None,
    reset: bool = False,
) -> Token[dict[str, Any] | None]:
    """登记/合并当前 HTTP 请求上下文，供后续 ``begin()`` 继承精确的收包时间与来源信息。"""
    base = {} if reset else dict(_request_meta.get() or {})
    if received_at is not None:
        base["received_at"] = float(received_at)
    if path is not None:
        base["path"] = _safe_utf8_str(path)
    if method is not None:
        base["method"] = _safe_utf8_str(method)
    if client_ip is not None:
        base["client_ip"] = _safe_utf8_str(client_ip)
    if api_key_label is not None:
        base["api_key_label"] = _safe_utf8_str(api_key_label)
    if requested_model is not None:
        base["requested_model"] = _safe_utf8_str(requested_model)
    if protocol is not None:
        base["protocol"] = _safe_utf8_str(protocol)
        _protocol.set(_safe_utf8_str(protocol) or "gemini")
    return _request_meta.set(base)


def reset_request_context(token: Token[dict[str, Any] | None]) -> None:
    """恢复上一层请求上下文（用于 HTTP 中间件 finally）。"""
    try:
        _request_meta.reset(token)
    except Exception:
        _request_meta.set(None)


def _append_event_locked(
    entry: dict[str, Any],
    *,
    stage: str,
    detail: str = "",
    ts: float | None = None,
) -> None:
    events: list[dict[str, Any]] = entry.setdefault("events", [])
    if len(events) >= _MAX_EVENTS_PER_ENTRY:
        return
    event_ts = float(ts if ts is not None else time.time())
    base_ts = float(entry.get("received_at") or entry.get("ts") or event_ts)
    offset_ms = round(max(0.0, (event_ts - base_ts) * 1000.0), 1)
    events.append(
        {
            "ts": event_ts,
            "time": _fmt_hms_ms(event_ts),
            "offset_ms": offset_ms,
            "stage": _safe_utf8_str(stage) or "",
            "detail": (_safe_utf8_str(detail) or "")[:240],
        }
    )


def begin(
    *,
    model: str | None,
    mode: str | None = None,
    stream: bool = False,
    protocol: str | None = None,
    thinking: str | None = None,
    account_id: str | None = None,
    account_email: str | None = None,
    auth_user: str | None = None,
    requested_model: str | None = None,
    message_count: int | None = None,
    path: str | None = None,
    client_ip: str | None = None,
    api_key_label: str | None = None,
    received_at: float | None = None,
) -> str:
    """登记一条进行中的调用，返回记录 id。"""
    global _active_count
    entry_id = f"req_{secrets.token_hex(6)}"
    now = time.time()
    req_meta = _request_meta.get() or {}

    eff_received = float(
        received_at if received_at is not None else (req_meta.get("received_at") or now)
    )
    if eff_received > now:
        eff_received = now
    eff_protocol = (
        protocol or req_meta.get("protocol") or current_protocol() or "gemini"
    )
    eff_path = path if path is not None else req_meta.get("path")
    eff_method = req_meta.get("method")
    eff_ip = client_ip if client_ip is not None else req_meta.get("client_ip")
    eff_key = (
        api_key_label if api_key_label is not None else req_meta.get("api_key_label")
    )
    eff_req_model = requested_model or req_meta.get("requested_model") or model
    eff_mode = mode or ("stream" if stream else "sync")

    entry: dict[str, Any] = {
        "id": entry_id,
        "ts": eff_received,
        "received_at": eff_received,
        "time": _fmt_hms(eff_received),
        "received_time": _fmt_hms_ms(eff_received),
        "received_full_time": _fmt_full_ms(eff_received),
        "protocol": _safe_utf8_str(eff_protocol),
        "method": _safe_utf8_str(eff_method),
        "path": _safe_utf8_str(eff_path),
        "client_ip": _safe_utf8_str(eff_ip),
        "api_key_label": _safe_utf8_str(eff_key),
        "requested_model": _safe_utf8_str(eff_req_model),
        "model": _safe_utf8_str(model),
        "mode": _safe_utf8_str(eff_mode),
        "thinking": _safe_utf8_str(thinking),
        "stream": bool(stream),
        "message_count": int(message_count) if message_count is not None else None,
        "attempts": 1,
        "account_id": _safe_utf8_str(account_id),
        "account_email": _safe_utf8_str(account_email),
        "auth_user": _safe_utf8_str(auth_user),
        "status": "active",
        "http_status": None,
        "finish_reason": None,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "reasoning_tokens": 0,
        "cached_tokens": 0,
        "cache_hit_percent": 0.0,
        "cache_replay_hit": False,
        "total_tokens": 0,
        "upstream_started_at": None,
        "upstream_started_time": None,
        "first_token_at": None,
        "first_token_time": None,
        "first_token_kind": None,
        "finished_at": None,
        "finished_time": None,
        "finished_full_time": None,
        "prepare_ms": None,
        "sign_ms": None,
        "pre_sign_ms": None,
        "sign_pool_state": None,
        "upstream_wait_ms": None,
        "ttft_ms": None,
        "generation_ms": None,
        "duration_ms": None,
        "elapsed_ms": 0.0,
        "tokens_per_sec": None,
        "tokens_per_sec_basis": None,
        "error": None,
        "events": [],
    }

    init_detail_parts: list[str] = []
    if eff_path:
        init_detail_parts.append(str(eff_path))
    if message_count is not None:
        init_detail_parts.append(f"{int(message_count)} 条消息")
    if eff_req_model and model and eff_req_model != model:
        init_detail_parts.append(f"请求 {eff_req_model}")
    _append_event_locked(
        entry,
        stage="收到请求",
        detail=" · ".join(init_detail_parts) or f"{eff_protocol} · {eff_mode}",
        ts=eff_received,
    )

    with _lock:
        _entries.append(entry)
        _by_id[entry_id] = entry
        _active_count += 1
        while len(_by_id) > _CAPACITY * 2:
            oldest = next(iter(_by_id))
            _by_id.pop(oldest, None)
    _current_entry_id.set(entry_id)
    return entry_id


def set_thinking(entry_id: str | None, thinking: str | None) -> None:
    """更新指定调用记录的思考强度。"""
    if not entry_id or not thinking:
        return
    with _lock:
        entry = _by_id.get(entry_id)
        if entry is not None:
            prev = entry.get("thinking")
            entry["thinking"] = thinking
            if prev and prev != thinking:
                _append_event_locked(
                    entry,
                    stage="思考档位调整",
                    detail=f"{prev} -> {thinking}",
                )


def update_current_thinking(thinking: str | None) -> None:
    """更新当前请求上下文关联调用记录的思考强度（例如降级或归一化之后）。"""
    set_thinking(_current_entry_id.get(), thinking)


def mark_account(
    entry_id: str | None = None,
    *,
    account_id: str | None = None,
    account_email: str | None = None,
    auth_user: str | None = None,
    attempt: int | None = None,
    note: str | None = None,
) -> None:
    """登记或更新本次请求实际命中的账号与尝试次数。"""
    eid = entry_id or _current_entry_id.get()
    if not eid:
        return
    with _lock:
        entry = _by_id.get(eid)
        if entry is None:
            return
        prev_acc = entry.get("account_email") or entry.get("account_id")
        if account_id:
            entry["account_id"] = account_id
        if account_email:
            entry["account_email"] = account_email
        if auth_user is not None:
            entry["auth_user"] = auth_user
        if attempt is not None and attempt > 0:
            entry["attempts"] = max(int(entry.get("attempts") or 1), int(attempt))
        curr_acc = entry.get("account_email") or entry.get("account_id")
        if curr_acc and (curr_acc != prev_acc or (attempt and attempt > 1)):
            stage = "切换账号重试" if (attempt and attempt > 1) else "分配账号"
            detail = curr_acc
            if auth_user is not None:
                detail = f"{detail} (u/{auth_user})"
            if attempt and attempt > 1:
                detail = f"第 {attempt} 次尝试 · {detail}"
            if note:
                detail = f"{detail} · {note}"
            _append_event_locked(entry, stage=stage, detail=detail)


def mark_upstream_start(
    entry_id: str | None = None,
    *,
    model: str | None = None,
    attempt: int | None = None,
    note: str | None = None,
    sign_ms: float | None = None,
    sign_pool_state: str | None = None,
) -> None:
    """记录完成鉴权/WAA签名、开始向上游发送请求的时刻。"""
    eid = entry_id or _current_entry_id.get()
    if not eid:
        return
    now = time.time()
    with _lock:
        entry = _by_id.get(eid)
        if entry is None:
            return
        if model:
            entry["model"] = model
        if attempt is not None and attempt > 0:
            entry["attempts"] = max(int(entry.get("attempts") or 1), int(attempt))
        if entry.get("upstream_started_at") is None:
            entry["upstream_started_at"] = now
            entry["upstream_started_time"] = _fmt_hms_ms(now)
            base_ts = float(entry.get("received_at") or entry.get("ts") or now)
            prep_ms = round(max(0.0, (now - base_ts) * 1000.0), 1)
            entry["prepare_ms"] = prep_ms
            if sign_ms is not None:
                clean_sign = round(max(0.0, min(prep_ms, float(sign_ms))), 1)
                entry["sign_ms"] = clean_sign
                entry["pre_sign_ms"] = round(max(0.0, prep_ms - clean_sign), 1)
            if sign_pool_state:
                entry["sign_pool_state"] = str(sign_pool_state)
            stage = "发送上游请求"
        else:
            stage = f"重试上游请求 (#{entry['attempts']})"
        detail_parts: list[str] = []
        if model:
            detail_parts.append(str(model).removeprefix("models/"))
        if entry.get("prepare_ms") is not None and stage == "发送上游请求":
            prep_txt = f"准备/签名 {entry['prepare_ms']:.0f} ms"
            if entry.get("sign_ms") is not None:
                pool_map = {"hot": "热签", "cold": "冷启动", "cached": "缓存签名"}
                pool_label = pool_map.get(
                    str(entry.get("sign_pool_state") or ""), "签名"
                )
                pre_ms = float(entry.get("pre_sign_ms") or 0.0)
                if pre_ms >= 50.0:
                    prep_txt += f"（前序准备 {pre_ms:.0f} ms + {pool_label} {entry['sign_ms']:.0f} ms）"
                else:
                    prep_txt += f"（{pool_label} {entry['sign_ms']:.0f} ms）"
            detail_parts.append(prep_txt)
        if note:
            detail_parts.append(note)
        _append_event_locked(
            entry,
            stage=stage,
            detail=" · ".join(detail_parts),
            ts=now,
        )


def _infer_first_token_kind(
    kind: str | None, detail: str | None, *, is_stream: bool
) -> str:
    norm = (kind or "").strip().lower()
    if norm in ("thinking", "body", "complete"):
        return norm
    text = (detail or "").strip()
    if "思考" in text:
        return "thinking"
    if "完整响应" in text or not is_stream:
        return "complete"
    if "正文" in text or "首包" in text:
        return "body"
    return "body" if is_stream else "complete"


def mark_first_token(
    entry_id: str | None = None,
    *,
    detail: str | None = None,
    kind: str | None = None,
) -> None:
    """记录首次收到上游响应（流式首包或非流式返回）的时刻（幂等，只记首次）。"""
    eid = entry_id or _current_entry_id.get()
    if not eid:
        return
    now = time.time()
    with _lock:
        entry = _by_id.get(eid)
        if entry is None or entry.get("first_token_at") is not None:
            return
        entry["first_token_at"] = now
        entry["first_token_time"] = _fmt_hms_ms(now)
        entry["first_token_kind"] = _infer_first_token_kind(
            kind, detail, is_stream=bool(entry.get("stream"))
        )
        base_ts = float(entry.get("received_at") or entry.get("ts") or now)
        ttft_ms = round(max(0.0, (now - base_ts) * 1000.0), 1)
        entry["ttft_ms"] = ttft_ms
        if entry.get("prepare_ms") is not None:
            entry["upstream_wait_ms"] = round(
                max(0.0, ttft_ms - float(entry["prepare_ms"])), 1
            )
        label = detail or ("首包到达" if entry.get("stream") else "上游响应返回")
        _append_event_locked(
            entry,
            stage="首次响应",
            detail=f"{label}（距收包 {ttft_ms:.0f} ms）",
            ts=now,
        )


def add_event(
    stage: str,
    detail: str = "",
    *,
    entry_id: str | None = None,
) -> None:
    """向当前（或指定）请求的时间轴追加一个可读里程碑。"""
    eid = entry_id or _current_entry_id.get()
    if not eid:
        return
    with _lock:
        entry = _by_id.get(eid)
        if entry is None:
            return
        _append_event_locked(entry, stage=stage, detail=detail)


def finish(
    entry_id: str | None,
    *,
    status: str = "ok",
    http_status: int | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    reasoning_tokens: int | None = None,
    cached_tokens: int | None = None,
    cache_replay_hit: bool | None = None,
    total_tokens: int | None = None,
    error: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
    finish_reason: str | None = None,
    account_id: str | None = None,
    account_email: str | None = None,
    auth_user: str | None = None,
) -> None:
    """补齐调用结果、token、生成速度与完整耗时。"""
    global _active_count
    if not entry_id:
        return
    if _current_entry_id.get() == entry_id:
        _current_entry_id.set(None)
    with _lock:
        entry = _by_id.get(entry_id)
        if entry is None:
            return
        was_stale_aborted = bool(entry.get("_stale_aborted"))
        if entry["status"] != "active" and not was_stale_aborted:
            return
        now = time.time()
        base_ts = float(entry.get("received_at") or entry.get("ts") or now)
        duration_ms = round(max(0.0, (now - base_ts) * 1000.0), 1)

        entry["status"] = status
        if was_stale_aborted:
            entry.pop("_stale_aborted", None)
            if status == "ok" and not error:
                entry["error"] = None
        entry["finished_at"] = now
        entry["finished_time"] = _fmt_hms_ms(now)
        entry["finished_full_time"] = _fmt_full_ms(now)
        entry["duration_ms"] = duration_ms
        entry["elapsed_ms"] = duration_ms

        first_ts = entry.get("first_token_at")
        if first_ts is not None:
            entry["generation_ms"] = round(
                max(0.0, (now - float(first_ts)) * 1000.0), 1
            )
        elif status == "ok":
            # 若上游成功但未显式打首包（如极短同步调用），默认把首包时间视同完成时间
            entry["first_token_at"] = now
            entry["first_token_time"] = _fmt_hms_ms(now)
            entry["ttft_ms"] = duration_ms
            entry["generation_ms"] = 0.0

        if http_status is not None:
            entry["http_status"] = int(http_status)
        if finish_reason:
            entry["finish_reason"] = str(finish_reason)
        if prompt_tokens:
            entry["prompt_tokens"] = int(prompt_tokens)
        if completion_tokens:
            entry["completion_tokens"] = int(completion_tokens)
        if reasoning_tokens:
            entry["reasoning_tokens"] = int(reasoning_tokens)
        if cached_tokens:
            entry["cached_tokens"] = int(cached_tokens)
        if cache_replay_hit is not None:
            entry["cache_replay_hit"] = bool(cache_replay_hit)
        p_tok = int(entry.get("prompt_tokens") or 0)
        c_tok = int(entry.get("cached_tokens") or 0)
        if p_tok > 0 and c_tok > 0:
            entry["cache_hit_percent"] = round(min(100.0, (c_tok / p_tok) * 100.0), 1)
        entry["total_tokens"] = int(
            total_tokens
            or (entry["prompt_tokens"] or 0) + (entry["completion_tokens"] or 0)
        )

        # 生成速度：确保分子（总下行 Token，含思考 + 正文）与分母时间窗口口径一致：
        # 1) 断连缓存回放命中无真实上游生成，不统计虚假速率；
        # 2) 非流式 / 假流式 / 完整响应，或「存在静默思考 Token 但首包不是思考首包」时，
        #    思考阶段实际发生在首包到达之前（upstream_wait_ms 内），分母必须用「发往上游 → 请求结束」
        #    （不含本地签名/准备耗时，但覆盖全部思考与出字），避免把 200 秒思考塞进 0.3 秒正文尾段算成几万 tok/s；
        # 3) 真流式若遇代理/上游整包缓冲在最后极短瞬间冲刷（等待耗时远大于出字尾段且瞬时值 > 600 tok/s），
        #    同样回退到上游总生成耗时计算综合速率。
        out_tokens = int(entry["completion_tokens"] or 0)
        reasoning_tok = int(entry.get("reasoning_tokens") or 0)
        if out_tokens > 0 and not entry.get("cache_replay_hit"):
            up_start_ts = entry.get("upstream_started_at")
            upstream_total_ms = (
                round(max(0.0, (now - float(up_start_ts)) * 1000.0), 1)
                if up_start_ts is not None
                else duration_ms
            )
            if upstream_total_ms <= 0.0:
                upstream_total_ms = duration_ms
            gen_ms_raw = entry.get("generation_ms")
            gen_ms = float(gen_ms_raw) if gen_ms_raw is not None else 0.0
            wait_ms_raw = entry.get("upstream_wait_ms")
            wait_ms = (
                float(wait_ms_raw)
                if wait_ms_raw is not None
                else max(0.0, upstream_total_ms - gen_ms)
            )
            first_kind = str(entry.get("first_token_kind") or "").lower()
            is_complete_like = (
                not bool(entry.get("stream"))
                or first_kind == "complete"
                or str(entry.get("mode") or "") in ("同步", "假流式", "抗截断", "sync")
            )
            has_silent_thinking = reasoning_tok > 0 and first_kind != "thinking"
            is_buffered_burst = (
                gen_ms >= 50.0
                and upstream_total_ms > gen_ms
                and wait_ms >= gen_ms * 4.0
                and (out_tokens / (gen_ms / 1000.0)) > 600.0
            )
            use_upstream_total = (
                is_complete_like
                or has_silent_thinking
                or is_buffered_burst
                or gen_ms < 50.0
            )
            if use_upstream_total:
                denom_ms = upstream_total_ms
                basis = "upstream_with_thinking" if reasoning_tok > 0 else "upstream"
            else:
                denom_ms = gen_ms
                basis = "generation"
            if denom_ms >= 50.0:
                entry["tokens_per_sec"] = round(out_tokens / (denom_ms / 1000.0), 1)
                entry["tokens_per_sec_basis"] = basis

        if error:
            entry["error"] = (_safe_utf8_str(error) or "")[:500]
        if model:
            entry["model"] = _safe_utf8_str(model)
        if thinking is not None:
            entry["thinking"] = _safe_utf8_str(thinking)
        if account_id:
            entry["account_id"] = _safe_utf8_str(account_id)
        if account_email:
            entry["account_email"] = _safe_utf8_str(account_email)
        if auth_user is not None:
            entry["auth_user"] = _safe_utf8_str(auth_user)

        if status == "ok":
            fin_parts = [f"HTTP {entry['http_status'] or 200}"]
            if entry.get("finish_reason"):
                fin_parts.append(str(entry["finish_reason"]))
            if entry["total_tokens"]:
                fin_parts.append(f"共 {entry['total_tokens']:,} tok")
            if entry.get("cached_tokens"):
                pct = entry.get("cache_hit_percent")
                pct_txt = f" ({pct}%)" if pct else ""
                fin_parts.append(
                    f"缓存命中 {int(entry['cached_tokens']):,} tok{pct_txt}"
                )
            _append_event_locked(
                entry,
                stage="请求完成",
                detail=" · ".join(fin_parts),
                ts=now,
            )
        elif status == "aborted":
            _append_event_locked(
                entry,
                stage="请求中断",
                detail=str(error or "客户端断开或取消"),
                ts=now,
            )
        else:
            err_prefix = (
                f"HTTP {entry['http_status']} · " if entry.get("http_status") else ""
            )
            _append_event_locked(
                entry,
                stage="请求失败",
                detail=f"{err_prefix}{error or '未知错误'}",
                ts=now,
            )

        if not was_stale_aborted:
            _active_count = max(0, _active_count - 1)


def _sweep_stale() -> None:
    """客户端断开等情况下没走 finish 的记录，超时后标成中断，避免并发数一直挂着。"""
    global _active_count
    now = time.time()
    with _lock:
        for entry in _entries:
            if entry["status"] != "active":
                continue
            base_ts = float(entry.get("received_at") or entry["ts"])
            if now - base_ts < _STALE_SECONDS:
                continue
            entry["status"] = "aborted"
            entry["_stale_aborted"] = True
            entry["error"] = "客户端断开或超时未完成"
            entry["finished_at"] = now
            entry["finished_time"] = _fmt_hms_ms(now)
            entry["finished_full_time"] = _fmt_full_ms(now)
            dur = round(max(0.0, (now - base_ts) * 1000.0), 1)
            entry["duration_ms"] = dur
            entry["elapsed_ms"] = dur
            _append_event_locked(
                entry,
                stage="超时中断",
                detail="客户端断开或超时未完成",
                ts=now,
            )
            _active_count = max(0, _active_count - 1)


def snapshot(limit: int = 100) -> dict[str, Any]:
    """当前进行中数量 + 最近调用记录（倒序），进行中条目附带实时 elapsed_ms。"""
    _sweep_stale()
    now = time.time()
    with _lock:
        raw_items = list(_entries)[::-1][: max(1, min(500, limit))]
        items: list[dict[str, Any]] = []
        for e in raw_items:
            copied = {
                k: (_safe_utf8_str(v) if isinstance(v, str) else v)
                for k, v in e.items()
            }
            copied["events"] = [
                {
                    ek: (_safe_utf8_str(ev_v) if isinstance(ev_v, str) else ev_v)
                    for ek, ev_v in ev.items()
                }
                for ev in (e.get("events") or ())
            ]
            if copied.get("status") == "active":
                base_ts = float(copied.get("received_at") or copied.get("ts") or now)
                copied["elapsed_ms"] = round(max(0.0, (now - base_ts) * 1000.0), 1)
            items.append(copied)

        active = sum(1 for e in _entries if e["status"] == "active")
        ok = sum(1 for e in _entries if e["status"] == "ok")
        failed = sum(1 for e in _entries if e["status"] == "error")
        aborted = sum(1 for e in _entries if e["status"] == "aborted")
        durations = [
            float(e["duration_ms"]) for e in _entries if e["duration_ms"] is not None
        ]
        ttfts = [float(e["ttft_ms"]) for e in _entries if e.get("ttft_ms") is not None]
        cached_requests = sum(
            1 for e in _entries if int(e.get("cached_tokens") or 0) > 0
        )
        total_cached_tokens = sum(int(e.get("cached_tokens") or 0) for e in _entries)
        return {
            "active": active,
            "capacity": _CAPACITY,
            "items": items,
            "totals": {
                "ok": ok,
                "error": failed,
                "aborted": aborted,
                "avg_ms": round(sum(durations) / len(durations), 1) if durations else 0,
                "avg_ttft_ms": round(sum(ttfts) / len(ttfts), 1) if ttfts else 0,
                "cached_requests": cached_requests,
                "total_cached_tokens": total_cached_tokens,
            },
        }


def active_count() -> int:
    _sweep_stale()
    with _lock:
        return sum(1 for e in _entries if e["status"] == "active")


def clear() -> int:
    global _active_count
    with _lock:
        count = len(_entries)
        _entries.clear()
        _by_id.clear()
        _active_count = 0
    return count


__all__ = [
    "active_count",
    "add_event",
    "begin",
    "clear",
    "current_entry_id",
    "current_protocol",
    "current_request_context",
    "extract_client_ip",
    "finish",
    "mark_account",
    "mark_first_token",
    "mark_upstream_start",
    "mask_api_key",
    "reset_request_context",
    "set_protocol",
    "set_request_context",
    "set_thinking",
    "snapshot",
    "update_current_thinking",
]
