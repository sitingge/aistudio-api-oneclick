"""Unit tests for Windows system proxy discovery and waa-signer proxy propagation."""

from __future__ import annotations

import socket
import threading
from contextlib import contextmanager, suppress
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aistudio_api import config as cfg_mod
from aistudio_api.infrastructure.gateway.transport import HTTPStreamTransport
from aistudio_api.infrastructure.waa.daemon import LocalSignerProcess


@contextmanager
def _fake_tcp_endpoint(response: bytes):
    """Minimal local TCP endpoint: accepts readiness/connect probes and replies to data."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    server.settimeout(0.1)
    port = int(server.getsockname()[1])
    stop = threading.Event()

    def _serve() -> None:
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(0.2)
                try:
                    data = conn.recv(4096)
                except OSError:
                    data = b""
                if data:
                    with suppress(OSError):
                        conn.sendall(response)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        stop.set()
        server.close()
        thread.join(timeout=1.0)


def _reset_proxy_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg_mod, "_PROXY_STATE_INITIALIZED", False)
    monkeypatch.setattr(cfg_mod, "_PROXY_STATE_SIGNATURE", None)
    monkeypatch.setattr(cfg_mod, "_PROXY_STATE_VALUE", None)
    monkeypatch.setattr(cfg_mod, "_LAST_ERROR_PROBE_TS", 0.0)
    monkeypatch.setattr(cfg_mod.settings, "_has_proxy_url_override", False)
    monkeypatch.setattr(cfg_mod.settings, "_proxy_url_override", None)
    for var in (
        "AISTUDIO_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _isolate_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离宿主机代理环境变量与缓存，防止测试受宿主机代理干扰。"""
    _reset_proxy_cache(monkeypatch)


def test_normalize_proxy_url_formats() -> None:
    assert cfg_mod._normalize_proxy_url("127.0.0.1:7897") == "http://127.0.0.1:7897"
    assert (
        cfg_mod._normalize_proxy_url("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
    )
    assert (
        cfg_mod._normalize_proxy_url("http=127.0.0.1:10809;https=127.0.0.1:10809")
        == "http://127.0.0.1:10809"
    )
    assert (
        cfg_mod._normalize_proxy_url("socks=127.0.0.1:10808")
        == "socks5://127.0.0.1:10808"
    )
    assert (
        cfg_mod._normalize_proxy_url("socks5h://127.0.0.1:10808")
        == "socks5://127.0.0.1:10808"
    )
    assert cfg_mod._normalize_proxy_url("direct") is None
    assert cfg_mod._normalize_proxy_url("none") is None


def test_discover_proxy_url_uses_windows_system_proxy_when_env_unset(
    monkeypatch,
) -> None:
    for var in (
        "AISTUDIO_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(var, raising=False)

    with patch.object(
        cfg_mod,
        "_discover_windows_system_proxy",
        return_value="http://127.0.0.1:7897",
    ):
        assert cfg_mod.discover_proxy_url() == "http://127.0.0.1:7897"


def test_discover_proxy_url_honors_direct_override(monkeypatch) -> None:
    monkeypatch.setenv("AISTUDIO_PROXY", "direct")
    with patch.object(
        cfg_mod,
        "_discover_windows_system_proxy",
        return_value="http://127.0.0.1:7897",
    ):
        assert cfg_mod.discover_proxy_url() is None


def test_waa_daemon_build_command_passes_discovered_system_proxy(
    tmp_path: Path, monkeypatch
) -> None:
    for var in (
        "AISTUDIO_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(var, raising=False)

    proc = LocalSignerProcess(binary_path=tmp_path / "waa-signer.exe")
    with (
        patch.object(
            cfg_mod,
            "_read_windows_system_proxy_signature",
            return_value=(1, "127.0.0.1:10809", ""),
        ),
        patch.object(cfg_mod, "_is_local_proxy_reachable", return_value=True),
    ):
        cfg_mod._PROXY_STATE_INITIALIZED = False
        cmd = proc._build_command(tmp_path / "waa-signer.exe")

    assert "-proxy" in cmd
    assert cmd[cmd.index("-proxy") + 1] == "http://127.0.0.1:10809"


def test_get_current_proxy_url_never_rescans_ports_when_unchanged(
    monkeypatch,
) -> None:
    for var in (
        "AISTUDIO_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg_mod._PROXY_STATE_INITIALIZED = False
    cfg_mod._PROXY_STATE_SIGNATURE = None
    cfg_mod._PROXY_STATE_VALUE = None

    sig = [(1, "127.0.0.1:7897", "")]
    with (
        patch.object(
            cfg_mod,
            "_read_windows_system_proxy_signature",
            side_effect=lambda: sig[0],
        ),
        patch.object(cfg_mod, "_is_local_proxy_reachable", return_value=True),
        patch.object(
            cfg_mod, "_probe_common_local_proxy_ports", return_value=None
        ) as mock_probe,
    ):
        assert cfg_mod.get_current_proxy_url() == "http://127.0.0.1:7897"
        # Repeated calls with unchanged system proxy do zero port scanning
        assert cfg_mod.get_current_proxy_url() == "http://127.0.0.1:7897"
        assert cfg_mod.get_current_proxy_url() == "http://127.0.0.1:7897"
        assert mock_probe.call_count == 0

        # When system proxy switches to 10809, updates immediately without port scanning
        sig[0] = (1, "127.0.0.1:10809", "")
        assert cfg_mod.get_current_proxy_url() == "http://127.0.0.1:10809"
        assert mock_probe.call_count == 0

        # When system proxy turns off (TUN mode), returns None without port scanning
        sig[0] = (0, "127.0.0.1:10809", "")
        assert cfg_mod.get_current_proxy_url() is None
        assert mock_probe.call_count == 0


@pytest.mark.asyncio
async def test_transport_rebuilds_client_when_proxy_port_switches(monkeypatch) -> None:
    cfg_mod._PROXY_STATE_INITIALIZED = False
    monkeypatch.setattr(cfg_mod.settings, "_has_proxy_url_override", False)
    active = ["http://127.0.0.1:7897"]

    def fake_get_proxy(*, force_refresh: bool = False):
        return active[0]

    with patch.object(cfg_mod, "get_current_proxy_url", side_effect=fake_get_proxy):
        transport = HTTPStreamTransport()
        try:
            c1, _ = await transport._get_client()
            assert transport._client_proxy == "http://127.0.0.1:7897"
            # Same proxy -> reuses existing pool
            c1_again, reused = await transport._get_client()
            assert reused is True
            assert c1_again is c1

            # Switch port dynamically -> drops old pool and builds a new client
            active[0] = "http://127.0.0.1:10809"
            c2, _ = await transport._get_client()
            assert c2 is not c1
            assert c1.is_closed
            assert transport._client_proxy == "http://127.0.0.1:10809"
        finally:
            await transport.close()


@pytest.mark.asyncio
async def test_waa_daemon_restarts_when_proxy_port_switches(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "waa-signer.exe"
    fake_bin.write_text("bin", encoding="utf-8")
    proc = LocalSignerProcess(binary_path=fake_bin)

    # Simulate an already-running process on old proxy 7897
    running_proc = MagicMock()
    running_proc.returncode = None
    proc._proc = running_proc
    proc._active_proxy = "http://127.0.0.1:7897"

    launched_cmds: list[list[str]] = []

    async def fake_spawn(*cmd, **_kwargs):
        launched_cmds.append(list(cmd))
        sub = MagicMock()
        sub.returncode = None
        sub.pid = 9999
        sub.stdin = MagicMock()
        sub.stdout = MagicMock()
        sub.stderr = MagicMock()
        return sub

    async def fake_stop():
        proc._proc = None
        proc._active_proxy = None

    with (
        patch.object(
            cfg_mod, "get_current_proxy_url", return_value="http://127.0.0.1:10809"
        ),
        patch.object(proc, "_stop_unlocked", side_effect=fake_stop) as mock_stop,
        patch("asyncio.create_subprocess_exec", side_effect=fake_spawn),
        patch.object(proc, "_read_stdout_loop", new=AsyncMock()),
        patch.object(proc, "_read_stderr_loop", new=AsyncMock()),
        patch("asyncio.wait_for", new=AsyncMock(return_value={"ready": True})),
    ):
        await proc.ensure_started()

    assert mock_stop.await_count == 1
    assert len(launched_cmds) == 1
    assert "-proxy" in launched_cmds[0]
    assert (
        launched_cmds[0][launched_cmds[0].index("-proxy") + 1]
        == "http://127.0.0.1:10809"
    )
    assert proc._active_proxy == "http://127.0.0.1:10809"


def test_probe_rejects_plain_http_service_and_selects_real_proxy(monkeypatch) -> None:
    """8889 被普通 Node/Web 服务占用时拒绝误判，继续找到真正支持 CONNECT 的代理。"""
    with (
        _fake_tcp_endpoint(
            b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n"
        ) as fake,
        _fake_tcp_endpoint(b"HTTP/1.1 200 Connection established\r\n\r\n") as proxy,
    ):
        monkeypatch.setattr(cfg_mod, "_COMMON_LOCAL_PROXY_PORTS", (fake, proxy))
        assert cfg_mod._probe_common_local_proxy_ports() == (
            f"http://127.0.0.1:{proxy}"
        )


def test_system_proxy_off_startup_does_not_probe_common_ports(monkeypatch) -> None:
    _reset_proxy_cache(monkeypatch)
    monkeypatch.setattr(
        cfg_mod, "_read_windows_system_proxy_signature", lambda: (0, "", "")
    )
    monkeypatch.setattr(cfg_mod, "_is_local_proxy_reachable", lambda *a, **k: True)
    monkeypatch.setattr(
        cfg_mod,
        "_probe_common_local_proxy_ports",
        lambda **_: (_ for _ in ()).throw(AssertionError("启动时不应扫描端口")),
    )
    assert cfg_mod.get_current_proxy_url() is None


def test_proxy_status_reports_source_and_runtime_direct_toggle(monkeypatch) -> None:
    _reset_proxy_cache(monkeypatch)
    monkeypatch.setattr(
        cfg_mod, "_read_windows_system_proxy_signature", lambda: (0, "", "")
    )

    status = cfg_mod.get_proxy_status()
    assert status["url"] is None
    assert status["source"] == "direct"
    assert status["runtime_direct"] is False

    forced = cfg_mod.set_proxy_mode("direct")
    assert forced["ok"] is True
    assert forced["url"] is None
    assert forced["source"] == "runtime_direct"
    assert forced["runtime_direct"] is True

    restored = cfg_mod.set_proxy_mode("auto")
    assert restored["ok"] is True
    assert restored["source"] == "direct"
    assert restored["runtime_direct"] is False


def test_proxy_status_marks_env_direct_override(monkeypatch) -> None:
    _reset_proxy_cache(monkeypatch)
    monkeypatch.setenv("AISTUDIO_PROXY", "direct")
    monkeypatch.setattr(
        cfg_mod,
        "_read_windows_system_proxy_signature",
        lambda: (1, "127.0.0.1:7897", ""),
    )
    status = cfg_mod.get_proxy_status()
    assert status["url"] is None
    assert status["source"] == "env_direct"
    assert status["env_direct"] is True
    assert status["forced_direct"] is True
