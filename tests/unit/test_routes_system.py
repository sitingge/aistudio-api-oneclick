"""Tests for system and configuration routes."""

from __future__ import annotations

import httpx
import pytest

from aistudio_api.api.app import app


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


@pytest.mark.asyncio
async def test_health_endpoint():
    async with _client() as client:
        resp = await client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"


@pytest.mark.asyncio
async def test_auth_check_endpoint():
    async with _client() as client:
        resp = await client.get("/auth/check")
        assert resp.status_code == 200
        data = resp.json()
        assert "auth_enabled" in data


@pytest.mark.asyncio
async def test_spa_endpoints():
    import asyncio

    async with _client() as client:
        responses = await asyncio.gather(
            *[
                client.get(path, headers={"Accept": "text/html"})
                for path in ("/", "/login", "/accounts", "/settings")
            ]
        )
        for resp in responses:
            assert resp.status_code == 200
            assert "<!DOCTYPE html>" in resp.text
            assert "Accept" in resp.headers.get("Vary", "")
            assert "no-store" in resp.headers.get("Cache-Control", "")


@pytest.mark.asyncio
async def test_get_config_endpoint():
    async with _client() as client:
        resp = await client.get("/config")
        assert resp.status_code == 200
        data = resp.json()
        assert "port" in data
        assert data["signer_mode"] == "local_ipc"
        assert "signer_ready" in data
        assert "yaml_content" in data

        removed = await client.get("/config/signer-servers")
        assert removed.status_code == 404


@pytest.mark.asyncio
async def test_update_config_yaml_validation():
    async with _client() as client:
        resp = await client.put(
            "/config/yaml", json={"yaml_content": "invalid: [yaml: broken"}
        )
        assert resp.status_code == 400

        resp_non_dict = await client.put(
            "/config/yaml", json={"yaml_content": "- item1\n- item2"}
        )
        assert resp_non_dict.status_code == 400


@pytest.mark.asyncio
async def test_rotation_status_and_clear_cooldown():
    from unittest.mock import MagicMock

    from aistudio_api.api.state import runtime_state
    from aistudio_api.application.account_rotator import AccountRotator

    mock_rotator = MagicMock(spec=AccountRotator)
    mock_rotator.get_all_stats.return_value = {"acc_1": {"requests": 1}}

    runtime_state.rotator = mock_rotator
    async with _client() as client:
        resp = await client.get("/rotation")
        assert resp.status_code == 200
        data = resp.json()
        assert data["mode"] == "sticky"
        assert "accounts" in data

        resp_clear = await client.post(
            "/rotation/clear-cooldown", json={"account_id": "acc_1"}
        )
        assert resp_clear.status_code == 200
        mock_rotator.clear_cooldown.assert_called_once_with(
            "acc_1", model=None, reset_network=True
        )


@pytest.mark.asyncio
async def test_get_config_defaults_and_yaml_section_validation():
    async with _client() as client:
        resp = await client.get("/config/defaults")
        assert resp.status_code == 200
        data = resp.json()
        assert "tier_quotas" in data
        assert "paid_model_rules" in data
        assert "rotator" in data
        assert "model_defaults" in data
        assert data["tier_quotas"]["Free"]["hydrogen_models"]["daily_limit"] == 50
        assert (
            data["tier_quotas"]["Free"]["hydrogen_models"]["daily_token_limit"]
            == 10_000_000
        )

        bad_quota_resp = await client.put(
            "/config/yaml",
            json={
                "yaml_content": "tier_quotas:\n  Free:\n    flash_models:\n      daily_limit: -5\n"
            },
        )
        assert bad_quota_resp.status_code == 400


def test_rotator_scores_token_exhaustion_alongside_request_count(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from aistudio_api.application.account_rotator import AccountRotator, AccountStats
    from aistudio_api.infrastructure.account.account_store import (
        AccountMeta,
        AccountStore,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import (
        invalidate_config_cache,
    )

    cfg = tmp_path / "quota_cfg.yaml"
    cfg.write_text(
        """
rotator:
  strategy: sticky
  stickiness_bonus: 400.0
  stickiness_threshold: 0.8
  drip_penalty: 500.0
  tier_weights:
    Free: 0.0
  cooldowns:
    rate_limited_short: 60
    rate_limited_drip: 300
    rate_limited_drip_extended: 600
tier_quotas:
  Free:
    hydrogen_models:
      match:
        contains: [hydrogen]
      daily_limit: 50
      daily_token_limit: 10000000
    default_limit: 20
"""
    )
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg))
    invalidate_config_cache()

    store = MagicMock(spec=AccountStore)
    acc_busy_tok = AccountMeta(
        id="acc_1",
        name="BusyToken",
        email="busy@example.com",
        tier="Free",
        created_at="2026-01-01",
    )
    acc_fresh = AccountMeta(
        id="acc_2",
        name="Fresh",
        email="fresh@example.com",
        tier="Free",
        created_at="2026-01-01",
    )
    store.list_accounts.return_value = [acc_busy_tok, acc_fresh]

    rotator = AccountRotator(store)
    st1 = AccountStats(account_id="acc_1")
    # Only 5 requests, but 9M / 10M tokens (90% > stickiness_threshold 0.8)
    st1.record_success(
        model="gemini-4-hydrogen",
        usage={
            "prompt_tokens": 9_000_000,
            "completion_tokens": 0,
            "total_tokens": 9_000_000,
        },
    )
    st2 = AccountStats(account_id="acc_2")

    score1 = rotator._score_candidate(
        acc_busy_tok, st1, "gemini-4-hydrogen", current_account_id="acc_1"
    )
    score2 = rotator._score_candidate(
        acc_fresh, st2, "gemini-4-hydrogen", current_account_id="acc_1"
    )
    assert score2 < score1


@pytest.mark.asyncio
async def test_network_info_and_api_cors():
    from aistudio_api.config import _default_listen_host

    async with _client() as client:
        resp = await client.get("/pool/network-info")
        assert resp.status_code == 200
        info = resp.json()
        assert info["listen_host"] == _default_listen_host()
        assert isinstance(info["port"], int)
        assert isinstance(info["lan_ips"], list)
        assert "firewall_cmd_ps" in info

        # 外部网页对公开 API 路径允许 CORS 预检与响应头
        preflight = await client.options(
            "/v1/chat/completions",
            headers={"Origin": "https://chat.example.com"},
        )
        assert preflight.status_code == 204
        assert preflight.headers.get("access-control-allow-origin") == "*"

        # 管理端点不对普通网页或扩展放开 CORS（严格收窄至 5 个同步路径）
        pool_preflight = await client.options(
            "/pool/overview",
            headers={"Origin": "https://evil.example.com"},
        )
        assert pool_preflight.headers.get("access-control-allow-origin") is None

        chrome_pool_preflight = await client.options(
            "/pool/overview",
            headers={"Origin": "chrome-extension://pofkahaefknkpngnlamncaghpekkdola"},
        )
        assert chrome_pool_preflight.headers.get("access-control-allow-origin") is None

        ext_preflight = await client.options(
            "/pool/extension/sync",
            headers={"Origin": "chrome-extension://pofkahaefknkpngnlamncaghpekkdola"},
        )
        assert ext_preflight.status_code == 204
        assert (
            ext_preflight.headers.get("access-control-allow-origin")
            == "chrome-extension://pofkahaefknkpngnlamncaghpekkdola"
        )
        assert "X-Aistudio-Ext-Token" in (
            ext_preflight.headers.get("access-control-allow-headers") or ""
        )


@pytest.mark.asyncio
async def test_pool_models_probe_uses_keyword_args_and_bounds_concurrency(
    monkeypatch,
):
    """逐个探活必须以关键字参数传入 AistudioContent、剥离 models/ 前缀，并限制并发度不超过 4。"""
    import asyncio

    from aistudio_api.api.state import runtime_state
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
    from aistudio_api.infrastructure.gateway.wire_types import AistudioContent

    fake_models = [
        {"id": f"models/gemini-test-{i}", "displayName": f"Gemini Test {i}"}
        for i in range(10)
    ]

    async def _fake_get_models(*, session=None, force_refresh: bool = False):
        return fake_models

    monkeypatch.setattr(model_discovery, "get_models", _fake_get_models)

    in_flight = 0
    max_in_flight = 0
    seen_calls: list[tuple[str, list[AistudioContent]]] = []

    class _FakeClient:
        session = None

        async def count_tokens(
            self,
            *,
            model: str,
            contents: list[AistudioContent],
            ctx=None,
        ) -> dict[str, object]:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                assert isinstance(contents, list) and len(contents) == 1
                assert isinstance(contents[0], AistudioContent)
                seen_calls.append((model, contents))
                await asyncio.sleep(0.02)
                if model.endswith("gemini-test-9"):
                    raise RuntimeError("403 forbidden")
                return {"totalTokens": 1}
            finally:
                in_flight -= 1

    monkeypatch.setattr(runtime_state, "client", _FakeClient())

    async with _client() as client:
        resp = await client.post("/pool/models/live?probe=true")
        assert resp.status_code == 200
        body = resp.json()

    assert body["ok"] is True
    assert body["probed"] is True
    assert body["count"] == 10
    assert len(seen_calls) == 10
    assert 1 <= max_in_flight <= 4
    probe_map = {row["id"]: row["probe"] for row in body["models"]}
    assert probe_map["gemini-test-0"] == "ok"
    assert "RuntimeError: 403 forbidden" in str(probe_map["gemini-test-9"])
    assert any("1 个模型探活失败" in w for w in body["warnings"])


@pytest.mark.asyncio
async def test_system_update_check_and_apply_endpoints(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Web 端检查更新与拉取更新接口应复用 updater 模块，且兼容旧版无 proxy_url 签名。"""
    from types import SimpleNamespace

    from aistudio_api.api.routes_system import _load_updater_module

    loaded_mod, loaded_root = _load_updater_module()
    assert hasattr(loaded_mod, "check_upstream_update")
    assert (loaded_root / "scripts" / "updater.py").is_file()

    captured: dict[str, object] = {}

    def _fake_legacy_check(
        root,
        *,
        timeout: float = 8.0,
        include_files: bool = True,
    ) -> dict[str, object]:
        captured["check_args"] = {
            "root": root,
            "timeout": timeout,
            "include_files": include_files,
        }
        return {
            "ok": True,
            "has_update": True,
            "app_version": "0.1.0",
            "repo": "sitingge/aistudio-api-oneclick",
            "branch": "save",
            "local": {
                "commit_sha": "1111111",
                "short_sha": "1111111",
                "updated_at": "",
                "source": "update_state",
            },
            "remote": {
                "commit_sha": "2222222",
                "short_sha": "2222222",
                "date_iso": "",
                "date_local": "",
                "message": "feat: test",
            },
            "commits": [{"sha": "2222222", "date": "", "message": "feat: test"}],
            "changed_files": [{"status": "modified", "filename": "scripts/updater.py"}],
        }

    def _fake_apply(root, *, proxy_url: str | None = None) -> dict[str, object]:
        captured["apply_args"] = {"root": root, "proxy_url": proxy_url}
        return {
            "ok": True,
            "repo": "sitingge/aistudio-api-oneclick",
            "branch": "save",
            "updated_count": 5,
            "skipped_count": 2,
            "failed_files": [],
            "extension_updated": False,
            "deps_updated": False,
        }

    fake_mod = SimpleNamespace(
        check_upstream_update=_fake_legacy_check,
        apply_upstream_update=_fake_apply,
    )
    monkeypatch.setattr(
        "aistudio_api.api.routes_system._load_updater_module",
        lambda: (fake_mod, tmp_path),
    )

    async with _client() as client:
        r_fast = await client.get("/system/update/check?fast=true")
        assert r_fast.status_code == 200
        assert r_fast.json()["remote"]["short_sha"] == "2222222"
        assert captured["check_args"]["include_files"] is False  # type: ignore[index]

        r_full = await client.get("/system/update/check")
        assert r_full.status_code == 200
        assert captured["check_args"]["include_files"] is True  # type: ignore[index]

        restart_calls: list[dict[str, object]] = []

        def _fake_schedule_restart(
            project_root, *, port: int, delay_seconds: float = 0.8
        ) -> bool:
            restart_calls.append(
                {"root": project_root, "port": port, "delay": delay_seconds}
            )
            return True

        monkeypatch.setattr(
            "aistudio_api.api.routes_system._schedule_gateway_restart",
            _fake_schedule_restart,
        )

        r_apply = await client.post("/system/update/apply")
        assert r_apply.status_code == 200
        assert r_apply.json()["updated_count"] == 5
        assert r_apply.json()["restarting"] is True
        assert len(restart_calls) == 1

        r_apply_no_restart = await client.post(
            "/system/update/apply?auto_restart=false"
        )
        assert r_apply_no_restart.status_code == 200
        assert r_apply_no_restart.json()["restarting"] is False
        assert len(restart_calls) == 1


@pytest.mark.asyncio
async def test_pool_network_access_autosave_roundtrip(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """公网 IP / 域名调用接入设置支持自动保存到 config.yaml 并随 /pool/network-info 回显。"""
    from aistudio_api.infrastructure.gateway import model_defaults

    cfg = tmp_path / "config.yaml"
    cfg.write_text("api_keys: []\n", encoding="utf-8")
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg))
    model_defaults.invalidate_config_cache()

    async with _client() as client:
        r0 = await client.get("/pool/network-info")
        assert r0.status_code == 200
        assert r0.json()["network_access"] == {
            "mode": "lan",
            "public_host": "",
            "custom_domain": "",
        }

        r_put = await client.put(
            "/pool/network-access",
            json={
                "mode": "domain",
                "public_host": "123.45.67.89:18080",
                "custom_domain": "api.my-domain.com",
            },
        )
        assert r_put.status_code == 200
        assert r_put.json()["ok"] is True
        assert r_put.json()["network_access"] == {
            "mode": "domain",
            "public_host": "123.45.67.89:18080",
            "custom_domain": "api.my-domain.com",
        }

        r1 = await client.get("/pool/network-info")
        assert r1.status_code == 200
        assert r1.json()["network_access"] == {
            "mode": "domain",
            "public_host": "123.45.67.89:18080",
            "custom_domain": "api.my-domain.com",
        }
