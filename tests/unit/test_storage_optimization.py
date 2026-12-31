"""存储占用优化与全平台编译隔离/安全清理全链路单元测试。"""

from __future__ import annotations

import json
import os
import stat
import sys
import time
import zipfile
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from aistudio_api.infrastructure.utils import logger as logger_mod
from aistudio_api.infrastructure.utils import storage_cleanup as sc


def _make_fake_project(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "proj"
    data = root / "data"
    (data / "accounts" / "acc_12345678").mkdir(parents=True)
    (data / "accounts" / "registry.json").write_text(
        json.dumps({"accounts": {"acc_12345678": {"id": "acc_12345678"}}}),
        encoding="utf-8",
    )
    (data / "accounts" / "acc_12345678" / "auth.json").write_text(
        '{"SAPISID":"secret-cookie"}', encoding="utf-8"
    )
    (root / "config.yaml").write_text("api_keys: []\n", encoding="utf-8")
    (root / ".env").write_text("AISTUDIO_PORT=8080\n", encoding="utf-8")
    (data / "stats.json").write_text('{"total": 10}', encoding="utf-8")
    (data / "rotator_state.json").write_text("{}", encoding="utf-8")
    (data / "admin_access.json").write_text("{}", encoding="utf-8")
    (data / "gateway.log").write_text("active log line\n", encoding="utf-8")
    (root / "waa-signer" / "bin").mkdir(parents=True)
    (root / "waa-signer" / "bin" / "waa-signer.exe").write_bytes(b"MZ" + b"x" * 4096)
    unix_bin = root / "waa-signer" / "bin" / "waa-signer"
    unix_bin.write_bytes(b"\x7fELF" + b"x" * 4096)
    if sys.platform != "win32":
        os.chmod(unix_bin, 0o755)
    return root, data


def test_storage_inspect_and_cleanup_preserves_protected_data(tmp_path: Path) -> None:
    root, data = _make_fake_project(tmp_path)

    # 1) 旧签名器残留（*.old, *.old.<ts>, *.tmp, root .old）
    bin_dir = root / "waa-signer" / "bin"
    (bin_dir / "waa-signer.exe.old").write_bytes(b"0" * 10240)
    (bin_dir / "waa-signer.exe.old.1700000000").write_bytes(b"1" * 20480)
    (bin_dir / "waa-signer.exe.tmp").write_bytes(b"2" * 4096)
    (root / ".waa-signer-running.old").write_bytes(b"3" * 8192)

    # 2) waa-signer/.deps 含只读 Go 模块文件
    ro_dir = root / "waa-signer" / ".deps" / "_build_cache" / "gomod"
    ro_dir.mkdir(parents=True)
    ro_file = ro_dir / "readonly.mod"
    ro_file.write_bytes(b"G" * 32768)
    os.chmod(ro_file, stat.S_IREAD)

    # 3) dumps/
    dumps_dir = root / "dumps"
    dumps_dir.mkdir()
    (dumps_dir / "req_1.json").write_text('{"a": 1}', encoding="utf-8")
    (dumps_dir / "latest_request.json").write_text('{"a": 2}', encoding="utf-8")

    # 4) 临时文件：1 个新鲜（不删）+ 1 个超期（删）+ 1 个超期 .broken-（删）
    fresh_tmp = data / "stats.json.tmp.1234"
    fresh_tmp.write_text("writing", encoding="utf-8")
    stale_tmp = data / "stats.json.tmp.old"
    stale_tmp.write_text("abandoned", encoding="utf-8")
    old_ts = time.time() - 900
    os.utime(stale_tmp, (old_ts, old_ts))
    stale_broken = data / "admin_access.json.broken-1700000000"
    stale_broken.write_text("{bad", encoding="utf-8")
    very_old = time.time() - 10 * 86400
    os.utime(stale_broken, (very_old, very_old))

    # 5) WAA 解释器缓存（12 个 -> 留最新 8 个，删最旧 4 个）+ 活跃/废弃 worker 目录
    interp_dir = data / "waa_workers" / ".waa-interpreters"
    interp_dir.mkdir(parents=True)
    now = time.time()
    for i in range(12):
        f = interp_dir / f"interp_{i:02d}.js"
        f.write_bytes(b"J" * 2048)
        os.utime(f, (now - (12 - i) * 60, now - (12 - i) * 60))
    active_worker = data / "waa_workers" / "acc_active123456_u0"
    active_worker.mkdir(parents=True)
    (active_worker / "camoufox-fingerprint.json").write_text("{}", encoding="utf-8")
    dead_worker = data / "waa_workers" / "acc_dead00000000_u0"
    dead_worker.mkdir(parents=True)
    dead_fp = dead_worker / "camoufox-fingerprint.json"
    dead_fp.write_text("{}", encoding="utf-8")
    dead_ts = now - 40 * 86400
    os.utime(dead_fp, (dead_ts, dead_ts))
    os.utime(dead_worker, (dead_ts, dead_ts))

    # 6) 滚动日志 + 超过 1 MiB 的 errors.jsonl
    (data / "gateway.log.1").write_bytes(b"L" * 16384)
    big_errors = data / "errors.jsonl"
    big_errors.write_text(
        "\n".join(json.dumps({"id": f"err_{i}", "msg": "x" * 6000}) for i in range(220))
        + "\n",
        encoding="utf-8",
    )
    assert big_errors.stat().st_size > 1024 * 1024

    # 7) __pycache__
    pyc_dir = root / "src" / "pkg" / "__pycache__"
    pyc_dir.mkdir(parents=True)
    (pyc_dir / "a.cpython-312.pyc").write_bytes(b"P" * 4096)

    # 先只读检查
    snap = sc.inspect_storage(root=root, data_dir=data, include_system_tmp=False)
    assert snap["ok"] is True
    assert snap["reclaimable_bytes"] > 1024 * 1024
    by_id = {c["id"]: c for c in snap["categories"]}
    assert by_id["stale_signer_backups"]["bytes"] >= 10240 + 20480 + 4096 + 8192
    assert by_id["waa_build_deps"]["bytes"] == 32768
    assert by_id["waa_build_deps"]["startup_auto"] is True
    assert by_id["request_dumps"]["item_count"] == 2
    assert by_id["orphan_temp_files"]["item_count"] == 2
    assert by_id["stale_waa_cache"]["item_count"] == 5  # 4 old interps + 1 dead worker
    assert by_id["rotated_logs"]["item_count"] == 2
    assert by_id["python_pycache"]["item_count"] == 1

    # 执行全分类清理
    res = sc.cleanup_storage(None, root=root, data_dir=data, include_system_tmp=False)
    assert res["ok"] is True
    assert res["freed_bytes"] > 500_000
    assert not res["warnings"]

    # 确认垃圾已清理
    assert not (bin_dir / "waa-signer.exe.old").exists()
    assert not (bin_dir / "waa-signer.exe.old.1700000000").exists()
    assert not (bin_dir / "waa-signer.exe.tmp").exists()
    assert not (root / ".waa-signer-running.old").exists()
    assert not (root / "waa-signer" / ".deps").exists()
    assert not list(dumps_dir.glob("*.json"))
    assert not stale_tmp.exists()
    assert not stale_broken.exists()
    assert len(list(interp_dir.glob("*.js"))) == 8
    assert not dead_worker.exists()
    assert not (data / "gateway.log.1").exists()
    assert len(big_errors.read_text(encoding="utf-8").splitlines()) == 100
    assert not pyc_dir.exists()

    # 确认受保护数据 100% 完好无损
    assert (data / "accounts" / "registry.json").is_file()
    assert (data / "accounts" / "acc_12345678" / "auth.json").read_text(encoding="utf-8") == '{"SAPISID":"secret-cookie"}'
    assert (root / "config.yaml").read_text(encoding="utf-8") == "api_keys: []\n"
    assert (root / ".env").read_text(encoding="utf-8") == "AISTUDIO_PORT=8080\n"
    assert (data / "stats.json").is_file()
    assert (data / "rotator_state.json").is_file()
    assert (data / "admin_access.json").is_file()
    assert (data / "gateway.log").read_text(encoding="utf-8") == "active log line\n"
    assert fresh_tmp.is_file()
    assert active_worker.is_dir()
    assert (bin_dir / "waa-signer").is_file()
    if sys.platform == "win32":
        assert (bin_dir / "waa-signer.exe").is_file()


def test_storage_cleanup_rejects_unknown_category(tmp_path: Path) -> None:
    root, data = _make_fake_project(tmp_path)
    with pytest.raises(ValueError, match="不支持的清理分类"):
        sc.cleanup_storage(["nonexistent_cat"], root=root, data_dir=data)


def test_linux_desktop_cache_cleanup_preserves_cookies_and_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, data = _make_fake_project(tmp_path)
    desk = tmp_path / "opt-browser" / "desktop"
    prof = desk / "profile"
    (prof / "Default" / "Cache").mkdir(parents=True)
    (prof / "Default" / "Cache" / "f_0001").write_bytes(b"C" * 40960)
    (prof / "Crashpad").mkdir(parents=True)
    (prof / "Crashpad" / "dump.dmp").write_bytes(b"D" * 20480)
    # 登录态与扩展必须完好保留
    (prof / "Default" / "Cookies").write_bytes(b"REAL_COOKIES")
    (prof / "Default" / "Login Data").write_bytes(b"REAL_LOGIN")
    (prof / "Default" / "Extensions").mkdir(parents=True)
    (prof / "Default" / "Extensions" / "ext.js").write_text("ext", encoding="utf-8")
    (desk / "logs").mkdir(parents=True)
    big_log = desk / "logs" / "browser.log"
    big_log.write_bytes(b"line\n" * 600_000)  # ~3 MB

    (data / "launcher_prefs.json").write_text(
        json.dumps({"browser_install_dir": str(tmp_path / "opt-browser")}),
        encoding="utf-8",
    )
    monkeypatch.setattr(sc.sys, "platform", "linux")

    res = sc.cleanup_storage(
        ["linux_desktop_cache"], root=root, data_dir=data, include_system_tmp=False
    )
    assert res["freed_bytes"] > 2 * 1024 * 1024
    assert not (prof / "Default" / "Cache").exists()
    assert not (prof / "Crashpad").exists()
    assert big_log.stat().st_size <= 256 * 1024
    # Cookie / Login Data / Extensions 完好无损
    assert (prof / "Default" / "Cookies").read_bytes() == b"REAL_COOKIES"
    assert (prof / "Default" / "Login Data").read_bytes() == b"REAL_LOGIN"
    assert (prof / "Default" / "Extensions" / "ext.js").is_file()


def test_startup_auto_cleans_owned_build_deps_and_preserves_user_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """服务启动后自动清理本项目自建的 waa-signer/.deps，同时绝不误删用户自放文件与外部环境。"""
    monkeypatch.delenv("AISTUDIO_KEEP_BUILD_DEPS", raising=False)
    root, data = _make_fake_project(tmp_path)
    (root / "waa-signer" / "bin" / "waa-signer.exe.old.999").write_bytes(b"x" * 8192)

    deps = root / "waa-signer" / ".deps"
    (deps / "tools" / "go").mkdir(parents=True)
    (deps / "tools" / "go" / "go.bin").write_bytes(b"G" * 16384)
    (deps / "spidermonkey" / "windows-amd64").mkdir(parents=True)
    (deps / "spidermonkey" / "windows-amd64" / "libjs_static.a").write_bytes(b"S" * 8192)
    ro_mod = deps / "_build_cache" / "gomod" / "pkg.mod"
    ro_mod.parent.mkdir(parents=True)
    ro_mod.write_bytes(b"M" * 4096)
    os.chmod(ro_mod, stat.S_IREAD)
    (deps / ".aistudio_owned_deps").write_text(f"project={root}\n", encoding="utf-8")
    (deps / "spidermonkey-v159.tar.gz").write_bytes(b"T" * 2048)

    # 未知用户自放文件：统计时不计入可清理体积，清理时 100% 保留！
    user_note = deps / "my_personal_note.txt"
    user_note.write_text("do-not-delete-me", encoding="utf-8")

    snap = sc.inspect_storage(root=root, data_dir=data, include_system_tmp=False)
    by_id = {c["id"]: c for c in snap["categories"]}
    assert by_id["waa_build_deps"]["bytes"] == (
        16384 + 8192 + 4096 + (deps / ".aistudio_owned_deps").stat().st_size + 2048
    )

    res = sc.run_startup_storage_maintenance(root=root, data_dir=data)
    assert res["ok"] is True
    assert not (root / "waa-signer" / "bin" / "waa-signer.exe.old.999").exists()
    assert not (deps / "tools").exists()
    assert not (deps / "spidermonkey").exists()
    assert not (deps / "_build_cache").exists()
    assert not (deps / ".aistudio_owned_deps").exists()
    assert not (deps / "spidermonkey-v159.tar.gz").exists()
    assert user_note.is_file()
    assert user_note.read_text(encoding="utf-8") == "do-not-delete-me"

    # 若移走未知用户文件，再次清理会把空 .deps 目录本身一并回收
    user_note.unlink()
    (deps / "_build_cache" / "go-build").mkdir(parents=True)
    (deps / "_build_cache" / "go-build" / "obj").write_bytes(b"O" * 1024)
    sc.run_startup_storage_maintenance(root=root, data_dir=data)
    assert not deps.exists()


def test_build_deps_safety_guards_lock_missing_signer_keep_env_and_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证全部安全红线：活跃编译锁、缺失主二进制、AISTUDIO_KEEP_BUILD_DEPS=1、外部符号链接保护、崩溃死锁恢复。"""
    monkeypatch.delenv("AISTUDIO_KEEP_BUILD_DEPS", raising=False)
    root, data = _make_fake_project(tmp_path)
    deps = root / "waa-signer" / ".deps"
    (deps / "tools").mkdir(parents=True)
    tool_file = deps / "tools" / "zig.bin"
    tool_file.write_bytes(b"Z" * 8192)

    # 1) 活跃 .building.lock（当前进程 PID 存活）-> 无论启动维护还是手动清理都拒绝删除
    lock_file = deps / ".building.lock"
    lock_file.write_text(f"pid={os.getpid()}\nts={int(time.time())}\n", encoding="utf-8")
    ok, reason = sc._can_auto_clean_build_deps(root)
    assert ok is False and reason == "build_in_progress"
    manual_res = sc.cleanup_storage(["waa_build_deps"], root=root, data_dir=data, include_system_tmp=False)
    assert tool_file.is_file()
    assert any(".building.lock" in w for w in manual_res["warnings"])

    # 2) AISTUDIO_KEEP_BUILD_DEPS=1 -> 跳过自动清理
    lock_file.unlink()
    monkeypatch.setenv("AISTUDIO_KEEP_BUILD_DEPS", "1")
    ok2, reason2 = sc._can_auto_clean_build_deps(root)
    assert ok2 is False and reason2 == "keep_env"
    sc.run_startup_storage_maintenance(root=root, data_dir=data)
    assert tool_file.is_file()
    monkeypatch.delenv("AISTUDIO_KEEP_BUILD_DEPS", raising=False)

    # 3) 主二进制未就绪（缺失或损坏过小）-> 启动自动维护拒绝删除 .deps
    native_bin = root / "waa-signer" / "bin" / ("waa-signer.exe" if sys.platform == "win32" else "waa-signer")
    saved_bin = native_bin.read_bytes()
    native_bin.write_bytes(b"tiny")
    ok3, reason3 = sc._can_auto_clean_build_deps(root)
    assert ok3 is False and reason3 == "signer_not_ready"
    sc.run_startup_storage_maintenance(root=root, data_dir=data)
    assert tool_file.is_file()
    native_bin.write_bytes(saved_bin)
    if sys.platform != "win32":
        os.chmod(native_bin, 0o755)

    # 4) 外部符号链接保护：指向外部用户 Go 目录的软链绝不被跟随或删目标内容
    external_user_go = tmp_path / "user_own_system_go"
    external_user_go.mkdir()
    sentinel = external_user_go / "go.exe"
    sentinel.write_text("USER_OWN_GO_MUST_SURVIVE", encoding="utf-8")
    ext_link = deps / "ext_go_link"
    symlink_created = False
    try:
        ext_link.symlink_to(external_user_go, target_is_directory=True)
        symlink_created = True
    except OSError:
        symlink_created = False

    # 5) 崩溃死锁（PID 不存活）-> 自动识别为陈旧锁并成功清理本项目 tools/
    lock_file.write_text("pid=99999999\nts=1000000\n", encoding="utf-8")
    ok4, reason4 = sc._can_auto_clean_build_deps(root)
    assert ok4 is True and reason4 == "ok"

    res_recover = sc.run_startup_storage_maintenance(root=root, data_dir=data)
    assert res_recover["ok"] is True
    assert not tool_file.exists()
    assert not lock_file.exists()
    assert sentinel.is_file() and sentinel.read_text(encoding="utf-8") == "USER_OWN_GO_MUST_SURVIVE"
    if symlink_created:
        assert ext_link.is_symlink()
        assert any("符号链接" in w for w in res_recover["warnings"])
    else:
        assert not deps.exists()


def test_logger_dump_defaults_preserved_and_prune_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert logger_mod._DEFAULT_MAX_DUMP_FILES == 200
    assert logger_mod._DEFAULT_MAX_DUMP_TOTAL_BYTES == 100 * 1024 * 1024
    monkeypatch.setenv("AISTUDIO_MAX_DUMP_FILES", "5")
    d = tmp_path / "dumps"
    d.mkdir()
    now = time.time()
    for i in range(10):
        f = d / f"req_{i:03d}.json"
        f.write_text('{"x": 1}', encoding="utf-8")
        os.utime(f, (now - (10 - i), now - (10 - i)))
    logger_mod.prune_dump_dir(d)
    assert len(list(d.glob("*.json"))) == 5


@pytest.mark.asyncio
async def test_system_storage_api_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aistudio_api.api.app import app

    root, data = _make_fake_project(tmp_path)
    (root / "dumps").mkdir()
    (root / "dumps" / "req_1.json").write_text('{"hello": "world"}', encoding="utf-8")

    monkeypatch.setattr(
        sc, "_resolve_roots", lambda r=None, d=None: (root.resolve(), data.resolve())
    )

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"host": "127.0.0.1:8080", "origin": "http://127.0.0.1:8080"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        r1 = await client.get("/system/storage", headers=headers)
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["ok"] is True
        assert any(c["id"] == "request_dumps" and c["item_count"] == 1 for c in body1["categories"])

        r_bad = await client.post("/system/storage/cleanup", json={"categories": ["bad_id"]}, headers=headers)
        assert r_bad.status_code == 400

        r2 = await client.post("/system/storage/cleanup", json={"categories": ["request_dumps"]}, headers=headers)
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["ok"] is True
        assert body2["deleted_items"] == 1
        assert not (root / "dumps" / "req_1.json").exists()


def test_updater_cleanup_old_backups_and_unix_skip_exe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj_root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(proj_root / "scripts"))
    import updater

    # 1) _cleanup_old_binary_backups cleans *.old, *.old.*, *.tmp
    bin_dir = tmp_path / "waa-signer" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "waa-signer.exe").write_bytes(b"active")
    (bin_dir / "waa-signer.exe.old").write_bytes(b"old1")
    (bin_dir / "waa-signer.exe.old.1700000001").write_bytes(b"old2")
    (bin_dir / "waa-signer.exe.tmp").write_bytes(b"tmp1")
    updater._cleanup_old_binary_backups(tmp_path)
    assert (bin_dir / "waa-signer.exe").is_file()
    assert not (bin_dir / "waa-signer.exe.old").exists()
    assert not (bin_dir / "waa-signer.exe.old.1700000001").exists()
    assert not (bin_dir / "waa-signer.exe.tmp").exists()

    # 2) apply_upstream_update on non-Windows skips waa-signer/bin/waa-signer.exe
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("VERSION.txt", "版本标签: v2026.12.31.1-stable\n通道: stable\n")
        zf.writestr("waa-signer/bin/waa-signer.exe", b"MZ" + b"0" * 1024)
        zf.writestr("src/aistudio_api/__init__.py", "__version__ = '0.1.0'\n")
    target = tmp_path / "unix_root"
    (target / "waa-signer" / "bin").mkdir(parents=True)
    (target / "waa-signer" / "bin" / "waa-signer").write_bytes(b"\x7fELF")
    monkeypatch.setattr(updater.sys, "platform", "linux")
    monkeypatch.setattr(updater, "_is_running_in_docker", lambda: False)
    res = updater.apply_upstream_update(
        target,
        archive_bytes=buf.getvalue(),
        remote_override={"tag_name": "v2026.12.31.1-stable", "commit_sha": "abc1234"},
    )
    assert res["ok"] is True
    assert not (target / "waa-signer" / "bin" / "waa-signer.exe").exists()
    assert (target / "VERSION.txt").is_file()


def test_updater_rebuild_unix_and_termux_isolates_user_env_and_cleans_owned_deps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 Linux / macOS / Termux 更新重编：强制 8 项隔离变量、绝不污染用户自装 Go/Zig、白名单清理 .deps、Termux 仅 pkg clean。"""
    proj_root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(proj_root / "scripts"))
    import updater

    # 模拟用户本机已有自己的 Go/Zig 环境
    user_go = tmp_path / "user_home_go"
    user_gocache = tmp_path / "user_home_gocache"
    user_zig = tmp_path / "user_home_zig"
    for d in (user_go, user_gocache, user_zig):
        d.mkdir()
        (d / "sentinel.txt").write_text("USER_OWN_ENV", encoding="utf-8")
    monkeypatch.setenv("GOPATH", str(user_go))
    monkeypatch.setenv("GOCACHE", str(user_gocache))
    monkeypatch.setenv("ZIG_GLOBAL_CACHE_DIR", str(user_zig))
    monkeypatch.setenv("PREFIX", "/data/data/com.termux/files/usr")
    monkeypatch.delenv("AISTUDIO_KEEP_BUILD_DEPS", raising=False)

    root = tmp_path / "proj_unix"
    signer_dir = root / "waa-signer"
    (signer_dir / "bin").mkdir(parents=True)
    (signer_dir / "build.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (signer_dir / "bin" / "waa-signer.exe").write_bytes(b"MZ")
    ro_file = signer_dir / ".deps" / "tools" / "ro.txt"
    ro_file.parent.mkdir(parents=True)
    ro_file.write_text("tool", encoding="utf-8")
    os.chmod(ro_file, stat.S_IREAD)
    # 用户未知自放文件必须保留
    keep_personal = signer_dir / ".deps" / "user_personal.txt"
    keep_personal.write_text("keep-me", encoding="utf-8")

    captured_env: dict[str, str] = {}
    commands_called: list[list[str]] = []
    lock_seen_during_build = False

    def fake_run(cmd, cwd=None, env=None, **kwargs):
        nonlocal lock_seen_during_build
        commands_called.append(list(cmd))
        if any("build.sh" in str(c) for c in cmd):
            captured_env.update(env or {})
            lock_seen_during_build = (signer_dir / ".deps" / ".building.lock").is_file()
        m = MagicMock()
        m.returncode = 0
        m.stdout = ""
        m.stderr = ""
        return m

    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: f"/bin/{name}" if name in ("bash", "pkg") else None,
    )
    monkeypatch.setattr(updater.subprocess, "run", fake_run)
    monkeypatch.setattr(updater.sys, "platform", "linux")

    out = updater._rebuild_unix_signer(root)
    assert out["ok"] is True
    assert lock_seen_during_build is True
    assert not (signer_dir / ".deps" / ".building.lock").exists()
    # 全部 8 项隔离变量强制落在项目私有 _build_cache，绝不指向用户目录
    for key in (
        "GOCACHE",
        "GOPATH",
        "GOMODCACHE",
        "GOTMPDIR",
        "GOENV",
        "ZIG_GLOBAL_CACHE_DIR",
        "ZIG_LOCAL_CACHE_DIR",
    ):
        assert "_build_cache" in captured_env.get(key, ""), f"{key} not isolated"
        assert str(user_go) not in captured_env.get(key, "")
    assert captured_env.get("GOTELEMETRY") == "off"
    # 本项目白名单缓存已清理，未知用户文件保留，无用 .exe 已移除，Termux 仅调用 pkg clean
    assert not (signer_dir / ".deps" / "tools").exists()
    assert not (signer_dir / ".deps" / "_build_cache").exists()
    assert keep_personal.is_file()
    assert not (signer_dir / "bin" / "waa-signer.exe").exists()
    assert any(cmd == ["/bin/pkg", "clean"] for cmd in commands_called)
    # 用户自有环境目录 100% 完好
    for d in (user_go, user_gocache, user_zig):
        assert (d / "sentinel.txt").read_text(encoding="utf-8") == "USER_OWN_ENV"


def test_updater_rebuild_failure_releases_lock_and_keeps_deps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """编译失败时释放 .building.lock，但不删 .deps，方便排查或重试。"""
    proj_root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(proj_root / "scripts"))
    import updater

    root = tmp_path / "proj_fail"
    signer_dir = root / "waa-signer"
    signer_dir.mkdir(parents=True)
    (signer_dir / "build.sh").write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    (signer_dir / ".deps" / "tools").mkdir(parents=True)
    (signer_dir / ".deps" / "tools" / "keep.bin").write_bytes(b"1234")

    def fake_fail(cmd, cwd=None, env=None, **kwargs):
        m = MagicMock()
        m.returncode = 1
        m.stdout = ""
        m.stderr = "compile error"
        return m

    monkeypatch.setattr(updater.shutil, "which", lambda name: "/bin/bash" if name == "bash" else None)
    monkeypatch.setattr(updater.subprocess, "run", fake_fail)
    out = updater._rebuild_unix_signer(root)
    assert out["ok"] is False
    assert not (signer_dir / ".deps" / ".building.lock").exists()
    assert (signer_dir / ".deps" / "tools" / "keep.bin").is_file()


def test_updater_windows_rebuild_and_apply_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 Windows 更新：带预编译 .exe 的 Release 不触发重编；纯源码改动且无 .exe 时自动隔离编译并清理 .deps。"""
    proj_root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(proj_root / "scripts"))
    import updater

    # 1) _rebuild_windows_signer 本身：8 项隔离变量 + 清理 .deps + 不动用户自有目录
    user_go = tmp_path / "win_user_go"
    user_go.mkdir()
    (user_go / "own.txt").write_text("KEEP", encoding="utf-8")
    monkeypatch.setenv("GOPATH", str(user_go))
    monkeypatch.delenv("AISTUDIO_KEEP_BUILD_DEPS", raising=False)

    wroot = tmp_path / "proj_win"
    (wroot / "waa-signer" / "bin").mkdir(parents=True)
    (wroot / "waa-signer" / "build.ps1").write_text("exit 0\n", encoding="utf-8")
    ro_f = wroot / "waa-signer" / ".deps" / "tools" / "go.dat"
    ro_f.parent.mkdir(parents=True)
    ro_f.write_bytes(b"G" * 2048)
    os.chmod(ro_f, stat.S_IREAD)

    win_env: dict[str, str] = {}

    def fake_ps(cmd, cwd=None, env=None, **kwargs):
        win_env.update(env or {})
        m = MagicMock()
        m.returncode = 0
        m.stdout = ""
        m.stderr = ""
        return m

    monkeypatch.setattr(updater.shutil, "which", lambda name: "powershell.exe" if "powershell" in name else None)
    monkeypatch.setattr(updater.subprocess, "run", fake_ps)
    wout = updater._rebuild_windows_signer(wroot)
    assert wout["ok"] is True
    assert "_build_cache" in win_env.get("GOCACHE", "")
    assert "_build_cache" in win_env.get("GOPATH", "")
    assert "_build_cache" in win_env.get("GOMODCACHE", "")
    assert "_build_cache" in win_env.get("GOENV", "")
    assert win_env.get("GOTELEMETRY") == "off"
    assert not (wroot / "waa-signer" / ".deps").exists()
    assert (user_go / "own.txt").read_text(encoding="utf-8") == "KEEP"

    # 2) apply_upstream_update on Windows WITH prebuilt .exe -> 不调用 _rebuild_windows_signer
    rebuild_calls: list[Path] = []
    monkeypatch.setattr(
        updater,
        "_rebuild_windows_signer",
        lambda r, proxy_url=None: (rebuild_calls.append(r), {"attempted": True, "ok": True})[1],
    )
    monkeypatch.setattr(updater, "_verify_signer_binary", lambda r: {"mode": "ipc"})
    monkeypatch.setattr(updater.sys, "platform", "win32")
    monkeypatch.setattr(updater, "_is_running_in_docker", lambda: False)

    target_prebuilt = tmp_path / "win_prebuilt"
    (target_prebuilt / "waa-signer" / "bin").mkdir(parents=True)
    (target_prebuilt / "waa-signer" / "build.ps1").write_text("exit 0\n", encoding="utf-8")
    (target_prebuilt / "waa-signer" / "bin" / "waa-signer.exe").write_bytes(b"OLD_EXE")

    z_prebuilt = BytesIO()
    with zipfile.ZipFile(z_prebuilt, "w") as zf:
        zf.writestr("VERSION.txt", "版本标签: v2026.12.31.1-stable\n")
        zf.writestr("waa-signer/cmd/waa-signer/main.go", "package main // v2\n")
        zf.writestr("waa-signer/bin/waa-signer.exe", b"MZ_NEW_EXE")
    res_pre = updater.apply_upstream_update(
        target_prebuilt,
        archive_bytes=z_prebuilt.getvalue(),
        remote_override={"tag_name": "v2026.12.31.1-stable", "commit_sha": "aaa1111"},
    )
    assert res_pre["ok"] is True
    assert res_pre["signer_updated"] is True
    assert res_pre["signer_rebuilt"] is False
    assert not rebuild_calls

    # 3) apply_upstream_update on Windows source-only (no .exe in zip) -> 自动调用 _rebuild_windows_signer
    z_src = BytesIO()
    with zipfile.ZipFile(z_src, "w") as zf:
        zf.writestr("VERSION.txt", "版本标签: v2026.12.31.2-stable\n")
        zf.writestr("waa-signer/cmd/waa-signer/main.go", "package main // v3\n")
    res_src = updater.apply_upstream_update(
        target_prebuilt,
        archive_bytes=z_src.getvalue(),
        remote_override={"tag_name": "v2026.12.31.2-stable", "commit_sha": "bbb2222"},
    )
    assert res_src["ok"] is True
    assert res_src["signer_rebuilt"] is True
    assert len(rebuild_calls) == 1


def test_storage_cleanup_cli_with_unicode_and_spaces_path(tmp_path: Path) -> None:
    """验证 storage_cleanup 命令行入口在含中文与空格的路径下正常 inspect / cleanup 并输出干净 JSON。"""
    import subprocess

    proj_root = Path(__file__).resolve().parents[2]
    root, data = _make_fake_project(tmp_path / "中文 路径 测试")
    (root / "dumps").mkdir()
    (root / "dumps" / "req_cli.json").write_text('{"k": 1}', encoding="utf-8")

    env = os.environ.copy()
    src_str = str(proj_root / "src")
    env["PYTHONPATH"] = f"{src_str}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_str
    env["PYTHONUTF8"] = "1"

    r1 = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "aistudio_api.infrastructure.utils.storage_cleanup",
            "inspect",
            "--root",
            str(root),
            "--data-dir",
            str(data),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert r1.returncode == 0, r1.stderr
    j1 = json.loads(r1.stdout.strip().splitlines()[-1])
    assert j1["ok"] is True
    assert any(c["id"] == "request_dumps" and c["item_count"] == 1 for c in j1["categories"])

    r2 = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "aistudio_api.infrastructure.utils.storage_cleanup",
            "cleanup",
            "--root",
            str(root),
            "--data-dir",
            str(data),
            "--categories",
            "request_dumps",
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert r2.returncode == 0, r2.stderr
    j2 = json.loads(r2.stdout.strip().splitlines()[-1])
    assert j2["ok"] is True
    assert j2["deleted_items"] == 1
    assert not (root / "dumps" / "req_cli.json").exists()


def test_storage_optimization_scripts_and_docker_contracts() -> None:
    proj_root = Path(__file__).resolve().parents[2]

    # 1) docker-compose.yml 配置了日志滚动上限
    dc = (proj_root / "docker-compose.yml").read_text(encoding="utf-8")
    assert "driver: json-file" in dc and 'max-size: "10m"' in dc and 'max-file: "3"' in dc

    # 2) Unix 脚本均为纯 LF 且含关键省空间与隔离清理策略
    for rel in ("install.sh", "scripts/setup-env.sh", "scripts/setup-linux-browser.sh", "scripts/linux_console.py"):
        raw = (proj_root / rel).read_bytes()
        assert b"\r" not in raw, f"CRLF found in {rel}"

    inst_sh = (proj_root / "install.sh").read_text(encoding="utf-8")
    assert "_build_cache" in inst_sh
    assert "GOENV=" in inst_sh and "GOTELEMETRY=off" in inst_sh
    assert "cleanup_owned_build_deps" in inst_sh
    assert "--keep-deps" in inst_sh
    assert "pkg clean" in inst_sh

    env_sh = (proj_root / "scripts" / "setup-env.sh").read_text(encoding="utf-8")
    assert "cache prune" in env_sh

    desk_sh = (proj_root / "scripts" / "setup-linux-browser.sh").read_text(encoding="utf-8")
    assert "fonts-wqy-zenhei" in desk_sh
    assert "apt-get clean" in desk_sh
    assert "--disk-cache-size=" in desk_sh
    assert "--disable-crash-reporter" in desk_sh

    # 3) Windows 脚本省空间与安全隔离策略
    port_ps1 = (proj_root / "scripts" / "setup-portable.ps1").read_text(encoding="utf-8")
    assert "--no-cache-dir" in port_ps1
    env_ps1 = (proj_root / "scripts" / "setup-env.ps1").read_text(encoding="utf-8")
    assert "uv sync --no-dev" in env_ps1 and "uv cache prune" in env_ps1
    inst_ps1 = (proj_root / "scripts" / "install.ps1").read_text(encoding="utf-8")
    assert "-KeepDeps" in inst_ps1 or "$KeepDeps" in inst_ps1
    assert "_build_cache" in inst_ps1
    assert "Remove-OwnedBuildDeps" in inst_ps1
    assert "ReparsePoint" in inst_ps1
    assert "GOTELEMETRY" in inst_ps1

    launcher_ps1 = (proj_root / "scripts" / "launcher.ps1").read_text(encoding="utf-8")
    assert "waa-signer\\bin\\waa-signer.exe" in launcher_ps1
    assert "Invoke-StorageCli" in launcher_ps1
    assert "UTF8Encoding($false)" in launcher_ps1
    assert "storage_cleanup" in launcher_ps1
    assert "$inspectCode | & $PyExe" not in launcher_ps1

    # 4) app.py 启动后异步后台执行存储自动维护（不阻塞启动）
    app_py = (proj_root / "src" / "aistudio_api" / "api" / "app.py").read_text(encoding="utf-8")
    assert "_post_startup_storage_maintenance" in app_py
    assert "storage_cleanup_task" in app_py

    # 5) waa-signer 源码指纹未变（确保 Docker 在线热更新不受影响）
    sys.path.insert(0, str(proj_root / "scripts"))
    import updater

    recorded_fp = (proj_root / "waa-signer" / ".signer_source_sha256").read_text(encoding="utf-8").strip()
    computed_fp = updater.compute_signer_source_fingerprint(proj_root)
    assert recorded_fp == computed_fp
