"""Unit tests for Mozilla Firefox browser support, profile discovery, cookies, and extension."""

from __future__ import annotations

import json
import sqlite3
import zipfile
from pathlib import Path

from aistudio_api.infrastructure.browser import browser_cookies, extension_bridge


def test_firefox_extension_manifest_and_xpi_valid(tmp_path):
    """验证 extension-firefox/manifest.json 符合 Firefox MV3 规范，且 pack_extensions 可正确打 .xpi 包。"""
    import importlib.util

    root = Path(__file__).resolve().parents[2]
    ff_dir = root / "extension-firefox"
    manifest_path = ff_dir / "manifest.json"

    assert manifest_path.is_file()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert "key" not in manifest  # Chromium-only key must not be present
    assert manifest["background"] == {"scripts": ["background.js"]}
    gecko = manifest["browser_specific_settings"]["gecko"]
    assert gecko["id"] == extension_bridge.FIREFOX_EXTENSION_ID
    assert "*://*.google.com/*" not in manifest["host_permissions"]
    assert "https://aistudio.google.com/*" in manifest["host_permissions"]
    assert "https://accounts.google.com/*" in manifest["host_permissions"]
    assert (
        "https://alkalimakersuite-pa.clients6.google.com/*"
        in manifest["host_permissions"]
    )

    spec = importlib.util.spec_from_file_location(
        "pack_extensions_test", root / "scripts" / "pack_extensions.py"
    )
    assert spec is not None and spec.loader is not None
    pack_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pack_mod)

    out_xpi = tmp_path / "aistudio-pg-cookie-sync.xpi"
    ver, size = pack_mod._pack(ff_dir, out_xpi, pack_mod.FIREFOX_FILES)
    assert ver == manifest["version"]
    assert size > 0
    with zipfile.ZipFile(out_xpi, "r") as zf:
        names = set(zf.namelist())
    assert {"manifest.json", "background.js", "popup.html", "popup.js"}.issubset(names)

    bg_text = (ff_dir / "background.js").read_text(encoding="utf-8")
    assert "ua.includes('firefox/')" in bg_text
    assert "firefox-default" in bg_text


def test_discover_firefox_extension_profiles_and_launch_args(tmp_path, monkeypatch):
    """验证扫描 Firefox profiles.ini / extensions.json 与使用 firefox -P 启动指定配置。"""
    appdata = tmp_path / "AppData"
    ff_root = appdata / "Mozilla" / "Firefox"
    prof_dir = ff_root / "Profiles" / "abc123.default-release"
    prof_dir.mkdir(parents=True)

    (ff_root / "profiles.ini").write_text(
        "[Profile0]\n"
        "Name=default-release\n"
        "IsRelative=1\n"
        "Path=Profiles/abc123.default-release\n"
        "Default=1\n",
        encoding="utf-8",
    )
    (prof_dir / "extensions.json").write_text(
        json.dumps(
            {
                "addons": [
                    {
                        "id": extension_bridge.FIREFOX_EXTENSION_ID,
                        "active": True,
                        "userDisabled": False,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    ext_data_dir = (
        prof_dir / "browser-extension-data" / extension_bridge.FIREFOX_EXTENSION_ID
    )
    ext_data_dir.mkdir(parents=True)
    (ext_data_dir / "storage.js").write_text(
        json.dumps({"instanceId": "br_ff12345678"}), encoding="utf-8"
    )

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "EmptyLocal"))
    monkeypatch.setattr(extension_bridge, "load_launcher_prefs", dict)

    profiles = extension_bridge.discover_extension_profiles()
    assert len(profiles) == 1
    p = profiles[0]
    assert p["browser"] == "firefox"
    assert p["browser_name"] == "Mozilla Firefox"
    assert p["profile_key"] == "firefox:default-release"
    assert p["profile_dir"] == "default-release"
    assert p["extension_installed"] is True
    assert p["extension_enabled"] is True
    assert p["instance_ids"] == ["br_ff12345678"]

    # 验证启动 Firefox 使用 `-P <profile_name>` 而非 Chromium 的 `--profile-directory=`
    fake_ff = tmp_path / "firefox.exe"
    fake_ff.write_bytes(b"")
    launched_args: list[list[str]] = []

    monkeypatch.setattr(
        extension_bridge,
        "find_real_browser_executable",
        lambda preferred=None, **_kw: (str(fake_ff), "firefox"),
    )
    monkeypatch.setattr(
        extension_bridge.subprocess,
        "Popen",
        lambda args, **kwargs: launched_args.append(list(args)),
    )

    res = extension_bridge.open_pg_in_real_browser(
        preferred_browser="firefox",
        profile_dir="default-release",
    )
    assert res["ok"] is True
    assert launched_args == [
        [str(fake_ff), "-P", "default-release", "-new-tab", extension_bridge.PG_URL]
    ]


def test_read_firefox_cookies_sqlite(tmp_path, monkeypatch):
    """验证从 Firefox cookies.sqlite 直接读取 Google 登录 Cookie（无需 DPAPI）。"""
    appdata = tmp_path / "AppData"
    ff_root = appdata / "Mozilla" / "Firefox"
    prof_dir = ff_root / "Profiles" / "ff_main"
    prof_dir.mkdir(parents=True)
    (ff_root / "profiles.ini").write_text(
        "[Profile0]\nName=ff_main\nIsRelative=1\nPath=Profiles/ff_main\n",
        encoding="utf-8",
    )

    db_path = prof_dir / "cookies.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE moz_cookies (host TEXT, name TEXT, value TEXT)")
        conn.execute(
            "INSERT INTO moz_cookies (host, name, value) VALUES (?, ?, ?)",
            (".google.com", "SAPISID", "ff_sapisid_val"),
        )
        conn.execute(
            "INSERT INTO moz_cookies (host, name, value) VALUES (?, ?, ?)",
            (".google.com", "SID", "ff_sid_val"),
        )
        conn.execute(
            "INSERT INTO moz_cookies (host, name, value) VALUES (?, ?, ?)",
            (".example.com", "SAPISID", "wrong_domain"),
        )
        conn.execute(
            "INSERT INTO moz_cookies (host, name, value) VALUES (?, ?, ?)",
            ("evilgoogle.com", "SAPISID", "spoofed_sapisid"),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "EmptyLocal"))

    profiles = browser_cookies.list_browser_profiles()
    assert len(profiles) == 1
    assert profiles[0]["browser"] == "firefox"
    assert profiles[0]["profile"] == "ff_main"

    cookies = browser_cookies.read_google_cookies_from_profile(db_path)
    assert cookies["SAPISID"] == "ff_sapisid_val"
    assert cookies["SID"] == "ff_sid_val"
