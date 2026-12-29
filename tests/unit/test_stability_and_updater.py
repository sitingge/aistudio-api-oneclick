"""验证 Windows 假死修复、HTTP/2 PING 保活、订阅等级识别以及两段式自举更新器。"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import logging
import socket
import zipfile
from logging.handlers import RotatingFileHandler
from pathlib import Path

import httpcore._async.http2 as hc_http2

from aistudio_api.infrastructure.account.cookie_parser import (
    parse_benefit_tier_response,
)
from aistudio_api.infrastructure.gateway.h2_keepalive import (
    _build_keepalive_socket_options,
    _install_http2_ping_keepalive,
)
from aistudio_api.infrastructure.gateway.transport import HTTPStreamTransport
from aistudio_api.infrastructure.utils import logger as logger_mod


def _load_updater(root: Path):
    spec = importlib.util.spec_from_file_location(
        "test_updater_v2", root / "scripts" / "updater.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_file_handler_precedes_console_handler_and_quick_edit_helper(
    tmp_path, monkeypatch
):
    from aistudio_api.config import settings

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(logger_mod, "_root_handler", None)
    monkeypatch.setattr(logger_mod, "_ring_handler", None)
    monkeypatch.setattr(logger_mod, "_file_handler", None)

    # 非交互管道下安全返回 bool 不抛错
    assert isinstance(logger_mod.disable_windows_console_quick_edit(), bool)

    logger_mod.setup_logging("INFO")
    root_handlers = logging.getLogger().handlers
    file_indices = [
        i for i, h in enumerate(root_handlers) if isinstance(h, RotatingFileHandler)
    ]
    stream_indices = [
        i for i, h in enumerate(root_handlers) if type(h) is logging.StreamHandler
    ]
    assert file_indices and stream_indices
    assert file_indices[0] < stream_indices[0]

    uv_handlers = logging.getLogger("uvicorn.error").handlers
    uv_file = [
        i for i, h in enumerate(uv_handlers) if isinstance(h, RotatingFileHandler)
    ]
    uv_stream = [
        i for i, h in enumerate(uv_handlers) if type(h) is logging.StreamHandler
    ]
    assert uv_file and uv_stream
    assert uv_file[0] < uv_stream[0]


def test_h2_keepalive_socket_options_and_httpcore_patch():
    opts = _build_keepalive_socket_options()
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in opts

    _install_http2_ping_keepalive()
    assert (
        getattr(hc_http2.AsyncHTTP2Connection, "_aistudio_h2_ping_installed", False)
        is True
    )

    async def _check_client():
        transport = HTTPStreamTransport(proxy_url="")
        client, reused = await transport._get_client()
        assert reused is False
        assert client is not None
        await transport.close()

    asyncio.run(_check_client())


def test_benefit_tier_sparse_jspb_variants():
    assert parse_benefit_tier_response("[,1,0]") == "Free"
    assert parse_benefit_tier_response("[0,1,0]") == "Free"
    assert parse_benefit_tier_response("[1,null,0]") == "Pro"
    assert parse_benefit_tier_response("[[2]]") == "Ultra"
    assert parse_benefit_tier_response("[3]") == "Plus"
    assert parse_benefit_tier_response({"benefitTier": "TIER2"}) == "Ultra"
    assert parse_benefit_tier_response(")]}'\n[1,0]") == "Pro"


def _make_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            zf.writestr(f"repo-save/{rel}", content)
    return buf.getvalue()


def test_updater_v2_prunes_stale_managed_files_and_preserves_user_data(tmp_path):
    project_root = Path(__file__).resolve().parents[2]
    updater = _load_updater(project_root)

    # 准备旧目录状态（含用户数据、受管目录已废弃旧文件）
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "accounts.json").write_text('{"keep": true}', encoding="utf-8")
    (tmp_path / "config.yaml").write_text("port: 8080\n", encoding="utf-8")
    (tmp_path / "src" / "aistudio_api").mkdir(parents=True)
    (tmp_path / "src" / "aistudio_api" / "old_removed_module.py").write_text(
        "# stale", encoding="utf-8"
    )
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "updater.py").write_text(
        (project_root / "scripts" / "updater.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    archive = _make_zip(
        {
            "src/aistudio_api/new_module.py": b"VALUE = 1\n",
            "scripts/updater.py": (
                project_root / "scripts" / "updater.py"
            ).read_bytes(),
            "config.yaml": b"port: 9999\n",
            "data/accounts.json": b"{}",
        }
    )
    res = updater.apply_upstream_update(
        tmp_path,
        archive_bytes=archive,
        remote_override={"commit_sha": "abcdef1234567890", "short_sha": "abcdef1"},
    )
    assert res["ok"] is True
    assert res["protocol_version"] >= 2
    assert res["removed_count"] == 1
    assert "src/aistudio_api/old_removed_module.py" in res["removed_files"]
    assert not (tmp_path / "src" / "aistudio_api" / "old_removed_module.py").exists()
    assert (tmp_path / "src" / "aistudio_api" / "new_module.py").is_file()
    # 用户配置与数据原封不动
    assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == "port: 8080\n"
    assert (tmp_path / "data" / "accounts.json").read_text(
        encoding="utf-8"
    ) == '{"keep": true}'


def test_updater_writes_newer_updater_to_disk_without_in_process_exec(tmp_path):
    """OPS-01: 更新包携带新版 scripts/updater.py 时必须仅安全落盘，严禁在当前进程内 exec_module。"""
    project_root = Path(__file__).resolve().parents[2]
    updater = _load_updater(project_root)

    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "updater.py").write_text(
        "UPDATER_PROTOCOL_VERSION = 1\n", encoding="utf-8"
    )
    marker = tmp_path / "should_not_exist.txt"

    newer_updater_code = (
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('EXECUTED', encoding='utf-8')\n"
        "UPDATER_PROTOCOL_VERSION = 99\n"
    ).encode()

    archive = _make_zip({"scripts/updater.py": newer_updater_code})
    res = updater.apply_upstream_update(
        tmp_path,
        archive_bytes=archive,
        remote_override={"commit_sha": "1111111222222222", "short_sha": "1111111"},
    )
    assert res["ok"] is True
    assert res["bootstrapped"] is False
    assert not marker.exists(), "新版 updater.py 不得在进程内热加载执行"
    assert "UPDATER_PROTOCOL_VERSION = 99" in (
        tmp_path / "scripts" / "updater.py"
    ).read_text(encoding="utf-8")


def test_updater_v3_release_dual_channel_selection_rules(tmp_path):
    project_root = Path(__file__).resolve().parents[2]
    updater = _load_updater(project_root)

    # 场景 1：同时有稳定版 (10:00) 和更新的测试版 (11:00)
    releases_s1 = [
        {
            "tag_name": "v2026.12.22-beta",
            "name": "v2026.12.22 测试版",
            "body": "FF159 测试版",
            "prerelease": True,
            "published_at": "2026-12-22T11:00:00Z",
            "assets": [
                {
                    "name": "aistudio-api-oneclick-beta.zip",
                    "size": 18000000,
                    "browser_download_url": "https://example.com/beta.zip",
                }
            ],
        },
        {
            "tag_name": "v2026.12.22-stable",
            "name": "v2026.12.22 稳定版",
            "body": "FF152 稳定版",
            "prerelease": False,
            "published_at": "2026-12-22T10:00:00Z",
            "assets": [
                {
                    "name": "aistudio-api-oneclick-stable.zip",
                    "size": 22000000,
                    "browser_download_url": "https://example.com/stable.zip",
                }
            ],
        },
    ]

    r_stable = updater.check_upstream_update(
        tmp_path, channel="stable", releases_override=releases_s1
    )
    assert r_stable["ok"] is True
    assert r_stable["source"] == "release"
    assert r_stable["remote"]["tag_name"] == "v2026.12.22-stable"
    assert r_stable["effective_release_type"] == "stable"

    r_beta = updater.check_upstream_update(
        tmp_path, channel="beta", releases_override=releases_s1
    )
    assert r_beta["ok"] is True
    assert r_beta["remote"]["tag_name"] == "v2026.12.22-beta"
    assert r_beta["effective_release_type"] == "beta"

    # 场景 2：测试版转正，新推了更新的稳定版 (12:00) —— 此时稳定版与测试版通道都自动追最新稳定版！
    releases_s2 = [
        {
            "tag_name": "v2026.12.28-stable",
            "name": "v2026.12.28 稳定版",
            "body": "测试版已转正",
            "prerelease": False,
            "published_at": "2026-12-28T12:00:00Z",
            "assets": [
                {
                    "name": "aistudio-api-oneclick-stable.zip",
                    "size": 20000000,
                    "browser_download_url": "https://example.com/stable2.zip",
                }
            ],
        },
        *releases_s1,
    ]
    r_beta_after_grad = updater.check_upstream_update(
        tmp_path, channel="beta", releases_override=releases_s2
    )
    assert r_beta_after_grad["remote"]["tag_name"] == "v2026.12.28-stable"
    assert r_beta_after_grad["effective_release_type"] == "stable"

    # 场景 3：之后又有新的测试版 (13:00) —— 稳定版仍留在 12.28 稳定版，测试版追新测试版！
    releases_s3 = [
        {
            "tag_name": "v2027.01.02-beta",
            "name": "v2027.01.02 测试版",
            "body": "新一轮测试",
            "prerelease": True,
            "published_at": "2027-01-02T13:00:00Z",
            "assets": [
                {
                    "name": "aistudio-api-oneclick-beta.zip",
                    "size": 19000000,
                    "browser_download_url": "https://example.com/beta2.zip",
                }
            ],
        },
        *releases_s2,
    ]
    r_stable_3 = updater.check_upstream_update(
        tmp_path, channel="stable", releases_override=releases_s3
    )
    r_beta_3 = updater.check_upstream_update(
        tmp_path, channel="beta", releases_override=releases_s3
    )
    assert r_stable_3["remote"]["tag_name"] == "v2026.12.28-stable"
    assert r_beta_3["remote"]["tag_name"] == "v2027.01.02-beta"


def test_updater_v4_same_tag_asset_refresh_and_channel_changelog_order(tmp_path):
    import json

    project_root = Path(__file__).resolve().parents[2]
    updater = _load_updater(project_root)

    # 模拟本地安装了 15:04 的 v2026.12.22-beta
    (tmp_path / "data").mkdir(parents=True)
    (tmp_path / "data" / "update_state.json").write_text(
        json.dumps(
            {
                "channel": "beta",
                "release_tag": "v2026.12.22-beta",
                "release_asset_id": "1001",
                "release_published_at": "2026-12-22T07:04:00Z",
                "release_updated_at": "2026-12-22T07:04:00Z",
                "release_prerelease": True,
            }
        ),
        encoding="utf-8",
    )

    # 同名 tag 原地刷新了新资产 (15:51, asset_id=1002)，即便 stable 更新时间也在列表前面
    releases = [
        {
            "tag_name": "v2026.12.22-stable",
            "name": "v2026.12.22 稳定版",
            "body": "稳定版说明",
            "prerelease": False,
            "published_at": "2026-12-22T07:50:56Z",
            "assets": [
                {
                    "id": 999,
                    "name": "aistudio-api-oneclick-stable.zip",
                    "updated_at": "2026-12-22T07:50:56Z",
                    "browser_download_url": "https://example.com/stable.zip",
                }
            ],
        },
        {
            "tag_name": "v2026.12.22-beta",
            "name": "v2026.12.22 测试版",
            "body": "测试版新修复",
            "prerelease": True,
            "published_at": "2026-12-22T07:04:00Z",
            "assets": [
                {
                    "id": 1002,
                    "name": "aistudio-api-oneclick-beta.zip",
                    "updated_at": "2026-12-22T07:51:05Z",
                    "browser_download_url": "https://example.com/beta.zip",
                }
            ],
        },
    ]

    # 1. 同名 tag 但资产更新了 -> 必须检测到 has_update=True，且测试版排在更新记录第 1 条！
    res_beta = updater.check_upstream_update(
        tmp_path, channel="beta", releases_override=releases
    )
    assert res_beta["ok"] is True
    assert res_beta["has_update"] is True
    assert res_beta["remote"]["tag_name"] == "v2026.12.22-beta"
    assert res_beta["recent_commits"][0]["sha"] == "v2026.12.22-beta"

    # 2. 稳定版通道的 recent_commits 仅包含稳定版，不混入测试版
    res_stable = updater.check_upstream_update(
        tmp_path, channel="stable", releases_override=releases
    )
    assert all("beta" not in c["sha"] for c in res_stable["recent_commits"])


def test_h2_keepalive_silent_ping_cap_reset_and_read_timeout(monkeypatch):
    """验证 HTTP/2 静默 PING 上限防 GFE too_many_pings、业务帧清零计数及总读超时不被 PING ACK 续命。"""
    import time

    import h2.config
    import h2.connection
    import h2.errors
    import h2.events
    import httpcore

    from aistudio_api.infrastructure.gateway import h2_keepalive as h2k

    assert h2k.H2_PING_INTERVAL_SECONDS == 50.0
    assert h2k.H2_MAX_SILENT_PINGS == 16

    monkeypatch.delenv("AISTUDIO_H2_MAX_SILENT_PINGS", raising=False)
    assert h2k._h2_max_silent_pings() == 16
    monkeypatch.setenv("AISTUDIO_H2_MAX_SILENT_PINGS", "0")
    assert h2k._h2_max_silent_pings() == 0
    monkeypatch.setenv("AISTUDIO_H2_MAX_SILENT_PINGS", "unlimited")
    assert h2k._h2_max_silent_pings() is None
    monkeypatch.setenv("AISTUDIO_H2_MAX_SILENT_PINGS", "-1")
    assert h2k._h2_max_silent_pings() is None
    monkeypatch.setenv("AISTUDIO_H2_MAX_SILENT_PINGS", "12")
    assert h2k._h2_max_silent_pings() == 12
    monkeypatch.delenv("AISTUDIO_H2_MAX_SILENT_PINGS", raising=False)

    _install_http2_ping_keepalive()

    class _SimGFEStream(httpcore.AsyncNetworkStream):
        def __init__(
            self,
            *,
            chunks: list[tuple[float, bytes]] | None,
            gfe_ping_limit: int = 23,
        ) -> None:
            self._server = h2.connection.H2Connection(
                config=h2.config.H2Configuration(client_side=False)
            )
            self._server.initiate_connection()
            self._to_client: asyncio.Queue[bytes] = asyncio.Queue()
            self._closed = False
            self._chunks = chunks
            self._gfe_ping_limit = gfe_ping_limit
            self.total_pings = 0
            self.consecutive_silent_pings = 0
            self.max_consecutive_silent_pings = 0
            self._task: asyncio.Task[None] | None = None
            init_bytes = self._server.data_to_send()
            if init_bytes:
                self._to_client.put_nowait(init_bytes)

        async def _drive_response(self, stream_id: int) -> None:
            if self._chunks is None:
                return
            try:
                for idx, (delay, payload) in enumerate(self._chunks):
                    await asyncio.sleep(delay)
                    if self._closed:
                        return
                    self.consecutive_silent_pings = 0
                    if idx == 0:
                        self._server.send_headers(
                            stream_id,
                            [(":status", "200"), ("content-type", "application/json")],
                        )
                    is_last = idx == len(self._chunks) - 1
                    self._server.send_data(stream_id, payload, end_stream=is_last)
                    out = self._server.data_to_send()
                    if out:
                        await self._to_client.put(out)
            except asyncio.CancelledError:
                raise

        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            if self._closed and self._to_client.empty():
                return b""
            try:
                if timeout is None:
                    return await self._to_client.get()
                return await asyncio.wait_for(self._to_client.get(), timeout=timeout)
            except TimeoutError as exc:
                raise httpcore.ReadTimeout("sim read timeout") from exc

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:
            if self._closed:
                return
            events = self._server.receive_data(buffer)
            for ev in events:
                if isinstance(ev, h2.events.RequestReceived):
                    self._task = asyncio.create_task(self._drive_response(ev.stream_id))
                elif isinstance(ev, h2.events.PingReceived):
                    self.total_pings += 1
                    self.consecutive_silent_pings += 1
                    self.max_consecutive_silent_pings = max(
                        self.max_consecutive_silent_pings,
                        self.consecutive_silent_pings,
                    )
                    if self.consecutive_silent_pings >= self._gfe_ping_limit:
                        self._server.close_connection(
                            error_code=h2.errors.ErrorCodes.ENHANCE_YOUR_CALM,
                            additional_data=b"too_many_pings",
                            last_stream_id=1,
                        )
                        out = self._server.data_to_send()
                        if out:
                            await self._to_client.put(out)
                        self._closed = True
                        if self._task is not None:
                            self._task.cancel()
                        await self._to_client.put(b"")
                        return
            out = self._server.data_to_send()
            if out:
                await self._to_client.put(out)

        async def aclose(self) -> None:
            self._closed = True
            if self._task is not None:
                self._task.cancel()

    async def _run_all() -> None:
        origin = httpcore.Origin(
            b"https", b"alkalimakersuite-pa.clients6.google.com", 443
        )
        req = httpcore.Request(
            method="POST",
            url="https://alkalimakersuite-pa.clients6.google.com/$rpc/MakerSuiteService/GenerateContent",
            headers=[(b"host", b"alkalimakersuite-pa.clients6.google.com")],
            content=b"[]",
            extensions={"timeout": {"read": 4.0, "write": 4.0}},
        )

        # 场景 1：默认上限 16 次，单次长静默超过 23 个 PING 周期也不会撞上 GFE 的 23 次 too_many_pings
        monkeypatch.setenv("AISTUDIO_H2_PING_INTERVAL", "0.02")
        monkeypatch.delenv("AISTUDIO_H2_MAX_SILENT_PINGS", raising=False)
        s1 = _SimGFEStream(chunks=[(0.72, b'{"ok":1}')], gfe_ping_limit=23)
        c1 = hc_http2.AsyncHTTP2Connection(origin=origin, stream=s1)
        try:
            r1 = await c1.handle_async_request(req)
            body1 = await r1.aread()
            await r1.aclose()
            assert r1.status == 200 and body1 == b'{"ok":1}'
            assert s1.total_pings == 16
            assert getattr(c1, "_aistudio_silent_pings", None) == 0
        finally:
            await c1.aclose()

        # 场景 2：对照验证——若主动关闭上限(unlimited)，同一模拟 GFE 会精确报 too_many_pings
        monkeypatch.setenv("AISTUDIO_H2_MAX_SILENT_PINGS", "unlimited")
        s2 = _SimGFEStream(chunks=[(0.85, b'{"ok":2}')], gfe_ping_limit=23)
        c2 = hc_http2.AsyncHTTP2Connection(origin=origin, stream=s2)
        try:
            try:
                r2 = await c2.handle_async_request(req)
                await r2.aread()
                await r2.aclose()
                raise AssertionError("expected GFE too_many_pings RemoteProtocolError")
            except httpcore.RemoteProtocolError as exc:
                assert "746f6f5f6d616e795f70696e6773" in str(exc)
                assert s2.total_pings == 23
        finally:
            await c2.aclose()

        # 场景 3：流式两段静默期，中间收到业务帧后静默 PING 计数清零（两段各发 6 次，总计 12 > 上限 8，但单段不超 8）
        monkeypatch.setenv("AISTUDIO_H2_PING_INTERVAL", "0.02")
        monkeypatch.setenv("AISTUDIO_H2_MAX_SILENT_PINGS", "8")
        s3 = _SimGFEStream(
            chunks=[(0.16, b"chunk1-"), (0.16, b"chunk2")],
            gfe_ping_limit=23,
        )
        c3 = hc_http2.AsyncHTTP2Connection(origin=origin, stream=s3)
        try:
            r3 = await c3.handle_async_request(req)
            body3 = await r3.aread()
            await r3.aclose()
            assert r3.status == 200 and body3 == b"chunk1-chunk2"
            assert s3.max_consecutive_silent_pings <= 8
            assert s3.total_pings >= 8
        finally:
            await c3.aclose()

        # 场景 4：服务端只回 PING ACK 永不发响应时，总读超时 read=0.25s 必须按时触发，不能被 PING ACK 无限续命
        monkeypatch.setenv("AISTUDIO_H2_PING_INTERVAL", "0.02")
        monkeypatch.setenv("AISTUDIO_H2_MAX_SILENT_PINGS", "unlimited")
        short_req = httpcore.Request(
            method="POST",
            url="https://alkalimakersuite-pa.clients6.google.com/$rpc/MakerSuiteService/GenerateContent",
            headers=[(b"host", b"alkalimakersuite-pa.clients6.google.com")],
            content=b"[]",
            extensions={"timeout": {"read": 0.25, "write": 4.0}},
        )
        s4 = _SimGFEStream(chunks=None, gfe_ping_limit=999)
        c4 = hc_http2.AsyncHTTP2Connection(origin=origin, stream=s4)
        t0 = time.monotonic()
        try:
            try:
                await c4.handle_async_request(short_req)
                raise AssertionError("expected ReadTimeout")
            except httpcore.ReadTimeout:
                elapsed = time.monotonic() - t0
                assert 0.20 <= elapsed <= 0.90, (
                    f"unexpected timeout elapsed={elapsed:.3f}s"
                )
        finally:
            await c4.aclose()

        # 场景 5：AISTUDIO_H2_MAX_SILENT_PINGS=0 时不发任何 H2 PING，仍正常收包
        monkeypatch.setenv("AISTUDIO_H2_PING_INTERVAL", "0.02")
        monkeypatch.setenv("AISTUDIO_H2_MAX_SILENT_PINGS", "0")
        s5 = _SimGFEStream(chunks=[(0.12, b'{"ok":5}')], gfe_ping_limit=23)
        c5 = hc_http2.AsyncHTTP2Connection(origin=origin, stream=s5)
        try:
            r5 = await c5.handle_async_request(req)
            body5 = await r5.aread()
            await r5.aclose()
            assert r5.status == 200 and body5 == b'{"ok":5}'
            assert s5.total_pings == 0
        finally:
            await c5.aclose()

    asyncio.run(_run_all())


def test_dockerfile_from_args_declared_in_global_scope() -> None:
    """Dockerfile 中所有 FROM ${ARG} 引用的变量都必须在第一个 FROM 之前全局声明且具备非空默认值。"""
    import re
    from pathlib import Path

    dockerfile = Path(__file__).resolve().parents[2] / "Dockerfile"
    assert dockerfile.is_file(), f"Dockerfile not found at {dockerfile}"

    global_args: dict[str, str] = {}
    seen_first_from = False
    from_arg_refs: list[tuple[int, str]] = []

    for lineno, raw_line in enumerate(
        dockerfile.read_text(encoding="utf-8").splitlines(), 1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        upper = line.upper()
        if upper.startswith("ARG "):
            if not seen_first_from:
                spec = line[4:].strip()
                name, sep, default = spec.partition("=")
                global_args[name.strip()] = default.strip() if sep else ""
        elif upper.startswith("FROM "):
            seen_first_from = True
            for m in re.finditer(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", line):
                from_arg_refs.append((lineno, m.group(1)))

    assert seen_first_from, "Dockerfile must contain at least one FROM instruction"
    assert from_arg_refs, (
        "Expected parameterized FROM instructions (GO_IMAGE / PYTHON_IMAGE)"
    )
    for lineno, var_name in from_arg_refs:
        assert var_name in global_args, (
            f"Dockerfile:{lineno} uses ${{{var_name}}} in FROM without declaring ARG {var_name} before the first FROM"
        )
        assert global_args[var_name], (
            f"Dockerfile global ARG {var_name} used in FROM must have a non-empty default value"
        )
