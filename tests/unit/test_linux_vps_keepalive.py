from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
import pytest

from aistudio_api.api import routes_system
from aistudio_api.infrastructure.browser import extension_bridge, linux_browser_installer
from aistudio_api.infrastructure.gateway import model_defaults


@pytest.mark.asyncio
async def test_pool_cookies_update_accepts_allow_direct_rotate_bool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    override_file = tmp_path / "keepalive_override.json"
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("cookie_keepalive:\n  enabled: true\n", encoding="utf-8")

    monkeypatch.setattr(
        model_defaults, "_keepalive_override_path", lambda: override_file
    )
    monkeypatch.setattr(model_defaults, "_resolve_config_path", lambda _p=None: cfg_file)

    consent_calls: list[str] = []

    def _fake_consent(val: str):
        consent_calls.append(val)
        return {"consent": val}

    with (
        patch("aistudio_api.application.cookie_keepalive.notify_config_changed"),
        patch("aistudio_api.infrastructure.browser.extension_bridge.notify_config_changed"),
        patch.object(extension_bridge, "set_extension_consent", side_effect=_fake_consent),
    ):
        res_on = await routes_system.pool_cookies_update({"allow_direct_rotate": True})
        assert res_on["ok"] is True
        assert res_on["config"]["allow_direct_rotate"] is True
        assert res_on["config"]["browser_mode"] == "off"
        assert res_on["extension_disabled"] is True
        assert consent_calls == ["declined"]
        assert model_defaults.get_configured_cookie_keepalive()["allow_direct_rotate"] is True

        ext_cfg = await routes_system.pool_extension_config()
        assert ext_cfg["config"]["enabled"] is False
        assert ext_cfg["config"]["direct_rotate_active"] is True

        res_off = await routes_system.pool_cookies_update({"allow_direct_rotate": False})
        assert res_off["ok"] is True
        assert res_off["config"]["allow_direct_rotate"] is False
        assert model_defaults.get_configured_cookie_keepalive()["allow_direct_rotate"] is False

        ext_cfg_off = await routes_system.pool_extension_config()
        assert ext_cfg_off["config"]["enabled"] is True
        assert ext_cfg_off["config"]["direct_rotate_active"] is False


@pytest.mark.asyncio
async def test_pool_cookies_update_rejects_non_bool_allow_direct_rotate() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await routes_system.pool_cookies_update({"allow_direct_rotate": "true"})
    assert exc_info.value.status_code == 400
    assert "allow_direct_rotate" in str(exc_info.value.detail)


def test_validate_browser_install_dir_safety() -> None:
    assert linux_browser_installer.validate_browser_install_dir("/opt/aistudio-browser") == "/opt/aistudio-browser"
    assert linux_browser_installer.validate_browser_install_dir("/data/my-browsers/chrome") == "/data/my-browsers/chrome"

    for bad in (
        "relative/path",
        "/opt/../etc",
        "/",
        "/etc",
        "/usr/bin",
        "/opt/foo;rm -rf /",
        "/top",
    ):
        with pytest.raises(ValueError):
            linux_browser_installer.validate_browser_install_dir(bad)


def test_browser_env_detection_caches_until_manual_or_post_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_file = tmp_path / "browser_env_cache.json"
    monkeypatch.setattr(linux_browser_installer, "_cache_path", lambda: cache_file)
    monkeypatch.setattr(linux_browser_installer, "_MEM_CACHE", None)
    monkeypatch.setattr(linux_browser_installer, "_current_boot_id", lambda: "boot_test1")

    calls = {"n": 0}

    def _fake_discover(_dir=None):
        calls["n"] += 1
        return []

    monkeypatch.setattr(linux_browser_installer, "discover_installed_browsers", _fake_discover)

    s1 = linux_browser_installer.detect_browser_env(trigger="startup", force=True)
    assert calls["n"] == 1
    assert s1["trigger"] == "startup"

    # 后续常规读取命中缓存，不再重复扫描
    s2 = linux_browser_installer.detect_browser_env(trigger="startup", force=False)
    assert calls["n"] == 1
    assert s2["server_boot_id"] == "boot_test1"

    # 更新完成后重检一次
    s3 = linux_browser_installer.detect_browser_env(trigger="post-update", force=True)
    assert calls["n"] == 2
    assert s3["trigger"] == "post-update"

    # 手动刷新重检一次
    s4 = linux_browser_installer.detect_browser_env(trigger="manual", force=True)
    assert calls["n"] == 3
    assert s4["trigger"] == "manual"
