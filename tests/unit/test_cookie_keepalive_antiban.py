"""Regression tests for anti-risk-control cookie keepalive and 401 recovery."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aistudio_api.application import api_service_gemini, cookie_keepalive
from aistudio_api.infrastructure.gateway.model_defaults import (
    get_configured_cookie_keepalive,
)


def test_keepalive_defaults_disable_active_browser_tab_polling(
    tmp_path, monkeypatch
) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.model_defaults._keepalive_override_path",
        lambda: tmp_path / "missing_override.json",
    )

    cfg = get_configured_cookie_keepalive(cfg_file)
    assert cfg["browser_mode"] == "off"
    assert cfg["interval_minutes"] == 60.0
    assert cfg["extension_interval_minutes"] == 30.0


@pytest.mark.asyncio
async def test_refresh_all_skips_python_rotate_cookies_when_extension_connected() -> (
    None
):
    acc_covered = SimpleNamespace(id="acc_1", enabled=True, needs_verification=False)
    acc_other = SimpleNamespace(id="acc_2", enabled=True, needs_verification=False)
    fake_service = SimpleNamespace(list_accounts=lambda: [acc_covered, acc_other])

    with (
        patch(
            "aistudio_api.api.state.runtime_state",
            SimpleNamespace(account_service=fake_service),
        ),
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.is_connected",
            return_value=True,
        ),
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.request_refresh",
            new=AsyncMock(
                return_value={
                    "ok": True,
                    "changed": False,
                    "matched_accounts": [{"id": "acc_1"}],
                }
            ),
        ),
        patch.object(
            cookie_keepalive,
            "refresh_account",
            new=AsyncMock(),
        ) as mock_refresh_account,
    ):
        res = await cookie_keepalive.refresh_all(reason="keepalive")

    assert res["ok"] is True
    assert mock_refresh_account.await_count == 0
    assert res["results"]["acc_2"]["skipped"] is True
    assert "无法使用扩展保活" in res["results"]["acc_2"]["note"]


@pytest.mark.asyncio
async def test_401_recovery_deduplicates_by_cookie_id_and_stops_when_unchanged() -> (
    None
):
    api_service_gemini._LAST_BROWSER_REFRESH.clear()

    acc_u0 = SimpleNamespace(id="acc_u0", cookie_id="cookie_shared_edge")
    acc_u1 = SimpleNamespace(id="acc_u1", cookie_id="cookie_shared_edge")

    mock_request_refresh = AsyncMock(
        return_value={
            "ok": True,
            "needs_login": False,
            "updated_count": 2,
            "changed_count": 0,
        }
    )

    from aistudio_api.domain.errors import SessionExpiredError

    def _make_runtime(active_acc):
        return SimpleNamespace(
            account_service=SimpleNamespace(get_active_account=lambda: active_acc),
            client=None,
            rotator=MagicMock(),
        )

    with (
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.is_connected",
            return_value=True,
        ),
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.request_refresh",
            new=mock_request_refresh,
        ),
        patch.object(
            api_service_gemini,
            "try_switch_account",
            new=AsyncMock(return_value=True),
        ),
        patch.object(
            api_service_gemini,
            "_is_request_generation_current",
            return_value=True,
        ),
    ):
        with patch.object(api_service_gemini, "runtime_state", _make_runtime(acc_u0)):
            switched = await api_service_gemini.handle_attempt_exception(
                SessionExpiredError("expired"),
                attempt=0,
                model_path="models/gemini-3.8-flash",
                normalized_model="models/gemini-3.8-flash",
                has_yielded_data=False,
                request_ctx=None,
            )
        assert switched is True
        # Second account sharing the same cookie_id must NOT trigger a second browser refresh
        with patch.object(api_service_gemini, "runtime_state", _make_runtime(acc_u1)):
            switched_2 = await api_service_gemini.handle_attempt_exception(
                SessionExpiredError("expired"),
                attempt=0,
                model_path="models/gemini-3.8-flash",
                normalized_model="models/gemini-3.8-flash",
                has_yielded_data=False,
                request_ctx=None,
            )
        assert switched_2 is True

    # acc_u0 completes Stage 1 (force_tab=False) + Stage 2 (force_tab=True);
    # acc_u1 sharing the same cookie_id is deduplicated by cooldown with 0 extra calls.
    assert mock_request_refresh.await_count == 2
    assert [
        call.kwargs["force_tab"] for call in mock_request_refresh.await_args_list
    ] == [False, True]
