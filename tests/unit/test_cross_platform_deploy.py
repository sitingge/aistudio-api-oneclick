"""跨平台部署回归测试：Linux / macOS / Docker 配置、脚本行尾、代理与浏览器兼容。"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from aistudio_api import config as config_mod
from aistudio_api.infrastructure.browser import browser_cookies, extension_bridge
from aistudio_api.infrastructure.waa.daemon import LocalSignerProcess

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "rel_path",
    [
        "docker-entrypoint.sh",
        "install.sh",
        "start.sh",
        "scripts/setup-env.sh",
        "waa-signer/build.sh",
        "Dockerfile",
        "docker-compose.yml",
        "docker-compose.deploy.yml",
    ],
)
def test_unix_scripts_and_docker_files_use_lf_without_bom(rel_path: str) -> None:
    raw = (PROJECT_ROOT / rel_path).read_bytes()
    assert b"\r" not in raw, f"{rel_path} 包含 CRLF，会在 Linux/macOS/Docker 中执行失败"
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{rel_path} 不应包含 UTF-8 BOM"


@pytest.mark.parametrize(
    "compose_name", ["docker-compose.yml", "docker-compose.deploy.yml"]
)
def test_docker_compose_yaml_valid_and_uses_health_endpoint(compose_name: str) -> None:
    data = yaml.safe_load((PROJECT_ROOT / compose_name).read_text(encoding="utf-8"))
    svc = data["services"]["aistudio-api"]
    assert "host.docker.internal:host-gateway" in (svc.get("extra_hosts") or [])
    hc_test = " ".join(svc["healthcheck"]["test"])
    assert "/health" in hc_test
    # 不再单文件挂载 config.yaml 或 .env，避免首次部署创建空目录导致容器崩溃
    volumes = svc.get("volumes") or []
    assert all(":/app/config.yaml" not in str(v) for v in volumes)
    assert all(":/app/.env" not in str(v) for v in volumes)


def test_daemon_build_command_respects_custom_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom_data = tmp_path / "docker_data"
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(custom_data))
    monkeypatch.setattr(config_mod, "get_current_proxy_url", lambda: None)

    proc = LocalSignerProcess(binary_path=tmp_path / "waa-signer")
    cmd = proc._build_command(tmp_path / "waa-signer")
    idx = cmd.index("-state-dir")
    assert Path(cmd[idx + 1]) == custom_data / "waa_workers"
    assert (custom_data / "waa_workers").is_dir()


def test_macos_scutil_proxy_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_mod.sys, "platform", "darwin")
    sample_output = (
        "<dictionary> {\n"
        "  HTTPEnable : 1\n"
        "  HTTPPort : 7897\n"
        "  HTTPProxy : 127.0.0.1\n"
        "  HTTPSEnable : 1\n"
        "  HTTPSPort : 7897\n"
        "  HTTPSProxy : 127.0.0.1\n"
        "}\n"
    )
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: sample_output)
    assert config_mod._discover_macos_system_proxy() == "http://127.0.0.1:7897"


def test_browser_paths_and_launch_on_linux_and_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 模拟 Linux 下的 Firefox (Snap/原生) 与 Chrome 配置目录
    home = tmp_path / "home"
    linux_ff = home / ".mozilla" / "firefox"
    prof = linux_ff / "abcd1234.default-release"
    prof.mkdir(parents=True)
    (linux_ff / "profiles.ini").write_text(
        "[Profile0]\nName=default-release\nIsRelative=1\nPath=abcd1234.default-release\n",
        encoding="utf-8",
    )
    (prof / "cookies.sqlite").write_bytes(b"")

    monkeypatch.setattr(browser_cookies.sys, "platform", "linux")
    monkeypatch.setattr(browser_cookies.Path, "home", staticmethod(lambda: home))
    ff_profs = browser_cookies._firefox_profiles()
    assert any(name == "default-release" and path == prof for name, path in ff_profs)

    # 非 Windows 调用 _copy_shared / _dpapi_unprotect 不抛 AttributeError
    monkeypatch.setattr(browser_cookies.os, "name", "posix")
    assert (
        browser_cookies._copy_shared(prof / "cookies.sqlite", tmp_path / "out") is False
    )
    with pytest.raises(OSError):
        browser_cookies._dpapi_unprotect(b"abc")

    # 模拟 Linux 下 open_pg_in_real_browser 对无 .exe 后缀的 firefox 传 -P 与 -new-tab
    monkeypatch.setattr(extension_bridge.sys, "platform", "linux")
    monkeypatch.setattr(
        extension_bridge,
        "find_real_browser_executable",
        lambda _pref=None, **_kw: ("/usr/bin/firefox", "firefox"),
    )
    popen_mock = MagicMock()
    monkeypatch.setattr(extension_bridge.subprocess, "Popen", popen_mock)
    res = extension_bridge.open_pg_in_real_browser(
        "https://aistudio.google.com/",
        preferred_browser="firefox",
        profile_dir="default-release",
    )
    assert res["ok"] is True
    called_args = popen_mock.call_args.args[0]
    assert called_args == [
        "/usr/bin/firefox",
        "-P",
        "default-release",
        "-new-tab",
        "https://aistudio.google.com/",
    ]
