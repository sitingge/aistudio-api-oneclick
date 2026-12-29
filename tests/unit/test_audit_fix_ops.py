"""安全审计修复回归测试（OPS-01 ~ OPS-14）：自更新、脚本、容器与依赖供应链。"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import shutil
import stat
import subprocess
import tomllib
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from aistudio_api.infrastructure.gateway.model_defaults import validate_config_sections

REPO_ROOT = Path(__file__).resolve().parents[2]
UPSTREAM_REPO = "sitingge/aistudio-api-oneclick"


def _load_updater():
    script_path = REPO_ROOT / "scripts" / "updater.py"
    spec = importlib.util.spec_from_file_location("updater_audit_ops", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_zip(files: dict[str, bytes | str], *, prefix: str = "repo-save/") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            zf.writestr(f"{prefix}{rel}", content)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# OPS-01: Release Fail-Closed SHA-256、禁止进程内 exec_module、安全重定向、防降级
# ---------------------------------------------------------------------------


def test_ops01_release_download_fail_closed_never_falls_back_to_zipball(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updater = _load_updater()
    good = _make_zip({"main.py": "good"})
    bad = _make_zip({"main.py": "tampered"})
    digest = hashlib.sha256(good).hexdigest()
    asset_url = f"https://github.com/{UPSTREAM_REPO}/releases/download/v2026.12.29-stable/aistudio-api-oneclick-stable.zip"
    zipball_url = (
        f"https://api.github.com/repos/{UPSTREAM_REPO}/zipball/v2026.12.29-stable"
    )

    visited: list[str] = []

    def fake_download(url: str, **_kwargs):
        visited.append(url)
        return bad

    monkeypatch.setattr(updater, "_http_download_bytes", fake_download)
    monkeypatch.setattr(updater, "_http_get_text", lambda *_a, **_k: "")

    with pytest.raises(RuntimeError, match="SHA-256"):
        updater._download_release_archive(
            UPSTREAM_REPO,
            {
                "tag_name": "v2026.12.29-stable",
                "asset_url": asset_url,
                "asset_digest": digest,
                "zipball_url": zipball_url,
            },
        )

    assert visited, "应当尝试下载带官方摘要的 Release 资产"
    assert all("/archive/refs/tags/" not in u for u in visited)
    assert all("/zipball/" not in u for u in visited)


def test_ops01_updater_has_no_in_process_exec_module_bootstrap() -> None:
    src = (REPO_ROOT / "scripts" / "updater.py").read_text(encoding="utf-8")
    assert "_try_bootstrap_newer_updater" not in src
    assert "exec_module" not in src


def test_ops01_safe_redirect_handler_blocks_downgrade_and_strips_auth() -> None:
    updater = _load_updater()
    handler = updater._SafeHTTPRedirectHandler()

    req = urllib.request.Request(
        "https://api.github.com/repos/sitingge/aistudio-api-oneclick/releases",
        headers={
            "Authorization": "Bearer secret-gh-token",
            "Cookie": "sid=topsecret",
            "User-Agent": "test",
        },
    )

    # 1) HTTPS -> HTTP 降级必须拒绝
    with pytest.raises(urllib.error.HTTPError, match="HTTPS-to-HTTP"):
        handler.redirect_request(
            req, None, 302, "Found", {}, "http://api.github.com/downgraded"
        )

    # 2) 非 HTTP(S) 协议（如 file://）必须拒绝
    with pytest.raises(urllib.error.HTTPError, match="unsupported scheme"):
        handler.redirect_request(req, None, 302, "Found", {}, "file:///etc/passwd")

    # 3) 跨 Host 重定向必须剥离 Authorization 和 Cookie
    cross_req = handler.redirect_request(
        req,
        None,
        302,
        "Found",
        {},
        "https://objects.githubusercontent.com/release/asset.zip",
    )
    assert cross_req is not None
    all_hdrs = {
        k.lower(): v
        for k, v in list(cross_req.headers.items())
        + list(cross_req.unredirected_hdrs.items())
    }
    assert "authorization" not in all_hdrs
    assert "cookie" not in all_hdrs

    # 4) 同 Host 重定向保留 Authorization
    same_req = handler.redirect_request(
        req, None, 302, "Found", {}, "https://api.github.com/repositories/123/releases"
    )
    assert same_req is not None
    same_hdrs = {
        k.lower(): v
        for k, v in list(same_req.headers.items())
        + list(same_req.unredirected_hdrs.items())
    }
    assert same_hdrs.get("authorization") == "Bearer secret-gh-token"


def test_ops01_atom_mirror_downgrade_blocked_but_channel_switch_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    updater = _load_updater()
    (tmp_path / "data").mkdir(parents=True)
    (tmp_path / "data" / "update_state.json").write_text(
        json.dumps(
            {
                "channel": "stable",
                "release_tag": "v2026.12.28-stable",
                "release_prerelease": False,
                "release_published_at": "2026-12-28T10:00:00Z",
                "release_updated_at": "2026-12-28T10:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    older_stable_from_mirror = [
        {
            "tag_name": "v2026.12.20-stable",
            "name": "v2026.12.20 稳定版",
            "body": "older",
            "prerelease": False,
            "published_at": "2026-12-20T10:00:00Z",
            "published_ts": updater._parse_iso_ts("2026-12-20T10:00:00Z"),
            "published_local": "2026-12-20 18:00:00",
            "html_url": f"https://github.com/{UPSTREAM_REPO}/releases/tag/v2026.12.20-stable",
            "zipball_url": "",
            "assets": [],
        },
        {
            "tag_name": "v2026.12.25-beta",
            "name": "v2026.12.25 测试版",
            "body": "beta channel",
            "prerelease": True,
            "published_at": "2026-12-25T10:00:00Z",
            "published_ts": updater._parse_iso_ts("2026-12-25T10:00:00Z"),
            "published_local": "2026-12-25 18:00:00",
            "html_url": f"https://github.com/{UPSTREAM_REPO}/releases/tag/v2026.12.25-beta",
            "zipball_url": "",
            "assets": [],
        },
    ]

    monkeypatch.setattr(
        updater,
        "_fetch_github_releases",
        lambda *_a, **_k: (older_stable_from_mirror, "atom_mirror"),
    )

    # 同通道（stable -> 更旧 stable）必须阻止回滚
    res_same = updater.check_upstream_update(tmp_path, channel="stable")
    assert res_same["ok"] is True
    assert res_same["downgrade_blocked"] is True
    assert res_same["has_update"] is False

    # 显式切换通道（stable -> beta）豁免防降级校验
    res_switch = updater.check_upstream_update(tmp_path, channel="beta")
    assert res_switch["ok"] is True
    assert res_switch["is_channel_switch"] is True
    assert res_switch["downgrade_blocked"] is False
    assert res_switch["has_update"] is True


# ---------------------------------------------------------------------------
# OPS-02: 保护名单大小写不敏感、.env、自定义路径、安全解压与下载限额
# ---------------------------------------------------------------------------


def test_ops02_case_insensitive_preserve_env_and_custom_env_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    updater = _load_updater()
    (tmp_path / ".env").write_text(
        "AISTUDIO_WEB_PASSWORD=supersecret\n", encoding="utf-8"
    )
    (tmp_path / ".env.local").write_text("LOCAL_SECRET=1\n", encoding="utf-8")
    (tmp_path / "config.yaml").write_text("api_keys: [keep]\n", encoding="utf-8")
    (tmp_path / "custom_prod.yaml").write_text("api_keys: [prod]\n", encoding="utf-8")
    (tmp_path / "custom_data").mkdir()
    (tmp_path / "custom_data" / "admin_access.json").write_text(
        "keep-admin", encoding="utf-8"
    )
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "admin_access.json").write_text(
        "keep-default-admin", encoding="utf-8"
    )
    (tmp_path / ".git" / "hooks").mkdir(parents=True)
    (tmp_path / ".git" / "hooks" / "pre-commit").write_text(
        "#!/bin/sh\n", encoding="utf-8"
    )

    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(tmp_path / "custom_prod.yaml"))
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path / "custom_data"))

    archive = _make_zip(
        {
            "CONFIG.YAML": "api_keys: []\n",
            "DATA/admin_access.json": "pwned",
            ".GIT/hooks/pre-commit": "evil",
            ".ENV": "AISTUDIO_WEB_PASSWORD=\n",
            ".env.local": "pwned\n",
            "CUSTOM_PROD.YAML": "pwned\n",
            "CUSTOM_DATA/admin_access.json": "pwned",
            ".env.example": "AISTUDIO_PORT=8080\n",
            "src/aistudio_api/ok.py": "OK = True\n",
        }
    )

    res = updater.apply_upstream_update(
        tmp_path,
        archive_bytes=archive,
        remote_override={"commit_sha": "abc1234", "short_sha": "abc1234"},
    )
    assert res["ok"] is True
    assert (tmp_path / ".env").read_text(
        encoding="utf-8"
    ) == "AISTUDIO_WEB_PASSWORD=supersecret\n"
    assert (tmp_path / ".env.local").read_text(encoding="utf-8") == "LOCAL_SECRET=1\n"
    assert (tmp_path / "config.yaml").read_text(
        encoding="utf-8"
    ) == "api_keys: [keep]\n"
    assert (tmp_path / "custom_prod.yaml").read_text(
        encoding="utf-8"
    ) == "api_keys: [prod]\n"
    assert (tmp_path / "custom_data" / "admin_access.json").read_text(
        encoding="utf-8"
    ) == "keep-admin"
    assert (tmp_path / "data" / "admin_access.json").read_text(
        encoding="utf-8"
    ) == "keep-default-admin"
    assert (tmp_path / ".git" / "hooks" / "pre-commit").read_text(
        encoding="utf-8"
    ) == "#!/bin/sh\n"
    # 模板 .env.example 与正常代码文件允许更新
    assert (tmp_path / ".env.example").read_text(
        encoding="utf-8"
    ) == "AISTUDIO_PORT=8080\n"
    assert (tmp_path / "src" / "aistudio_api" / "ok.py").read_text(
        encoding="utf-8"
    ) == "OK = True\n"


def test_ops02_safe_extract_rejects_traversal_symlink_and_zip_bomb(
    tmp_path: Path,
) -> None:
    updater = _load_updater()

    # 1) 路径穿越
    buf_trav = io.BytesIO()
    with zipfile.ZipFile(buf_trav, "w") as zf:
        zf.writestr("../escape.txt", "boom")
    with pytest.raises(RuntimeError, match="路径穿越"):
        updater._safe_extract_zip(buf_trav.getvalue(), tmp_path / "out1")

    # 2) Unix 符号链接条目
    buf_sym = io.BytesIO()
    with zipfile.ZipFile(buf_sym, "w") as zf:
        zi = zipfile.ZipInfo("repo/link.txt")
        zi.create_system = 3  # Unix
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "/etc/passwd")
    with pytest.raises(RuntimeError, match="符号链接"):
        updater._safe_extract_zip(buf_sym.getvalue(), tmp_path / "out2")

    # 3) 超限解压体积（Zip 炸弹）
    buf_bomb = _make_zip({"big.bin": b"A" * 2048})
    with pytest.raises(RuntimeError, match="安全上限"):
        updater._safe_extract_zip(
            buf_bomb,
            tmp_path / "out3",
            max_single_file_bytes=1024,
            max_total_bytes=1024,
        )


def test_ops02_bounded_stream_download_enforces_max_bytes() -> None:
    updater = _load_updater()

    class _FakeResp:
        def __init__(self, payload: bytes, cl: str | None = None) -> None:
            self._bio = io.BytesIO(payload)
            self.headers = {"Content-Length": cl} if cl is not None else {}

        def read(self, n: int = -1) -> bytes:
            return self._bio.read(n)

    with pytest.raises(RuntimeError, match="安全上限"):
        updater._read_stream_bounded(
            _FakeResp(b"x" * 10, cl="9999"),
            max_bytes=100,
            url="https://example.com/a.zip",
        )

    with pytest.raises(RuntimeError, match="安全上限"):
        updater._read_stream_bounded(
            _FakeResp(b"x" * 256), max_bytes=100, url="https://example.com/a.zip"
        )


def test_ops02_destination_symlink_rejected(tmp_path: Path) -> None:
    updater = _load_updater()
    (tmp_path / "src").mkdir()
    target = tmp_path / "src" / "app.py"
    target.write_text("orig", encoding="utf-8")

    with (
        patch.object(Path, "is_symlink", lambda self: self == target),
        pytest.raises(RuntimeError, match="符号链接"),
    ):
        updater._assert_safe_destination(tmp_path, target)


# ---------------------------------------------------------------------------
# OPS-06: 事务性回滚（PermissionError 不更新 state、恢复旧文件与 static/assets）
# ---------------------------------------------------------------------------


def test_ops06_permission_error_rolls_back_and_preserves_update_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    updater = _load_updater()
    (tmp_path / "data").mkdir(parents=True)
    old_state = {"commit_sha": "old1111", "release_tag": "v1"}
    (tmp_path / "data" / "update_state.json").write_text(
        json.dumps(old_state), encoding="utf-8"
    )
    assets_dir = tmp_path / "src" / "aistudio_api" / "static" / "assets"
    assets_dir.mkdir(parents=True)
    (assets_dir / "old-hash.js").write_text("old-asset", encoding="utf-8")
    (tmp_path / "src" / "aistudio_api" / "a_first.py").write_text(
        "v1-first", encoding="utf-8"
    )
    (tmp_path / "src" / "aistudio_api" / "z_locked.py").write_text(
        "v1-locked", encoding="utf-8"
    )

    archive = _make_zip(
        {
            "src/aistudio_api/a_first.py": "v2-first",
            "src/aistudio_api/b_created.py": "v2-new",
            "src/aistudio_api/z_locked.py": "v2-locked",
            "src/aistudio_api/static/assets/new-hash.js": "new-asset",
        }
    )

    real_copy = updater._copy_file_with_lock_recovery

    def failing_copy(src_file: Path, dst_file: Path, *, root: Path, rel_posix: str):
        if rel_posix.endswith("z_locked.py"):
            raise PermissionError("file locked by another process")
        return real_copy(src_file, dst_file, root=root, rel_posix=rel_posix)

    monkeypatch.setattr(updater, "_copy_file_with_lock_recovery", failing_copy)

    res = updater.apply_upstream_update(
        tmp_path,
        archive_bytes=archive,
        remote_override={
            "commit_sha": "new2222",
            "short_sha": "new2222",
            "tag_name": "v2",
        },
    )
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert "src/aistudio_api/z_locked.py" in res["failed_files"]
    # 旧文件与旧静态资源必须被完整回滚保留，新建文件被清理
    assert (tmp_path / "src" / "aistudio_api" / "a_first.py").read_text(
        encoding="utf-8"
    ) == "v1-first"
    assert (tmp_path / "src" / "aistudio_api" / "z_locked.py").read_text(
        encoding="utf-8"
    ) == "v1-locked"
    assert not (tmp_path / "src" / "aistudio_api" / "b_created.py").exists()
    assert (assets_dir / "old-hash.js").read_text(encoding="utf-8") == "old-asset"
    assert not (assets_dir / "new-hash.js").exists()
    # update_state.json 绝不能被写成新版
    saved = json.loads(
        (tmp_path / "data" / "update_state.json").read_text(encoding="utf-8")
    )
    assert saved == old_state


# ---------------------------------------------------------------------------
# OPS-07: Docker 依赖检查支持版本下限/上限与 extras
# ---------------------------------------------------------------------------


def test_ops07_docker_dependency_checker_validates_versions_and_extras(
    tmp_path: Path,
) -> None:
    updater = _load_updater()
    old_req = tmp_path / "old_requirements.txt"
    new_req = tmp_path / "new_requirements.txt"
    old_req.write_text("fastapi>=0.100.0\n", encoding="utf-8")

    # 满足的版本与 extras 应返回空
    new_req.write_text(
        "fastapi>=0.115.0,<1.0\nhttpx[http2,socks]>=0.28.0,<0.30\nhttpcore>=1.0.7,<1.1\n",
        encoding="utf-8",
    )
    assert updater._find_missing_docker_dependencies(old_req, new_req) == []

    # 版本下限过高、上限过低、未知 extra、不存在包必须全部检出
    new_req.write_text(
        "fastapi>=99.0.0\n"
        "uvicorn<0.1.0\n"
        "httpx[nonexistent_extra]>=0.28.0\n"
        "nonexistent-pkg-xyz>=1.0.0\n",
        encoding="utf-8",
    )
    missing = updater._find_missing_docker_dependencies(old_req, new_req)
    assert len(missing) == 4
    assert any("fastapi>=99.0.0" in m for m in missing)
    assert any("uvicorn<0.1.0" in m for m in missing)
    assert any("nonexistent_extra" in m for m in missing)
    assert any("nonexistent-pkg-xyz" in m for m in missing)


# ---------------------------------------------------------------------------
# OPS-04 / OPS-05 / OPS-08 / OPS-09: 构建、安装、诊断与跨平台脚本加固
# ---------------------------------------------------------------------------


def test_ops04_ops05_ops09_build_and_setup_scripts_hardening() -> None:
    build_sh = (REPO_ROOT / "waa-signer" / "build.sh").read_text(encoding="utf-8")
    # OPS-04: zig_expected_sha 必须先声明后使用
    decl_idx = build_sh.index('local zig_expected_sha="${!zig_sha_key:-}"')
    use_idx = build_sh.index('if [ -n "$zig_expected_sha" ]; then')
    assert decl_idx < use_idx
    assert "--allow-unverified" in build_sh
    assert "verify_sha256" in build_sh
    assert "GO_SHA256_" in build_sh
    assert "^go1\\.[0-9]+(\\.[0-9]+)?$" in build_sh
    assert "http_proxy_connect_ok" in build_sh
    assert "CONNECT www.google.com:443 HTTP/1.1" in build_sh
    assert "tcp_port_open" not in build_sh
    # OPS-09: macOS sdk_path 加双引号
    assert '-isysroot \\"${sdk_path}\\"' in build_sh

    deps_env = (REPO_ROOT / "waa-signer" / "deps.env").read_text(encoding="utf-8")
    for key in (
        "GO_FALLBACK_VERSION=",
        "GO_SHA256_LINUX_AMD64=",
        "GO_SHA256_LINUX_ARM64=",
        "GO_SHA256_DARWIN_AMD64=",
        "GO_SHA256_DARWIN_ARM64=",
        "GO_SHA256_WINDOWS_AMD64=",
    ):
        assert key in deps_env

    build_ps1 = (REPO_ROOT / "waa-signer" / "build.ps1").read_text(encoding="utf-8-sig")
    assert "Test-RequiredSha256" in build_ps1
    assert "AllowUnverified" in build_ps1
    assert "Test-HttpProxyConnect" in build_ps1
    assert ".sm_version" in build_ps1

    offline_ps1 = (REPO_ROOT / "scripts" / "build-signer-offline.ps1").read_text(
        encoding="utf-8-sig"
    )
    assert "deps.env" in offline_ps1
    assert "SM_VERSION" in offline_ps1
    assert "if ($LASTEXITCODE -ne 0)" in offline_ps1
    assert "if ($LASTEXITCODE -ne 0 -and -not (Test-Path $ExePath))" not in offline_ps1

    setup_sh = (REPO_ROOT / "scripts" / "setup-env.sh").read_text(encoding="utf-8")
    assert "sys.argv[1]" in setup_sh and "sys.argv[2]" in setup_sh
    assert "CONNECT www.google.com:443 HTTP/1.1" in setup_sh
    assert "astral.sh/uv/install.sh | sh" not in setup_sh

    setup_ps1 = (REPO_ROOT / "scripts" / "setup-env.ps1").read_text(
        encoding="utf-8-sig"
    )
    assert "Test-HttpProxyConnect" in setup_ps1
    assert "Invoke-Expression" not in setup_ps1

    portable_ps1 = (REPO_ROOT / "scripts" / "setup-portable.ps1").read_text(
        encoding="utf-8-sig"
    )
    assert "Invoke-Expression" not in portable_ps1
    assert "pip install --upgrade pip" not in portable_ps1

    launcher_ps1 = (REPO_ROOT / "scripts" / "launcher.ps1").read_text(
        encoding="utf-8-sig"
    )
    assert (
        'if ([string]::IsNullOrWhiteSpace($ListenHost)) { $ListenHost = "127.0.0.1" }'
        in launcher_ps1
    )
    assert "RedirectStandardOutput" in launcher_ps1
    assert "RedirectStandardError" in launcher_ps1
    assert "$applyRaw = & $PyExe @applyArgs 2>&1" not in launcher_ps1

    install_sh = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    assert '${PROXY_ARG[@]+"${PROXY_ARG[@]}"}' in install_sh
    assert '${BUILD_ARGS[@]+"${BUILD_ARGS[@]}"}' in install_sh

    start_sh = (REPO_ROOT / "start.sh").read_text(encoding="utf-8")
    assert '${PROXY_ARGS[@]+"${PROXY_ARGS[@]}"}' in start_sh
    assert 'DISPLAY_HOST="${DISPLAY_HOST:-127.0.0.1}"' in start_sh

    for bat_name in ("install.bat", "start.bat", "waa-signer/build.bat"):
        bat_txt = (REPO_ROOT / bat_name).read_text(encoding="utf-8")
        assert "enabledelayedexpansion" not in bat_txt.lower(), (
            f"{bat_name} 不应全局启用 delayed expansion"
        )

    for stop_bat in ("停止服务.bat", "关闭静默浏览器.bat"):
        txt = (REPO_ROOT / stop_bat).read_text(encoding="utf-8")
        assert 'set "AISTUDIO_SCRIPT_ROOT=%~dp0"' in txt
        assert "$env:AISTUDIO_SCRIPT_ROOT" in txt
        assert "'%~dp0'" not in txt


def test_ops08_waa_vm_inspector_sandbox_and_cookie_whitelist() -> None:
    inspector_path = REPO_ROOT / "scripts" / "waa_vm_inspector.js"
    src = inspector_path.read_text(encoding="utf-8")
    assert "/data/data/com.termux" not in src
    assert 'require("vm")' in src
    assert "safeEvalInSandbox" in src
    assert "MINIMAL_COOKIE_WHITELIST" in src
    assert "Object.create(globalThis)" not in src
    # 剔除字符串字面量与模板日志字符串后，源码中不得存在宿主机裸 eval() 调用
    stripped = re.sub(
        r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`', '""', src
    )
    assert re.search(r"\beval\s*\(", stripped) is None, "禁止在宿主机直接调用裸 eval()"
    if shutil.which("node"):
        proc = subprocess.run(
            ["node", "--check", str(inspector_path)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# OPS-10 ~ OPS-14: 容器安全、默认模板、.gitignore、依赖上限与文件编码
# ---------------------------------------------------------------------------


def test_ops10_ops12_dockerfile_entrypoint_and_compose_security() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "tini" in dockerfile
    assert "gosu" in dockerfile
    assert "useradd" in dockerfile and "aistudio" in dockerfile
    assert (
        "COPY --from=signer-builder /build/waa-signer/bin/waa-signer /app/waa-signer/bin/waa-signer"
        in dockerfile
    )
    assert "COPY --from=signer-builder /build/waa-signer /tmp" not in dockerfile
    assert (
        'ENTRYPOINT ["/usr/bin/tini", "--", "/app/docker-entrypoint.sh"]' in dockerfile
    )
    assert 'CMD ["python3", "main.py", "server"]' in dockerfile
    assert "AISTUDIO_HOST=0.0.0.0" in dockerfile
    assert "COPY defaults/config.yaml /app/defaults/config.yaml" in dockerfile

    entrypoint = (REPO_ROOT / "docker-entrypoint.sh").read_text(encoding="utf-8")
    assert "chmod 600" in entrypoint
    assert "exec gosu" in entrypoint
    assert "MAX_RAPID_RESTARTS" in entrypoint
    assert "RAPID_RESTARTS" in entrypoint

    for compose_name in ("docker-compose.yml", "docker-compose.deploy.yml"):
        data = yaml.safe_load((REPO_ROOT / compose_name).read_text(encoding="utf-8"))
        svc = data["services"]["aistudio-api"]
        assert svc.get("init") is True
        assert "no-new-privileges:true" in (svc.get("security_opt") or [])


def test_ops11_ops13_gitignore_and_defaults_config_template() -> None:
    gitignore_lines = [
        ln.strip()
        for ln in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    ]
    assert "/config.yaml" in gitignore_lines
    assert "extension/extension.zip" in gitignore_lines
    assert "extension-firefox/*.xpi" in gitignore_lines
    assert "waa-signer/bin/*" in gitignore_lines
    assert "!waa-signer/bin/waa-signer.exe" not in gitignore_lines

    raw_tpl = (REPO_ROOT / "defaults" / "config.yaml").read_text(encoding="utf-8")
    assert "sk-aistudio-" not in raw_tpl
    assert "acc_" not in raw_tpl

    parsed = yaml.safe_load(raw_tpl)
    assert isinstance(parsed, dict)
    validate_config_sections(parsed)
    assert parsed["api_keys"] == []
    assert parsed["server"]["host"] == "127.0.0.1"
    assert parsed["server"]["port"] == 8080
    for key in (
        "logging",
        "rotator",
        "model_aliases",
        "cookie_keepalive",
        "enhancements",
        "paid_model_rules",
        "model_defaults",
        "tier_quotas",
        "account_presets",
    ):
        assert key in parsed
    assert "quota_reset" in parsed["rotator"]
    assert "network" in parsed["rotator"]
    assert "experimental_routing" in parsed["rotator"]
    assert parsed["rotator"]["experimental_routing"]["account_models"] == {}
    assert "cache_replay" in parsed["enhancements"]


def test_ops14_runtime_dependencies_have_upper_bounds_and_stay_in_sync() -> None:
    pyproject = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    proj_deps = [d.strip() for d in pyproject["project"]["dependencies"]]
    req_deps = [
        ln.strip()
        for ln in (REPO_ROOT / "requirements.txt")
        .read_text(encoding="utf-8")
        .splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    assert proj_deps == req_deps
    for dep in proj_deps:
        assert "<" in dep, f"运行时依赖缺少主/次版本上限约束: {dep}"
    assert any(d.startswith("httpx[http2,socks]>=") and "<" in d for d in proj_deps)
    assert any(d.startswith("httpcore>=") and "<" in d for d in proj_deps)


def test_script_encodings_bom_and_line_endings() -> None:
    ps1_files = [
        "scripts/install.ps1",
        "scripts/launcher.ps1",
        "scripts/setup-env.ps1",
        "scripts/setup-portable.ps1",
        "scripts/build-signer-offline.ps1",
        "scripts/create-desktop-shortcut.ps1",
        "waa-signer/build.ps1",
    ]
    for rel in ps1_files:
        raw = (REPO_ROOT / rel).read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf"), (
            f"{rel} 必须保留 UTF-8 BOM（兼容 Windows PowerShell 5.1）"
        )

    unix_files = [
        "Dockerfile",
        "docker-entrypoint.sh",
        "docker-compose.yml",
        "docker-compose.deploy.yml",
        "install.sh",
        "start.sh",
        "scripts/setup-env.sh",
        "waa-signer/build.sh",
    ]
    for rel in unix_files:
        raw = (REPO_ROOT / rel).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{rel} 不应包含 BOM"
        assert b"\r" not in raw, f"{rel} 必须保持纯 LF 换行"

    bat_files = [
        "install.bat",
        "start.bat",
        "waa-signer/build.bat",
        "停止服务.bat",
        "关闭静默浏览器.bat",
    ]
    for rel in bat_files:
        raw = (REPO_ROOT / rel).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), (
            f"{rel} 不应包含 UTF-8 BOM（CMD 无法解析）"
        )
