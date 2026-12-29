"""401/登录态失效时低频兜底刷新 PG 标签页恢复机制单元测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from aistudio_api.api.state import runtime_state
from aistudio_api.application import api_service_gemini
from aistudio_api.domain.errors import SessionExpiredError


def _make_fake_account(
    acc_id: str = "acc_u0", cookie_id: str = "cookie_shared", auth_user: str = "0"
):
    return SimpleNamespace(
        id=acc_id,
        cookie_id=cookie_id,
        email=f"{acc_id}@example.com",
        auth_user=auth_user,
        tier="Free",
        enabled=True,
    )


@pytest.fixture(autouse=True)
def _reset_throttles():
    api_service_gemini._LAST_BROWSER_REFRESH.clear()
    api_service_gemini._LAST_FORCE_TAB_RECOVERY.clear()
    api_service_gemini._LAST_BROWSER_NEEDS_LOGIN.clear()
    yield
    api_service_gemini._LAST_BROWSER_REFRESH.clear()
    api_service_gemini._LAST_FORCE_TAB_RECOVERY.clear()
    api_service_gemini._LAST_BROWSER_NEEDS_LOGIN.clear()


@pytest.mark.asyncio
async def test_local_sync_changed_does_not_trigger_force_tab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """纯本地同步已经拿到新 Cookie 时，直接原地重试，绝不触发 force_tab=True。"""
    acc = _make_fake_account("acc_1", "cookie_g1")
    fake_svc = SimpleNamespace(
        get_active_account=lambda: acc,
        get_account=lambda _id: acc,
        is_cookie_generation_current=lambda _id, _cid: True,
    )
    monkeypatch.setattr(runtime_state, "account_service", fake_svc)

    calls: list[dict[str, object]] = []

    async def fake_request_refresh(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "needs_login": False, "changed_count": 8}

    with (
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.is_connected",
            return_value=True,
        ),
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.request_refresh",
            new=AsyncMock(side_effect=fake_request_refresh),
        ),
    ):
        should_retry = await api_service_gemini.handle_attempt_exception(
            SessionExpiredError("WAA 签名检测登录态失效"),
            attempt=0,
            model_path="gemini-3.8-flash",
            normalized_model="gemini-3.8-flash",
        )

    assert should_retry is True
    assert len(calls) == 1
    assert calls[0]["force_tab"] is False
    assert calls[0]["reason"] == "401_recovery"


@pytest.mark.asyncio
async def test_zero_change_triggers_single_force_tab_recovery_and_respects_15m_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """本地同步 changed=0 时触发一次 force_tab=True 兜底；同浏览器组 15 分钟内不得重复触发。"""
    acc1 = _make_fake_account("acc_u0", "cookie_same", "0")
    acc2 = _make_fake_account("acc_u6", "cookie_same", "6")
    current = {"acc": acc1}
    fake_svc = SimpleNamespace(
        get_active_account=lambda: current["acc"],
        get_account=lambda _id: current["acc"],
        is_cookie_generation_current=lambda _id, _cid: True,
    )
    monkeypatch.setattr(runtime_state, "account_service", fake_svc)
    monkeypatch.setattr(runtime_state, "rotator", None)

    calls: list[dict[str, object]] = []

    async def fake_request_refresh(**kwargs):
        calls.append(kwargs)
        if kwargs.get("force_tab"):
            return {"ok": True, "needs_login": False, "changed_count": 8}
        return {"ok": True, "needs_login": False, "changed_count": 0}

    with (
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.is_connected",
            return_value=True,
        ),
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.request_refresh",
            new=AsyncMock(side_effect=fake_request_refresh),
        ),
    ):
        # 第一次：先本地同步 (changed=0) -> 自动兜底 force_tab=True (changed=8) -> 原地重试
        should_retry = await api_service_gemini.handle_attempt_exception(
            SessionExpiredError("隔离登录态失效"),
            attempt=0,
            model_path="gemini-3.8-flash",
            normalized_model="gemini-3.8-flash",
        )
        assert should_retry is True
        assert len(calls) == 2
        assert calls[0]["force_tab"] is False
        assert calls[1]["force_tab"] is True
        assert calls[1]["reason"] == "401_tab_recovery"

        # 模拟 10 分钟后普通本地冷却放开，但仍在 15 分钟 force_tab 冷却期内
        api_service_gemini._LAST_BROWSER_REFRESH.clear()
        current["acc"] = acc2
        with pytest.raises(HTTPException):
            await api_service_gemini.handle_attempt_exception(
                SessionExpiredError("隔离登录态失效"),
                attempt=0,
                model_path="gemini-3.8-flash",
                normalized_model="gemini-3.8-flash",
            )

    # 第三次调用只能是 force_tab=False，不能再触发 force_tab=True
    assert len(calls) == 3
    assert calls[2]["force_tab"] is False


@pytest.mark.asyncio
async def test_needs_login_never_triggers_force_tab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """浏览器本身已退出登录（needs_login=True）时，绝不触发 force_tab 刷新。"""
    acc = _make_fake_account("acc_logged_out", "cookie_out")
    fake_svc = SimpleNamespace(
        get_active_account=lambda: acc,
        get_account=lambda _id: acc,
        is_cookie_generation_current=lambda _id, _cid: True,
    )
    monkeypatch.setattr(runtime_state, "account_service", fake_svc)
    monkeypatch.setattr(runtime_state, "rotator", None)

    calls: list[dict[str, object]] = []

    async def fake_request_refresh(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "needs_login": True, "changed_count": 0}

    with (
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.is_connected",
            return_value=True,
        ),
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.request_refresh",
            new=AsyncMock(side_effect=fake_request_refresh),
        ),
        pytest.raises(HTTPException),
    ):
        await api_service_gemini.handle_attempt_exception(
            SessionExpiredError("隔离登录态失效"),
            attempt=0,
            model_path="gemini-3.8-flash",
            normalized_model="gemini-3.8-flash",
        )

    assert len(calls) == 1
    assert calls[0]["force_tab"] is False


@pytest.mark.asyncio
async def test_force_tab_never_falls_back_to_unrelated_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """多浏览器场景下，若账号所属浏览器离线而另一浏览器在线，force_tab=True 必须拒绝下发，绝不触碰其他浏览器。"""
    import time

    from aistudio_api.infrastructure.browser import extension_bridge

    acc = _make_fake_account("acc_edge_owner", "cookie_edge_only")
    fake_svc = SimpleNamespace(get_account=lambda _id: acc)
    monkeypatch.setattr(runtime_state, "account_service", fake_svc)

    # 当前只有 Chrome 实例在线，但 acc_edge_owner 归属于离线的 Edge 实例
    fake_instances = {
        "br_other_chrome": {
            "instance_id": "br_other_chrome",
            "browser_hint": "chrome",
            "browser_label": "Google Chrome",
            "last_seen_at": time.time(),
            "pending_command": None,
            "wait_event": None,
        }
    }
    fake_records = {
        "br_owner_edge": {
            "instance_id": "br_owner_edge",
            "account_ids": ["acc_edge_owner"],
            "cookie_ids": ["cookie_edge_only"],
        },
        "br_other_chrome": {
            "instance_id": "br_other_chrome",
            "account_ids": ["acc_chrome_other"],
            "cookie_ids": ["cookie_chrome_other"],
        },
    }

    monkeypatch.setattr(extension_bridge, "_instances", fake_instances)
    monkeypatch.setattr(
        extension_bridge, "_load_instance_records", lambda: fake_records
    )
    monkeypatch.setattr(
        extension_bridge, "load_launcher_prefs", lambda: {"consent": "accepted"}
    )

    res = await extension_bridge.request_refresh(
        account_id="acc_edge_owner",
        force_tab=True,
        strict_account_binding=True,
        reason="401_tab_recovery",
        timeout=2.0,
    )

    assert res["ok"] is False
    assert res["via"] == "owner_browser_offline"
    assert fake_instances["br_other_chrome"]["pending_command"] is None


@pytest.mark.asyncio
async def test_local_sync_changed_but_still_401_immediately_escalates_to_force_tab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """复现 19:47 事故：第 1 次纯本地同步虽返回 changed=8 但原地重试仍 401 时，第 2 次必须立刻触发 force_tab=True 兜底。"""
    acc = _make_fake_account("acc_77b3c4e9", "cookie_ba95edf5", "2")
    fake_svc = SimpleNamespace(
        get_active_account=lambda: acc,
        get_account=lambda _id: acc,
        is_cookie_generation_current=lambda _id, _cid: True,
    )
    monkeypatch.setattr(runtime_state, "account_service", fake_svc)
    monkeypatch.setattr(runtime_state, "rotator", None)

    calls: list[dict[str, object]] = []

    async def fake_request_refresh(**kwargs):
        calls.append(kwargs)
        # 无论 force_tab=False 还是 True 都返回 changed=8（模拟第一次只变了次要 Cookie）
        return {"ok": True, "needs_login": False, "changed_count": 8}

    with (
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.is_connected",
            return_value=True,
        ),
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.request_refresh",
            new=AsyncMock(side_effect=fake_request_refresh),
        ),
    ):
        # 第 1 次 401：先走纯本地同步（0 请求 Google），拿到 changed=8 -> 返回 True 原地重试
        r1 = await api_service_gemini.handle_attempt_exception(
            SessionExpiredError("认证失效 (HTTP 401)"),
            attempt=0,
            model_path="gemini-3.5-flash-lite",
            normalized_model="gemini-3.5-flash-lite",
        )
        assert r1 is True
        assert len(calls) == 1
        assert calls[0]["force_tab"] is False

        # 第 2 次（紧接着 0.2s 后原地重试依然 401）：此时纯本地在 10 分钟冷却内，
        # 但必须解耦触发第 2 级后台静默刷所属浏览器 PG 标签页！
        r2 = await api_service_gemini.handle_attempt_exception(
            SessionExpiredError("认证失效 (HTTP 401)"),
            attempt=1,
            model_path="gemini-3.5-flash-lite",
            normalized_model="gemini-3.5-flash-lite",
        )
        assert r2 is True
        assert len(calls) == 2
        assert calls[1]["force_tab"] is True
        assert calls[1]["strict_account_binding"] is True
        assert calls[1]["reason"] == "401_tab_recovery"

        # 第 3 次若依然 401：两级冷却均已用掉，绝不能死循环再刷，直接抛出
        with pytest.raises(HTTPException):
            await api_service_gemini.handle_attempt_exception(
                SessionExpiredError("认证失效 (HTTP 401)"),
                attempt=2,
                model_path="gemini-3.5-flash-lite",
                normalized_model="gemini-3.5-flash-lite",
            )
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_concurrent_chat_and_model_discovery_401_share_single_flight_and_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """对话链路与模型拉取并发遇到同一浏览器会话 401 时，必须共用单飞锁与全局冷却，绝不重复向扩展发刷新指令。"""
    import asyncio

    from aistudio_api.application.session_recovery import recover_session_on_401

    calls: list[dict[str, object]] = []

    async def fake_request_refresh(**kwargs):
        calls.append(kwargs)
        await asyncio.sleep(0.05)
        if kwargs.get("force_tab"):
            return {
                "ok": True,
                "needs_login": False,
                "changed_count": 4,
                "updated_count": 4,
            }
        return {
            "ok": True,
            "needs_login": False,
            "changed_count": 0,
            "updated_count": 0,
        }

    with (
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.is_connected",
            return_value=True,
        ),
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.request_refresh",
            new=AsyncMock(side_effect=fake_request_refresh),
        ),
    ):
        r_chat, r_models = await asyncio.gather(
            recover_session_on_401(
                account_id="acc_u0",
                cookie_id="cookie_shared_browser",
                local_reason="401_recovery",
                tab_reason="401_tab_recovery",
            ),
            recover_session_on_401(
                account_id="acc_u2",
                cookie_id="cookie_shared_browser",
                local_reason="model_discovery_401",
                tab_reason="model_discovery_401_tab",
            ),
        )

    # 先拿到锁的一方完成 Stage 1 + Stage 2；等待方进锁后复用同会话并发续票结果，零重复请求
    assert r_chat.recovered is True and r_models.recovered is True
    assert len(calls) == 2
    assert [c["force_tab"] for c in calls] == [False, True]
    assert calls[0]["strict_account_binding"] is False
    assert calls[1]["strict_account_binding"] is True


@pytest.mark.asyncio
async def test_manual_clear_cooldown_resets_session_recovery_throttle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用户在控制台手动点「恢复」清除冷却后，必须同步清除 10m/15m 续票冷却，允许立即再次尝试后台刷新网页。"""
    import httpx

    from aistudio_api.api.app import app
    from aistudio_api.application import session_recovery

    acc = _make_fake_account("acc_manual_recover", "cookie_manual_grp")
    fake_svc = SimpleNamespace(
        get_active_account=lambda: acc,
        get_account=lambda _id: acc,
        is_cookie_generation_current=lambda _id, _cid: True,
    )
    fake_rotator = SimpleNamespace(
        clear_cooldown=lambda *_a, **_kw: None,
        clear_all_cooldowns=lambda *_a, **_kw: None,
        get_all_stats=dict,
    )
    monkeypatch.setattr(runtime_state, "account_service", fake_svc)
    monkeypatch.setattr(runtime_state, "rotator", fake_rotator)

    session_recovery.LAST_LOCAL_SYNC["cookie_manual_grp"] = 1e12
    session_recovery.LAST_TAB_RECOVERY["cookie_manual_grp"] = 1e12
    session_recovery.LAST_NEEDS_LOGIN["cookie_manual_grp"] = 1e12

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/rotation/clear-cooldown",
            json={"account_id": "acc_manual_recover"},
        )
        assert resp.status_code == 200

    assert "cookie_manual_grp" not in session_recovery.LAST_LOCAL_SYNC
    assert "cookie_manual_grp" not in session_recovery.LAST_TAB_RECOVERY
    assert "cookie_manual_grp" not in session_recovery.LAST_NEEDS_LOGIN
