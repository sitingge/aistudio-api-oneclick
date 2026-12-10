"""Unit tests for event-driven TUN <-> system-proxy switching and port detection."""

from __future__ import annotations

import sys
from unittest.mock import AsyncMock

import pytest

from aistudio_api import config as cfg
from aistudio_api.infrastructure.gateway.session import GatewaySession
from aistudio_api.infrastructure.waa.signer import LocalIpcProofSigner


def _reset_proxy_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "_PROXY_STATE_INITIALIZED", False)
    monkeypatch.setattr(cfg, "_PROXY_STATE_SIGNATURE", None)
    monkeypatch.setattr(cfg, "_PROXY_STATE_VALUE", None)
    monkeypatch.setattr(cfg, "_LAST_ERROR_PROBE_TS", 0.0)
    monkeypatch.setattr(cfg.settings, "_has_proxy_url_override", False)
    monkeypatch.setattr(cfg.settings, "_proxy_url_override", None)
    for k in (
        "AISTUDIO_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(k, raising=False)


def test_tun_to_system_proxy_and_back_without_idle_scanning(monkeypatch):
    """平时不扫描端口；仅当系统代理切换时自动感知新端口，切回 TUN 时立即恢复直连。"""
    _reset_proxy_state(monkeypatch)
    win_state = {"sig": (0, "", "")}
    probe_calls = 0

    def _fake_probe(*, exclude=None):
        nonlocal probe_calls
        probe_calls += 1

    monkeypatch.setattr(cfg, "_read_windows_system_proxy_signature", lambda: win_state["sig"])
    monkeypatch.setattr(cfg, "_probe_common_local_proxy_ports", _fake_probe)
    monkeypatch.setattr(cfg, "_is_local_proxy_reachable", lambda url, timeout=0.08: True)

    # 1. 首次启动处于 TUN 模式（系统代理关闭，无本地端口）
    assert cfg.get_current_proxy_url() is None
    assert probe_calls == 1

    # 2. 稳态重复读取：绝不再触发端口扫描
    for _ in range(10):
        assert cfg.get_current_proxy_url() is None
    assert probe_calls == 1

    # 3. 中途从 TUN 切到系统代理（任意自定义端口 51837）
    win_state["sig"] = (1, "127.0.0.1:51837", "")
    assert cfg.get_current_proxy_url() == "http://127.0.0.1:51837"
    assert probe_calls == 1  # 注册表端口可达，不需要扫描常见端口

    # 4. 代理软件更换端口（51837 -> 10809）
    win_state["sig"] = (1, "127.0.0.1:10809", "")
    assert cfg.get_current_proxy_url() == "http://127.0.0.1:10809"

    # 5. 从系统代理切回 TUN（ProxyEnable=0）：直接切回直连，不强行扫描
    win_state["sig"] = (0, "127.0.0.1:10809", "")
    assert cfg.get_current_proxy_url() is None
    assert probe_calls == 1


@pytest.mark.asyncio
async def test_waa_unexpected_eof_triggers_port_detection_and_retries(monkeypatch):
    """复现 message.txt：TUN 断开导致 Waa/Create unexpected EOF 时自动检测新端口并重试成功。"""
    _reset_proxy_state(monkeypatch)
    win_state = {"sig": (0, "", "")}
    live_port = {"url": None}

    monkeypatch.setattr(cfg, "_read_windows_system_proxy_signature", lambda: win_state["sig"])
    monkeypatch.setattr(
        cfg,
        "_probe_common_local_proxy_ports",
        lambda *, exclude=None: live_port["url"] if live_port["url"] != exclude else None,
    )
    monkeypatch.setattr(
        cfg,
        "_is_local_proxy_reachable",
        lambda url, timeout=0.08: bool(url and url == live_port["url"]),
    )

    # 初始处于 TUN（无系统代理、未发现本地端口）
    assert cfg.settings.proxy_url is None

    # 模拟用户中途关掉 TUN 打开了本地代理端口 7897（即使系统代理尚未写入或刚写入）
    seen_payloads: list[dict[str, object]] = []

    async def _fake_request(method, params=None, *, timeout=95.0):
        assert method == "proof.mint"
        assert isinstance(params, dict)
        seen_payloads.append(dict(params))
        if len(seen_payloads) == 1:
            # 第一次请求途中 TUN 断了，本地 7897 代理已上线
            live_port["url"] = "http://127.0.0.1:7897"
            win_state["sig"] = (1, "127.0.0.1:7897", "")
            return {
                "ok": False,
                "error": '初始化 SpiderMonkey WAA Worker 失败: 调用 Waa/Create: Post "https://waa-pa.clients6.google.com/$rpc/google.internal.waa.v1.Waa/Create": unexpected EOF',
            }
        return {"ok": True, "proof": "fresh_proof_after_switch", "poolState": "cold"}

    fake_proc = AsyncMock()
    fake_proc.request = AsyncMock(side_effect=_fake_request)
    signer = LocalIpcProofSigner(process=fake_proc)

    proof = await signer.mint_proof(
        cookies={"__Secure-1PSID": "sid_test", "SAPISID": "sapisid_test"},
        model="gemini-4-neon",
        prompt="hello",
    )

    assert proof == "fresh_proof_after_switch"
    assert len(seen_payloads) == 2
    assert "proxy" not in seen_payloads[0]
    assert seen_payloads[1]["proxy"] == "http://127.0.0.1:7897"
    assert seen_payloads[1].get("forceRecreate") is True
    assert cfg.settings.proxy_url == "http://127.0.0.1:7897"


def test_gateway_session_transport_tracks_dynamic_proxy(monkeypatch):
    """GatewaySession 不得在初始化时写死 proxy_url，必须跟随动态代理切换。"""
    _reset_proxy_state(monkeypatch)
    monkeypatch.setattr(
        cfg,
        "_read_windows_system_proxy_signature",
        lambda: (1, "127.0.0.1:7890", ""),
    )
    monkeypatch.setattr(cfg, "_is_local_proxy_reachable", lambda url, timeout=0.08: True)

    session = GatewaySession()
    assert session._transport._explicit_proxy_url is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows registry watcher only")
def test_windows_proxy_watcher_start_and_stop_cleanly():
    """验证 Windows 零轮询注册表监听线程能正常启动并优雅退出。"""
    started = cfg.start_windows_proxy_watcher()
    assert started is True
    assert cfg._WATCHER_THREAD is not None and cfg._WATCHER_THREAD.is_alive()
    cfg.stop_windows_proxy_watcher()
    assert cfg._WATCHER_THREAD is None


@pytest.mark.asyncio
async def test_transport_send_request_recovers_from_socks_http2_server_disconnected(
    monkeypatch,
):
    """复现 message.txt：SOCKS5 + HTTP/2 在收到响应前报 Server disconnected 时自动降级 HTTP/1.1 并重连成功。"""
    import httpx

    from aistudio_api.infrastructure.gateway.transport import HTTPStreamTransport

    _reset_proxy_state(monkeypatch)
    monkeypatch.setattr(
        cfg,
        "_read_windows_system_proxy_signature",
        lambda: (1, "socks5://127.0.0.1:10808", ""),
    )
    monkeypatch.setattr(cfg, "_is_local_proxy_reachable", lambda url, timeout=0.08: True)

    transport = HTTPStreamTransport()
    seen_force_http1: list[bool] = []

    class _FakeResp:
        status_code = 200
        content = b'{"ok":true}'
        headers = httpx.Headers()

    class _FakeClient:
        is_closed = False

        def __init__(self, fail_first: bool) -> None:
            self._fail = fail_first

        async def post(self, url, *, headers=None, content=None):
            if self._fail:
                raise httpx.RemoteProtocolError("Server disconnected")
            return _FakeResp()

        async def aclose(self) -> None:
            self.is_closed = True

    async def _fake_get_client(*, force_http1: bool = False):
        seen_force_http1.append(force_http1)
        transport._client_proxy = "socks5://127.0.0.1:10808"
        fail = len(seen_force_http1) == 1
        client = _FakeClient(fail_first=fail)
        transport._client = client  # type: ignore[assignment]
        return client, False

    monkeypatch.setattr(transport, "_get_client", _fake_get_client)

    status, body = await transport.send_request(
        url="https://alkalimakersuite-pa.clients6.google.com/test",
        headers={},
        body="{}",
        cookies={"SAPISID": "test"},
    )
    assert status == 200
    assert body == b'{"ok":true}'
    assert seen_force_http1 == [False, True]

