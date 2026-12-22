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


def test_file_handler_precedes_console_handler_and_quick_edit_helper(tmp_path, monkeypatch):
    from aistudio_api.config import settings

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(logger_mod, "_root_handler", None)
    monkeypatch.setattr(logger_mod, "_ring_handler", None)
    monkeypatch.setattr(logger_mod, "_file_handler", None)

    # 非交互管道下安全返回 bool 不抛错
    assert isinstance(logger_mod.disable_windows_console_quick_edit(), bool)

    logger_mod.setup_logging("INFO")
    root_handlers = logging.getLogger().handlers
    file_indices = [i for i, h in enumerate(root_handlers) if isinstance(h, RotatingFileHandler)]
    stream_indices = [
        i
        for i, h in enumerate(root_handlers)
        if type(h) is logging.StreamHandler
    ]
    assert file_indices and stream_indices
    assert file_indices[0] < stream_indices[0]

    uv_handlers = logging.getLogger("uvicorn.error").handlers
    uv_file = [i for i, h in enumerate(uv_handlers) if isinstance(h, RotatingFileHandler)]
    uv_stream = [i for i, h in enumerate(uv_handlers) if type(h) is logging.StreamHandler]
    assert uv_file and uv_stream
    assert uv_file[0] < uv_stream[0]


def test_h2_keepalive_socket_options_and_httpcore_patch():
    opts = _build_keepalive_socket_options()
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in opts

    _install_http2_ping_keepalive()
    assert getattr(hc_http2.AsyncHTTP2Connection, "_aistudio_h2_ping_installed", False) is True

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
    (tmp_path / "src" / "aistudio_api" / "old_removed_module.py").write_text("# stale", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "updater.py").write_text(
        (project_root / "scripts" / "updater.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    archive = _make_zip(
        {
            "src/aistudio_api/new_module.py": b"VALUE = 1\n",
            "scripts/updater.py": (project_root / "scripts" / "updater.py").read_bytes(),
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
    assert (tmp_path / "data" / "accounts.json").read_text(encoding="utf-8") == '{"keep": true}'


def test_updater_v2_two_stage_bootstrap_delegates_to_newer_updater(tmp_path):
    project_root = Path(__file__).resolve().parents[2]
    updater = _load_updater(project_root)

    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "updater.py").write_text("UPDATER_PROTOCOL_VERSION = 1\n", encoding="utf-8")

    newer_updater_code = (
        "UPDATER_PROTOCOL_VERSION = 99\n"
        "def apply_upstream_update(root, *, repo=None, branch=None, archive_bytes=None, "
        "remote_override=None, proxy_url=None, _bootstrapped=False):\n"
        "    return {'ok': True, 'delegated_to': 99, 'had_archive': bool(archive_bytes), "
        "'_bootstrapped': _bootstrapped, 'remote': remote_override}\n"
    ).encode("utf-8")

    archive = _make_zip({"scripts/updater.py": newer_updater_code})
    res = updater.apply_upstream_update(
        tmp_path,
        archive_bytes=archive,
        remote_override={"commit_sha": "1111111222222222", "short_sha": "1111111"},
    )
    assert res["ok"] is True
    assert res["bootstrapped"] is True
    assert res["delegated_to"] == 99
    assert res["had_archive"] is True
    assert res["_bootstrapped"] is True
    assert "UPDATER_PROTOCOL_VERSION = 99" in (tmp_path / "scripts" / "updater.py").read_text(encoding="utf-8")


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
