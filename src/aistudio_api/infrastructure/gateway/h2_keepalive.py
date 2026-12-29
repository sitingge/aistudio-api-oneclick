"""TCP SO_KEEPALIVE options and isolated httpcore HTTP/2 PING keepalive patch."""

from __future__ import annotations

import os
import socket
import struct
import time

import httpcore

from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("h2_keepalive")

# 上游长思考/长工具调用无数据时，默认每 50s 发送一次端到端 HTTP/2 PING 帧（低于常见代理/NAT 的 60s~120s 空闲超时，
# 同时 10 分钟仅约 11 次、15 分钟最多 16 次，远低于 Google GFE 的 ~23 次 too_many_pings 断连阈值）。
# 单次静默等待（未收到 HEADERS/DATA 业务帧）默认最多连续发送 16 次 HTTP/2 PING，达到上限后交由底层 TCP SO_KEEPALIVE 维持；
# 收到真实响应头或数据帧后计数自动清零。
# 可通过环境变量 AISTUDIO_H2_PING_INTERVAL（秒，<=0 关闭）、AISTUDIO_H2_MAX_SILENT_PINGS（次数，<=0 关闭或 unlimited 不限）
# 和 AISTUDIO_TCP_KEEPALIVE（1/0）排障调整。
H2_PING_INTERVAL_SECONDS = 50.0
H2_MAX_SILENT_PINGS = 16
_h2_ping_installed = False


def _tcp_keepalive_enabled() -> bool:
    raw = (os.getenv("AISTUDIO_TCP_KEEPALIVE") or "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def _h2_ping_interval_seconds() -> float:
    raw = (os.getenv("AISTUDIO_H2_PING_INTERVAL") or "").strip().lower()
    if not raw:
        return H2_PING_INTERVAL_SECONDS
    if raw in ("0", "false", "off", "no"):
        return 0.0
    try:
        val = float(raw)
        return val if val > 0.0 else 0.0
    except ValueError:
        return H2_PING_INTERVAL_SECONDS


def _h2_max_silent_pings() -> int | None:
    """返回单次静默等待期间允许连续发送的 HTTP/2 PING 次数上限；None 表示不限，0 表示禁用。"""
    raw = (os.getenv("AISTUDIO_H2_MAX_SILENT_PINGS") or "").strip().lower()
    if not raw:
        return H2_MAX_SILENT_PINGS
    if raw in ("unlimited", "none", "inf", "infinite"):
        return None
    if raw in ("0", "false", "off", "no"):
        return 0
    try:
        val = int(raw)
        if val < 0:
            return None
        return val
    except ValueError:
        return H2_MAX_SILENT_PINGS


def _build_keepalive_socket_options() -> list[tuple[int, int, int]]:
    """Build portable TCP SO_KEEPALIVE socket options for long-lived streams."""
    if not _tcp_keepalive_enabled():
        return []
    opts: list[tuple[int, int, int]] = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    keepidle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(
        socket, "TCP_KEEPALIVE", None
    )
    if isinstance(keepidle, int):
        opts.append((socket.IPPROTO_TCP, keepidle, 30))
    keepintvl = getattr(socket, "TCP_KEEPINTVL", None)
    if isinstance(keepintvl, int):
        opts.append((socket.IPPROTO_TCP, keepintvl, 10))
    keepcnt = getattr(socket, "TCP_KEEPCNT", None)
    if isinstance(keepcnt, int):
        opts.append((socket.IPPROTO_TCP, keepcnt, 6))
    return opts


def _install_http2_ping_keepalive() -> None:
    """Install RFC 9113 HTTP/2 PING keepalive into httpcore.AsyncHTTP2Connection.

    httpcore uses hyper-h2 but never emits HTTP/2 PING frames during long silent
    reads (such as deep thinking or large buffered tool calls >120s), causing
    proxies, TUNs, NATs, and Google GFE to drop idle tunnels with silent hangs
    or RemoteProtocolError. Slicing network reads at H2_PING_INTERVAL_SECONDS
    and sending a PING frame through the TLS stream under `_write_lock` resets
    application-layer idle timers end-to-end without background tasks or
    thread-safety hazards.
    """
    global _h2_ping_installed
    if _h2_ping_installed:
        return
    try:
        from httpcore._async import http2 as hc_http2
    except Exception as exc:
        logger.warning(
            "无法加载 httpcore._async.http2，跳过 HTTP/2 PING 保活补丁: %s", exc
        )
        return

    conn_cls = getattr(hc_http2, "AsyncHTTP2Connection", None)
    if conn_cls is None:
        logger.warning(
            "httpcore (%s) 缺少 AsyncHTTP2Connection，跳过 HTTP/2 PING 保活补丁",
            getattr(httpcore, "__version__", "unknown"),
        )
        _h2_ping_installed = True
        return
    if getattr(conn_cls, "_aistudio_h2_ping_installed", False):
        _h2_ping_installed = True
        return

    try:
        import h2.events as _h2_events

        business_event_types: tuple[type[object], ...] = tuple(
            ev_cls
            for ev_cls in (
                getattr(_h2_events, "ResponseReceived", None),
                getattr(_h2_events, "InformationalResponseReceived", None),
                getattr(_h2_events, "DataReceived", None),
                getattr(_h2_events, "TrailersReceived", None),
                getattr(_h2_events, "StreamEnded", None),
                getattr(_h2_events, "StreamReset", None),
            )
            if isinstance(ev_cls, type)
        )
    except Exception:
        business_event_types = ()

    orig_read_incoming = getattr(conn_cls, "_read_incoming_data", None)
    orig_receive_events = getattr(conn_cls, "_receive_events", None)

    def _request_extensions_dict(request: httpcore.Request) -> dict[str, object] | None:
        ext = getattr(request, "extensions", None)
        return ext if isinstance(ext, dict) else None

    async def _receive_events_with_stream_tracking(
        self: object, request: httpcore.Request, stream_id: int | None = None
    ) -> None:
        ext = _request_extensions_dict(request)
        if ext is not None and stream_id is not None:
            ext["_aistudio_stream_id"] = stream_id
        assert callable(orig_receive_events)
        await orig_receive_events(self, request, stream_id)  # type: ignore[misc]
        # 仅当本流确实收到了自己的业务事件，才清除该请求的静默计时起点；其他流收包不影响本流超时
        if ext is not None and stream_id is not None:
            events_map = getattr(self, "_events", None)
            if isinstance(events_map, dict) and events_map.get(stream_id):
                ext.pop("_aistudio_silent_since", None)

    async def _read_incoming_data_with_ping(
        self: object, request: httpcore.Request
    ) -> list[object]:
        ping_interval = _h2_ping_interval_seconds()
        max_silent_pings = _h2_max_silent_pings()
        if (ping_interval <= 0.0 or max_silent_pings == 0) and callable(
            orig_read_incoming
        ):
            return await orig_read_incoming(self, request)  # type: ignore[misc]

        ext = _request_extensions_dict(request)
        timeouts = ext.get("timeout", {}) if ext is not None else {}
        if not isinstance(timeouts, dict):
            timeouts = {}
        total_timeout = timeouts.get("read")
        write_timeout = timeouts.get("write", 30.0)

        read_exc = getattr(self, "_read_exception", None)
        if read_exc is not None:
            raise read_exc

        # 按单请求维度追踪静默起点与 deadline，彻底消除多路复用下跨流超时污染：
        # 新流发出 HEADERS 不会重置旧流超时，短超时流也不会继承连接此前已累积的静默时长。
        if total_timeout is not None:
            silent_since = (
                ext.get("_aistudio_silent_since") if ext is not None else None
            )
            if not isinstance(silent_since, (int, float)):
                silent_since = time.monotonic()
                if ext is not None:
                    ext["_aistudio_silent_since"] = silent_since
            deadline: float | None = float(silent_since) + float(total_timeout)
        else:
            deadline = None

        ping_seq = int(getattr(self, "_aistudio_ping_seq", 0))

        try:
            while True:
                silent_pings = int(getattr(self, "_aistudio_silent_pings", 0))
                can_send_ping = (
                    max_silent_pings is None or silent_pings < max_silent_pings
                )
                if not can_send_ping and not getattr(
                    self, "_aistudio_silent_cap_logged", False
                ):
                    self._aistudio_silent_cap_logged = True  # type: ignore[attr-defined]
                    logger.debug(
                        "HTTP/2 静默等待已达到最大连续 PING 次数上限(%d次)，后续交由 TCP SO_KEEPALIVE 维持连接以避免触发上游 too_many_pings",
                        max_silent_pings,
                    )

                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise httpcore.ReadTimeout("Timed out reading HTTP/2 stream")
                    slice_timeout: float | None = (
                        min(remaining, ping_interval) if can_send_ping else remaining
                    )
                else:
                    slice_timeout = ping_interval if can_send_ping else None

                try:
                    data = await self._network_stream.read(  # type: ignore[attr-defined]
                        self.READ_NUM_BYTES,  # type: ignore[attr-defined]
                        slice_timeout,
                    )
                except httpcore.ReadTimeout:
                    if not can_send_ping:
                        raise
                    if deadline is not None and time.monotonic() >= deadline:
                        raise
                    if (
                        getattr(self, "_connection_terminated", None) is not None
                        or getattr(self, "_write_exception", None) is not None
                    ):
                        raise
                    ping_seq += 1
                    self._aistudio_ping_seq = ping_seq  # type: ignore[attr-defined]
                    self._aistudio_silent_pings = silent_pings + 1  # type: ignore[attr-defined]
                    opaque = struct.pack("!Q", ping_seq & 0xFFFFFFFFFFFFFFFF)
                    try:
                        async with self._write_lock:  # type: ignore[attr-defined]
                            self._h2_state.ping(opaque)  # type: ignore[attr-defined]
                            outgoing = self._h2_state.data_to_send()  # type: ignore[attr-defined]
                            if outgoing:
                                await self._network_stream.write(  # type: ignore[attr-defined]
                                    outgoing, write_timeout
                                )
                    except Exception as write_exc:
                        self._write_exception = write_exc  # type: ignore[attr-defined]
                        raise
                    continue

                if data == b"":
                    raise httpcore.RemoteProtocolError("Server disconnected")
                break
        except httpcore.ReadTimeout as exc:
            # 多路复用存在其他并发流时，单流的短读超时仅终止当前流，不误杀整条连接上的健康流；
            # 若底层已出现写错误或无其他并发流，则按 httpcore 语义标记连接异常。
            events_map = getattr(self, "_events", None)
            has_other_streams = isinstance(events_map, dict) and len(events_map) > 1
            if (
                not has_other_streams
                or getattr(self, "_write_exception", None) is not None
            ):
                self._read_exception = exc  # type: ignore[attr-defined]
                self._connection_error = True  # type: ignore[attr-defined]
            if ext is not None:
                ext.pop("_aistudio_silent_since", None)
            raise exc
        except Exception as exc:
            self._read_exception = exc  # type: ignore[attr-defined]
            self._connection_error = True  # type: ignore[attr-defined]
            raise exc

        events = list(self._h2_state.receive_data(data))  # type: ignore[attr-defined]
        if business_event_types and any(
            isinstance(ev, business_event_types) for ev in events
        ):
            # 仅收到真实业务帧才清零连接级静默 PING 计数（防 GFE too_many_pings）；PING ACK 绝不清零
            self._aistudio_silent_pings = 0  # type: ignore[attr-defined]
            self._aistudio_silent_cap_logged = False  # type: ignore[attr-defined]
            if ext is not None:
                req_stream_id = ext.get("_aistudio_stream_id")
                if req_stream_id is None or any(
                    isinstance(ev, business_event_types)
                    and getattr(ev, "stream_id", None) == req_stream_id
                    for ev in events
                ):
                    ext.pop("_aistudio_silent_since", None)
        return events

    conn_cls._read_incoming_data = _read_incoming_data_with_ping  # type: ignore[method-assign]
    if callable(orig_receive_events):
        conn_cls._receive_events = _receive_events_with_stream_tracking  # type: ignore[method-assign]
    conn_cls._aistudio_h2_ping_installed = True
    _h2_ping_installed = True
