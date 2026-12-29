"""针对安全与稳定性审计 CORE-01 ~ CORE-17 及跨模块契约的回归单元测试。"""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.responses import StreamingResponse

from aistudio_api.application import (
    account_orchestrator,
    api_service_gemini,
    cookie_keepalive,
    session_recovery,
)
from aistudio_api.application.account_rotator import (
    AccountRotator,
    AccountStats,
    get_seconds_until_pacific_midnight,
)
from aistudio_api.application.account_service import AccountService
from aistudio_api.application.cache_replay import (
    CompleteReplayHub,
    StreamReplayHub,
    replay_scope_from_request,
)
from aistudio_api.application.chat_service import encode_schema_to_wire
from aistudio_api.application.openai_compat import (
    openai_request_to_gemini,
    sanitize_json_schema_for_gemini,
)
from aistudio_api.domain.errors import (
    AuthError,
    ModelUnavailableForAccountError,
    TransportError,
    UsageLimitExceeded,
    is_zero_quota_limit_error,
    parse_upstream_grpc_error,
)
from aistudio_api.domain.quota_error_parser import QuotaErrorInfo, _get_jspb_field
from aistudio_api.infrastructure.account.account_store import AccountMeta, AccountStore
from aistudio_api.infrastructure.gateway import h2_keepalive, model_defaults
from aistudio_api.infrastructure.gateway.client import AIStudioClient, PreparedRequest
from aistudio_api.infrastructure.gateway.model_discovery import ModelDiscoveryService
from aistudio_api.infrastructure.gateway.session import GatewaySession, SessionContext
from aistudio_api.infrastructure.gateway.stream_parser import (
    IncrementalJSONStreamParser,
)
from aistudio_api.infrastructure.gateway.streaming import StreamingGateway
from aistudio_api.infrastructure.gateway.transport import HTTPStreamTransport
from aistudio_api.infrastructure.gateway.wire_parser import (
    _decode_wire_value,
    _parse_auxiliary_rpc_array,
)
from aistudio_api.infrastructure.waa import daemon as waa_daemon
from aistudio_api.infrastructure.waa.daemon import (
    LocalSignerProcess,
    is_signer_maintenance_mode,
    redact_proxy_for_log,
    set_signer_maintenance_mode,
)


def _save_acc(
    service: AccountService,
    *,
    name: str,
    email: str,
    sid: str,
    cookie_id: str,
    tier: str = "Free",
    enabled: bool = True,
    needs_verification: bool = False,
) -> AccountMeta:
    acc = service.save_account_from_cookies(
        name=name,
        email=email,
        storage_state={
            "cookies": [
                {"name": "SID", "value": sid, "domain": ".google.com"},
                {"name": "SAPISID", "value": f"sap_{sid}", "domain": ".google.com"},
            ]
        },
        tier=tier,
        cookie_id=cookie_id,
    )
    if not enabled:
        service.toggle_account_enabled(acc.id, False)
    if needs_verification:
        service._store.mark_needs_verification(acc.id, reason="risk_check")
    refreshed = service.get_account(acc.id)
    assert refreshed is not None
    return refreshed


# ---------------------------------------------------------------------------
# 跨模块契约 + CORE-01 / CORE-02
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_activate_account_locked_enforces_health_and_updates_switch_time(
    tmp_path: Path,
) -> None:
    store = AccountStore(accounts_dir=tmp_path / "accounts")
    service = AccountService(store)
    session = GatewaySession()

    disabled = _save_acc(
        service,
        name="Disabled",
        email="dis@example.com",
        sid="sid_dis",
        cookie_id="cid_dis",
        enabled=False,
    )
    verify = _save_acc(
        service,
        name="Verify",
        email="ver@example.com",
        sid="sid_ver",
        cookie_id="cid_ver",
        needs_verification=True,
    )
    healthy = _save_acc(
        service,
        name="Healthy",
        email="ok@example.com",
        sid="sid_ok",
        cookie_id="cid_ok",
    )

    with pytest.raises(ValueError, match="禁用"):
        await account_orchestrator.activate_account_locked(
            disabled.id, account_svc=service, session=session, require_enabled=True
        )
    with pytest.raises(ValueError, match="验证"):
        await account_orchestrator.activate_account_locked(
            verify.id, account_svc=service, session=session, require_enabled=True
        )

    before_ts = account_orchestrator._last_switch_time
    meta = await account_orchestrator.activate_account_locked(
        healthy.id, account_svc=service, session=session, require_enabled=True
    )
    assert meta.id == healthy.id
    assert session.active_context is not None
    assert session.active_context.cookie_id == "cid_ok"
    assert account_orchestrator._last_switch_time >= before_ts


@pytest.mark.asyncio
async def test_failover_after_delete_locked_skips_unhealthy_and_clears_when_empty(
    tmp_path: Path,
) -> None:
    store = AccountStore(accounts_dir=tmp_path / "accounts")
    service = AccountService(store)
    session = GatewaySession()

    active = _save_acc(
        service,
        name="Active",
        email="a@example.com",
        sid="sid_a",
        cookie_id="cid_a",
    )
    _save_acc(
        service,
        name="Disabled",
        email="d@example.com",
        sid="sid_d",
        cookie_id="cid_d",
        enabled=False,
    )
    _save_acc(
        service,
        name="Verify",
        email="v@example.com",
        sid="sid_v",
        cookie_id="cid_v",
        needs_verification=True,
    )
    healthy = _save_acc(
        service,
        name="Healthy",
        email="h@example.com",
        sid="sid_h",
        cookie_id="cid_h",
    )
    await account_orchestrator.activate_account_locked(
        active.id, account_svc=service, session=session
    )

    store.delete_account(active.id)
    new_id = await account_orchestrator.failover_after_delete_locked(
        account_svc=service, session=session
    )
    assert new_id == healthy.id
    assert session.active_context is not None
    assert session.active_context.cookie_id == "cid_h"

    # 删除唯一健康账号后，仅剩禁用和需验证账号 -> 必须清空内存会话与活跃账号
    store.delete_account(healthy.id)
    none_id = await account_orchestrator.failover_after_delete_locked(
        account_svc=service, session=session
    )
    assert none_id is None
    assert store.get_active_account() is None
    assert not session.is_ready
    assert session.active_context is None or (
        session.active_context.auth_file is None
        and session.active_context.cookies == {}
    )


@pytest.mark.asyncio
async def test_activate_account_keeps_previous_registry_active_when_session_fails(
    tmp_path: Path,
) -> None:
    store = AccountStore(accounts_dir=tmp_path / "accounts")
    service = AccountService(store)
    session = GatewaySession()

    first = _save_acc(
        service, name="First", email="1@example.com", sid="s1", cookie_id="c1"
    )
    second = _save_acc(
        service, name="Second", email="2@example.com", sid="s2", cookie_id="c2"
    )
    await service.activate_account(first.id, session)
    assert store.get_active_account() is not None
    assert store.get_active_account().id == first.id

    with (
        patch.object(
            session,
            "transition_to_account",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
        pytest.raises(RuntimeError, match="boom"),
    ):
        await service.activate_account(second.id, session)

    # 切号异常时，注册表活跃号不能被撕裂切到 second
    active_after = store.get_active_account()
    assert active_after is not None and active_after.id == first.id


def test_orchestrator_removed_out_of_lock_reread_helper() -> None:
    assert not hasattr(account_orchestrator, "_resolve_active_session_context")


# ---------------------------------------------------------------------------
# OPS-03: waa-signer 维护态阻断
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_signer_maintenance_mode_blocks_ensure_started(tmp_path: Path) -> None:
    fake_bin = tmp_path / "waa-signer.exe"
    fake_bin.write_text("stub", encoding="utf-8")
    proc = LocalSignerProcess(binary_path=fake_bin)

    set_signer_maintenance_mode(True)
    try:
        assert is_signer_maintenance_mode() is True
        with (
            patch("asyncio.create_subprocess_exec") as mock_spawn,
            pytest.raises(
                TransportError,
                match="Service is applying an update, please retry shortly",
            ),
        ):
            await proc.ensure_started()
        mock_spawn.assert_not_called()
    finally:
        set_signer_maintenance_mode(False)
        assert is_signer_maintenance_mode() is False


# ---------------------------------------------------------------------------
# CORE-03: cookie_id 代际隔离三处漏检
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rotate_account_cookies_generation_guard_and_atomic_context_replace(
    tmp_path: Path,
) -> None:
    store = AccountStore(accounts_dir=tmp_path / "accounts")
    service = AccountService(store)
    session = GatewaySession()

    acc = _save_acc(
        service, name="Acc", email="rot@example.com", sid="sid_v1", cookie_id="gen_v1"
    )
    await service.activate_account(acc.id, session)
    old_ctx = session.active_context
    assert old_ctx is not None
    old_cookies_ref = old_ctx.cookies

    # 1) 模拟并发重导（轮换期间磁盘 cookie_id 升级到 gen_v2），旧代际轮换返回 stale 且绝不原地篡改内存上下文
    async def _rotate_during_reimport(_cookies, client=None):
        del client
        store.update_account_identity(acc.id, cookie_id="gen_v2")
        return {
            "ok": True,
            "status": 200,
            "updated": ["__Secure-1PSIDTS"],
            "cookies": {**old_ctx.cookies, "__Secure-1PSIDTS": "stale_ts"},
        }

    with patch(
        "aistudio_api.infrastructure.account.cookie_parser.rotate_google_cookies",
        side_effect=_rotate_during_reimport,
    ):
        res_stale = await service.rotate_account_cookies(acc.id, session)

    assert res_stale["stale"] is True
    assert "__Secure-1PSIDTS" not in old_cookies_ref

    # 2) 当前代际 gen_v2 合法轮换 -> 必须原子替换新 SessionContext，严禁原地修改旧快照字典
    await session.transition_to_account(
        str(store.get_auth_path(acc.id)), force_refresh=True
    )
    ctx_v2 = session.active_context
    assert ctx_v2 is not None and ctx_v2.cookie_id == "gen_v2"
    ctx_v2_snapshot = dict(ctx_v2.cookies)

    async def _rotate_v2(cdict, client=None):
        del client
        cdict["__Secure-1PSIDTS"] = "fresh_v2_ts"
        return {
            "ok": True,
            "status": 200,
            "updated": ["__Secure-1PSIDTS"],
            "cookies": dict(cdict),
        }

    with patch(
        "aistudio_api.infrastructure.account.cookie_parser.rotate_google_cookies",
        side_effect=_rotate_v2,
    ):
        res_ok = await service.rotate_account_cookies(acc.id, session)

    assert res_ok["ok"] is True
    assert session.active_context is not ctx_v2
    assert session.active_context is not None
    assert session.active_context.cookies.get("__Secure-1PSIDTS") == "fresh_v2_ts"
    # 旧在飞快照未被原地篡改
    assert ctx_v2.cookies == ctx_v2_snapshot


@pytest.mark.asyncio
async def test_cookie_keepalive_empty_cookie_id_and_no_stale_before_fallback(
    tmp_path: Path,
) -> None:
    auth_path = tmp_path / "auth.json"
    auth_path.write_text(
        json.dumps({"cookies": [{"name": "SID", "value": "sid1"}]}), encoding="utf-8"
    )
    account = AccountMeta(
        id="acc_legacy",
        name="Legacy",
        email="legacy@example.com",
        created_at="2026-01-01",
        cookie_id=None,
    )
    mock_store = MagicMock()
    mock_store.update_account_cookies.return_value = ["acc_legacy"]
    fake_service = SimpleNamespace(
        get_account=lambda _aid: account,
        get_account_auth_path=lambda _aid: auth_path,
        is_cookie_generation_current=lambda _aid, _cid: True,
        update_account_cookies=mock_store.update_account_cookies,
        rotate_account_cookies=AsyncMock(
            return_value={
                "ok": True,
                "status": 200,
                "updated": ["__Secure-1PSIDTS"],
                "cookies": {"SID": "sid_before", "__Secure-1PSIDTS": "ts_new"},
            }
        ),
        _store=mock_store,
    )

    # 1) 读盘返回 {}（模拟读盘失败）时，严禁回退旧 before 覆盖 auth.json
    load_calls = 0

    def _flaky_load(_p):
        nonlocal load_calls
        load_calls += 1
        return {"SID": "sid_before"} if load_calls == 1 else {}

    with (
        patch(
            "aistudio_api.api.state.runtime_state",
            SimpleNamespace(account_service=fake_service, client=None, rotator=None),
        ),
        patch(
            "aistudio_api.infrastructure.account.cookie_parser.load_cookies_from_auth_file",
            side_effect=_flaky_load,
        ),
        patch(
            "aistudio_api.infrastructure.account.cookie_parser.probe_aistudio_session",
            new=AsyncMock(return_value=(True, "ok")),
        ),
    ):
        res = await cookie_keepalive.refresh_account("acc_legacy", reason="test")
    assert res["ok"] is True
    mock_store.update_account_cookies.assert_not_called()

    # 2) 正常读盘且探活带新 Cookie 时，cookie_id=None 必须转成 expected_cookie_id=""（禁止传 None 跳过锁内校验）
    async def _probe_mutates(cdict):
        cdict["__Secure-1PSIDTS"] = "ts_from_probe"
        return True, "ok"

    with (
        patch(
            "aistudio_api.api.state.runtime_state",
            SimpleNamespace(account_service=fake_service, client=None, rotator=None),
        ),
        patch(
            "aistudio_api.infrastructure.account.cookie_parser.load_cookies_from_auth_file",
            return_value={"SID": "sid_before"},
        ),
        patch(
            "aistudio_api.infrastructure.account.cookie_parser.probe_aistudio_session",
            side_effect=_probe_mutates,
        ),
    ):
        res_ok = await cookie_keepalive.refresh_account("acc_legacy", reason="test")
    assert res_ok["ok"] is True
    assert (
        mock_store.update_account_cookies.call_args.kwargs["expected_cookie_id"] == ""
    )


@pytest.mark.asyncio
async def test_api_service_gemini_stale_generation_blocks_model_unsupported_and_429_passes_cookie_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acc = AccountMeta(
        id="acc_1",
        name="A1",
        email="a1@example.com",
        created_at="2026-01-01",
        cookie_id="gen_new",
    )
    mock_rotator = MagicMock()
    mock_svc = SimpleNamespace(
        get_active_account=lambda: acc,
        get_account=lambda aid: acc if aid == "acc_1" else None,
        is_cookie_generation_current=lambda aid, cid: (
            aid == "acc_1" and cid == "gen_new"
        ),
    )
    monkeypatch.setattr(api_service_gemini.runtime_state, "account_service", mock_svc)
    monkeypatch.setattr(api_service_gemini.runtime_state, "rotator", mock_rotator)
    monkeypatch.setattr(api_service_gemini.runtime_state, "record", MagicMock())

    stale_ctx = SessionContext(
        auth_file="accounts/acc_1/auth.json",
        cookie_id="gen_old",
        cookies={"SID": "old"},
    )
    mock_switch = AsyncMock(return_value=True)
    monkeypatch.setattr(api_service_gemini, "try_switch_account", mock_switch)

    # 旧代际 ModelUnavailableForAccountError 不得误封新会话模型
    ret1 = await api_service_gemini.handle_attempt_exception(
        ModelUnavailableForAccountError("not allowed"),
        attempt=0,
        model_path="gemini-4-argon",
        normalized_model="models/gemini-4-argon",
        request_ctx=stale_ctx,
    )
    assert ret1 is True
    mock_rotator.record_model_unsupported.assert_not_called()

    # 旧代际 429 zero_quota 同样不得误封新会话，且切号必须透传 expected_cookie_id
    zero_err = UsageLimitExceeded(
        "zero quota", quota_info=QuotaErrorInfo(limit=0, is_daily=True)
    )
    ret2 = await api_service_gemini.handle_attempt_exception(
        zero_err,
        attempt=0,
        model_path="gemini-4-argon",
        normalized_model="models/gemini-4-argon",
        request_ctx=stale_ctx,
    )
    assert ret2 is True
    mock_rotator.record_model_unsupported.assert_not_called()
    assert mock_switch.await_args is not None
    assert mock_switch.await_args.kwargs["expected_cookie_id"] == "gen_old"


# ---------------------------------------------------------------------------
# CORE-04 / CORE-12 / OPS-11 / OPS-13 / AUTH-09
# ---------------------------------------------------------------------------


def test_model_defaults_keepalive_atomic_init_duplicate_keys_and_cache_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) set_cookie_keepalive 原子写入且不留固定 .json.tmp
    fake_settings = SimpleNamespace(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr("aistudio_api.config.settings", fake_settings, raising=False)
    updated = model_defaults.set_cookie_keepalive({"interval_minutes": 45})
    assert updated["interval_minutes"] == 45.0
    override_path = tmp_path / "data" / "keepalive_override.json"
    assert override_path.is_file()
    assert not (tmp_path / "data" / "keepalive_override.json.tmp").exists()

    # 2) ensure_config_file_initialized 从 defaults/config.yaml 初始化缺失的 config.yaml
    init_target = tmp_path / "fresh" / "config.yaml"
    assert model_defaults.ensure_config_file_initialized(init_target) is True
    assert init_target.is_file()
    assert model_defaults.ensure_config_file_initialized(init_target) is False

    # 3) validate_config_sections 拒绝重复 api_keys 且错误文案不回显密钥明文
    secret = "sk-super-secret-duplicate-token-999"
    with pytest.raises(ValueError, match="重复") as exc_info:
        model_defaults.validate_config_sections(
            {"api_keys": [secret, {"key": secret, "label": "dup"}]}
        )
    assert secret not in str(exc_info.value)

    # 4) (st_mtime_ns, st_size) 缓存键：同秒改写文件长度变更立即生效
    cfg_file = tmp_path / "hot.yaml"
    cfg_file.write_text("api_keys:\n  - key_alpha\n", encoding="utf-8")
    model_defaults.invalidate_config_cache()
    assert "key_alpha" in model_defaults.get_configured_api_keys(cfg_file)
    cfg_file.write_text(
        "api_keys:\n  - key_alpha\n  - key_beta_longer\n", encoding="utf-8"
    )
    assert "key_beta_longer" in model_defaults.get_configured_api_keys(cfg_file)


def test_account_store_sibling_sync_preserves_domains(tmp_path: Path) -> None:
    store = AccountStore(accounts_dir=tmp_path / "accounts")
    a0 = store.save_account(
        name="U0",
        email="u0@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "shared_sap", "domain": ".google.com"},
                {"name": "SID", "value": "shared_sid", "domain": ".google.com"},
                {
                    "name": "__Secure-1PSIDTS",
                    "value": "ts_old",
                    "domain": ".google.com",
                },
                {"name": "OSID", "value": "osid_0", "domain": "aistudio.google.com"},
            ]
        },
        auth_user="0",
        cookie_id="cid_shared",
    )
    a1 = store.save_account(
        name="U1",
        email="u1@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "shared_sap", "domain": ".google.com"},
                {"name": "SID", "value": "shared_sid", "domain": ".google.com"},
                {
                    "name": "__Secure-1PSIDTS",
                    "value": "ts_newer",
                    "domain": ".google.com",
                },
                {"name": "OSID", "value": "osid_1", "domain": "aistudio.google.com"},
            ]
        },
        auth_user="1",
        cookie_id="cid_shared",
    )
    # 触发同源兄弟同步（a1 带更新后的 __Secure-1PSIDTS）
    with store._lock:
        reg = store._load_registry()
        reg.accounts[a1.id].last_rotated_at = 2000.0
        reg.accounts[a0.id].last_rotated_at = 1000.0
        store._sync_sibling_cookies_locked(reg)

    raw_a0 = json.loads(store.get_auth_path(a0.id).read_text(encoding="utf-8"))
    by_name = {c["name"]: c for c in raw_a0["cookies"]}
    assert by_name["__Secure-1PSIDTS"]["value"] == "ts_newer"
    assert by_name["OSID"]["domain"] == "aistudio.google.com"
    assert by_name["SAPISID"]["domain"] == ".google.com"


# ---------------------------------------------------------------------------
# CORE-05 / CORE-08 / CORE-09 / AUTH-04: waa daemon & transport
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daemon_drain_timeout_reap_active_rpcs_restart_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        redact_proxy_for_log("http://alice:topsecret@127.0.0.1:7897")
        == "http://***@127.0.0.1:7897"
    )
    assert "topsecret" not in redact_proxy_for_log(
        "socks5://alice:topsecret@127.0.0.1:10808"
    )
    assert redact_proxy_for_log(None) == "直连/TUN"

    fake_bin = tmp_path / "waa-signer.exe"
    fake_bin.write_text("stub", encoding="utf-8")
    proc = LocalSignerProcess(binary_path=fake_bin)

    # 1) has_active_rpcs 必须计入 _pending
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[dict[str, object]] = loop.create_future()
    proc._pending["req-1"] = fut
    assert proc.has_active_rpcs is True
    proc._pending.clear()
    assert proc.has_active_rpcs is False

    # 2) _stop_unlocked stdin.drain() 卡死时必须超时退出并 terminate/wait（绝不死锁）
    monkeypatch.setattr(waa_daemon, "_STOP_DRAIN_TIMEOUT", 0.05)

    class _HangingStdin:
        def __init__(self) -> None:
            self.closed = False

        def write(self, _data: bytes) -> None:
            pass

        async def drain(self) -> None:
            await asyncio.sleep(60)

        def close(self) -> None:
            self.closed = True

    fake_sub = MagicMock()
    fake_sub.pid = 4242
    fake_sub.returncode = None
    fake_sub.stdin = _HangingStdin()
    fake_sub.wait = AsyncMock(return_value=0)
    fake_sub.terminate = MagicMock()
    fake_sub.kill = MagicMock()
    proc._proc = fake_sub

    await asyncio.wait_for(proc.stop(), timeout=1.5)
    assert fake_sub.stdin.closed is True
    assert fake_sub.wait.await_count >= 1
    assert proc._proc is None

    # 3) restart_if_idle 校验 target_proc、在途 RPC 与冷却节流
    sub_alive = MagicMock()
    sub_alive.pid = 7777
    sub_alive.returncode = None
    sub_alive.stdin = None
    sub_alive.wait = AsyncMock(return_value=0)
    stdout_task = asyncio.create_task(asyncio.sleep(60))
    proc._proc = sub_alive
    proc._stdout_task = stdout_task
    proc._pending["in-flight"] = loop.create_future()
    assert await proc.restart_if_idle(sub_alive, min_interval=5.0) is False
    proc._pending.clear()
    assert await proc.restart_if_idle(MagicMock(), min_interval=5.0) is False
    assert await proc.restart_if_idle(sub_alive, min_interval=5.0) is True
    # 冷却期内二次重启被节流拒绝
    stdout_task2 = asyncio.create_task(asyncio.sleep(60))
    proc._proc = sub_alive
    proc._stdout_task = stdout_task2
    assert await proc.restart_if_idle(sub_alive, min_interval=5.0) is False
    stdout_task2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stdout_task2

    # 4) proof.mint 超时自动向 Go 发送 rpc.cancel
    proc._proc = sub_alive
    sub_alive.stdin = MagicMock()
    sub_alive.stdin.write = MagicMock()
    sub_alive.stdin.drain = AsyncMock()
    sent_cancels: list[int] = []

    async def _capture_cancel(req_id: int, *, target_proc=None) -> None:
        del target_proc
        sent_cancels.append(req_id)

    monkeypatch.setattr(proc, "_send_cancel", _capture_cancel)
    monkeypatch.setattr(proc, "ensure_started", AsyncMock())
    with pytest.raises(TransportError, match="超时"):
        await proc.request("proof.mint", {"prompt": "hi"}, timeout=0.02)
    await asyncio.sleep(0.02)
    assert len(sent_cancels) == 1


@pytest.mark.asyncio
async def test_transport_ipc_aclosing_shielded_release_and_http2_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) IPC stream 提前 break 时必须通过 aclosing 及时关闭底层生成器
    closed_ipc = False

    class _FakeIpc:
        is_running = True

        async def stream_request(self, _method: str, _params=None, *, timeout=900.0):
            nonlocal closed_ipc
            try:
                yield {"event": "response", "ok": True, "status": 200}
                yield {"event": "chunk", "ok": True, "encoding": "utf8", "data": "a"}
                yield {"event": "chunk", "ok": True, "encoding": "utf8", "data": "b"}
            finally:
                closed_ipc = True

    transport = HTTPStreamTransport(ipc_process=_FakeIpc(), use_ipc=True)  # type: ignore[arg-type]
    async with aclosing(
        transport.send_streaming_request(
            url="https://alkalimakersuite-pa.clients6.google.com/$rpc/test",
            headers={},
            body="[]",
            cookies={"SAPISID": "sap"},
        )
    ) as stream_events:
        async for tag, _payload in stream_events:
            if tag == "chunk":
                break
    assert closed_ipc is True

    # 2) resp.aclose() 被 CancelledError 打断时，_release_httpx_client 仍必被调用（零引用泄漏）
    t_http = HTTPStreamTransport(use_ipc=False)
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.headers = httpx.Headers()
    fake_resp.aclose = AsyncMock(side_effect=asyncio.CancelledError())

    async def _aiter_bytes():
        yield b"chunk1"
        raise asyncio.CancelledError

    fake_resp.aiter_bytes = _aiter_bytes
    fake_client = MagicMock()
    fake_client.is_closed = False
    fake_client.build_request = MagicMock(return_value="req")
    fake_client.send = AsyncMock(return_value=fake_resp)
    monkeypatch.setattr(
        t_http, "_get_client", AsyncMock(return_value=(fake_client, True))
    )

    with pytest.raises(asyncio.CancelledError):
        async for _ in t_http.send_streaming_request(
            url="https://example.test/stream", headers={}, body="{}"
        ):
            pass
    assert t_http._httpx_refs == {}

    # 3) SOCKS 单次 force_http1=True 回退后，下一次普通请求自动恢复 HTTP/2
    t_h2 = HTTPStreamTransport(use_ipc=False, proxy_url="")
    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.transport._http2_enabled", lambda: True
    )
    try:
        c1, _ = await t_h2._get_client(force_http1=True)
        assert t_h2._client_http2 is False
        c2, _ = await t_h2._get_client(force_http1=False)
        assert t_h2._client_http2 is True
        assert c2 is not c1
    finally:
        await t_h2.close()


# ---------------------------------------------------------------------------
# CORE-06: cache_replay 上限保护、取消安全与隔离域
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cache_replay_caps_shielded_cancel_and_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "aistudio_api.application.cache_replay.is_cache_replay_enabled", lambda: True
    )

    # 1) replay_scope_from_request：API Key 用完整 64 位 SHA-256；无 Token 纳入 client_ip
    req_key = SimpleNamespace(
        state=SimpleNamespace(api_key_token="sk-test-token", api_key_label=None),
        headers={},
        client=SimpleNamespace(host="10.0.0.1"),
    )
    scope_key = replay_scope_from_request(req_key)  # type: ignore[arg-type]
    assert scope_key.startswith("key:") and len(scope_key) == 4 + 64

    req_lan_a = SimpleNamespace(
        state=SimpleNamespace(api_key_token=None, api_key_label="局域网免密"),
        headers={},
        client=SimpleNamespace(host="192.168.1.10"),
    )
    req_lan_b = SimpleNamespace(
        state=SimpleNamespace(api_key_token=None, api_key_label="局域网免密"),
        headers={},
        client=SimpleNamespace(host="192.168.1.20"),
    )
    assert replay_scope_from_request(req_lan_a) != replay_scope_from_request(req_lan_b)  # type: ignore[arg-type]

    # 2) max_active_entries 达到上限自动退化直连透传 (X-Cache-Replay: bypass)
    hub = StreamReplayHub(max_active_entries=1, max_total_bytes=1024)
    gate = asyncio.Event()

    async def _slow_factory() -> StreamingResponse:
        async def _gen():
            yield 'data: {"candidates":[{"content":{"parts":[{"text":"first"}]}}]}\n\n'
            await gate.wait()

        return StreamingResponse(_gen(), media_type="text/event-stream")

    resp1, hit1 = await hub.attach_or_start(
        key="k1", model_id="gemini-3-flash", upstream_factory=_slow_factory
    )
    assert hit1 is False and resp1.headers["X-Cache-Replay"] == "miss"

    resp2, hit2 = await hub.attach_or_start(
        key="k2", model_id="gemini-3-flash", upstream_factory=_slow_factory
    )
    assert hit2 is False and resp2.headers["X-Cache-Replay"] == "bypass"

    # 3) 取消正在运行的后台 _pump_upstream 任务时，CancelScope(shield=True) 仍必设 entry.done=True 并唤醒订阅者
    await asyncio.sleep(0.02)
    entry1 = hub._entries["k1"]
    assert entry1.bg_task is not None
    drain_task = asyncio.create_task(_drain_async_iter(resp1.body_iterator))
    await asyncio.sleep(0.02)
    entry1.bg_task.cancel()
    chunks = await asyncio.wait_for(drain_task, timeout=1.5)
    assert entry1.done is True
    assert chunks is not None
    await resp2.body_iterator.aclose()
    gate.set()

    # 4) CompleteReplayHub 容量上限同样退化直连（不写入缓存）
    chub = CompleteReplayHub(max_active_entries=1, max_total_bytes=1024)
    gate_c = asyncio.Event()

    async def _slow_prod() -> str:
        await gate_c.wait()
        return "done"

    e1, _ = chub.attach_or_start(key="c1", model_id="m", producer=_slow_prod)
    e2, _ = chub.attach_or_start(key="c2", model_id="m", producer=_slow_prod)
    assert e1.bypassed is False and e2.bypassed is True
    gate_c.set()
    await asyncio.gather(e1.bg_task, e2.bg_task)


async def _drain_async_iter(it):
    return [c async for c in it]


# ---------------------------------------------------------------------------
# CORE-07: GatewaySession.transition_to_account 代际复检
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_transition_refreshes_when_disk_cookie_id_changed(
    tmp_path: Path,
) -> None:
    acc_dir = tmp_path / "acc_x"
    acc_dir.mkdir()
    auth_file = acc_dir / "auth.json"
    meta_file = acc_dir / "meta.json"
    auth_file.write_text(
        json.dumps({"cookies": [{"name": "SID", "value": "sid_v1"}]}), encoding="utf-8"
    )
    meta_file.write_text(
        json.dumps({"id": "acc_x", "cookie_id": "cid_v1", "auth_user": "0"}),
        encoding="utf-8",
    )

    session = GatewaySession()
    ctx1 = await session.transition_to_account(str(auth_file), force_refresh=False)
    assert ctx1.cookie_id == "cid_v1"

    # 模拟磁盘同路径重导（cookie_id 变更为 cid_v2）
    auth_file.write_text(
        json.dumps({"cookies": [{"name": "SID", "value": "sid_v2"}]}), encoding="utf-8"
    )
    meta_file.write_text(
        json.dumps({"id": "acc_x", "cookie_id": "cid_v2", "auth_user": "0"}),
        encoding="utf-8",
    )
    from aistudio_api.infrastructure.account.cookie_parser import (
        invalidate_auth_cookie_cache,
        invalidate_meta_cache,
    )

    invalidate_auth_cookie_cache(auth_file)
    invalidate_meta_cache(meta_file)

    ctx2 = await session.transition_to_account(str(auth_file), force_refresh=False)
    assert ctx2 is not ctx1
    assert ctx2.cookie_id == "cid_v2"
    assert ctx2.cookies["SID"] == "sid_v2"


# ---------------------------------------------------------------------------
# CORE-10: errors.py & quota_error_parser.py
# ---------------------------------------------------------------------------


def test_core10_zero_quota_grpc_bool_guard_and_jspb_falsy() -> None:
    err = UsageLimitExceeded("limit 0", quota_info=QuotaErrorInfo(limit=0))
    assert is_zero_quota_limit_error(err) is True

    code_bool, _ = parse_upstream_grpc_error('[true, "bool is not grpc code"]')
    assert code_bool is None
    code_oor, _ = parse_upstream_grpc_error('[99, "out of range"]')
    assert code_oor is None
    code_ok, msg_ok = parse_upstream_grpc_error('[8, "resource exhausted"]')
    assert code_ok == 8 and "resource exhausted" in msg_ok

    row = {"0": 0, "1": False, "2": ""}
    assert _get_jspb_field(row, 0) == 0
    assert _get_jspb_field(row, 1) is False
    assert _get_jspb_field(row, 2) == ""


# ---------------------------------------------------------------------------
# CORE-11: Auth403RetryManager 双计数器 + 上限 2
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_core11_auth_403_resets_per_account_on_real_switch() -> None:
    acc_a = AccountMeta(
        id="acc_a", name="A", email="a@e.com", created_at="2026-01-01", cookie_id="ca"
    )
    acc_b = AccountMeta(
        id="acc_b", name="B", email="b@e.com", created_at="2026-01-01", cookie_id="cb"
    )
    active = {"curr": acc_a}
    svc = SimpleNamespace(
        get_active_account=lambda: active["curr"],
        get_account=lambda aid: acc_a if aid == "acc_a" else acc_b,
        is_cookie_generation_current=lambda _aid, _cid: True,
    )
    mgr = api_service_gemini.Auth403RetryManager()
    mock_client = MagicMock(spec=AIStudioClient)

    async def _fake_switch(**_kwargs) -> bool:
        active["curr"] = acc_b if active["curr"] is acc_a else acc_a
        return True

    with (
        patch.object(api_service_gemini.runtime_state, "account_service", svc),
        patch.object(
            api_service_gemini, "try_switch_account", side_effect=_fake_switch
        ),
    ):
        for _ in range(5):
            assert (
                await mgr.handle_403(
                    AuthError("403"),
                    model="gemini-3-flash",
                    client=mock_client,
                    request_ctx=SessionContext(
                        auth_file="accounts/acc_a/auth.json",
                        cookie_id="ca",
                        cookies={"SID": "s"},
                    ),
                )
                is True
            )
        assert mgr.total_403_failovers == 1
        assert mgr.per_account_403_count == 0


# ---------------------------------------------------------------------------
# CORE-13: streaming.py / stream_parser.py / wire_parser.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_core13_streaming_classify_error_and_unparseable_200() -> None:
    class _FakeSession:
        def __init__(self, events):
            self._events = events

        async def send_streaming_request(self, **_kwargs):
            for ev in self._events:
                yield ev

    prepared = PreparedRequest(url="https://example.test/rpc", headers={}, body="[]")

    # 非 200（如 503）带登录重定向必须经 classify_error 正确分类
    gw_503 = StreamingGateway(
        session=_FakeSession(
            [
                ("status", 503),
                ("chunk", b"<html>accounts.google.com/ServiceLogin</html>"),
            ]
        )  # type: ignore[arg-type]
    )
    with pytest.raises(AuthError):
        async for _ in gw_503.stream_chat(
            request=prepared, model="models/gemini-3-flash"
        ):
            pass

    # HTTP 200 但截断乱码（零有效帧且无 usage/response_id）抛 TransportError
    gw_200_bad = StreamingGateway(
        session=_FakeSession(
            [("status", 200), ("chunk", b")]}'\n[[[truncated_garbage")]
        )  # type: ignore[arg-type]
    )
    with pytest.raises(TransportError, match="unparseable 200"):
        async for _ in gw_200_bad.stream_chat(
            request=prepared, model="models/gemini-3-flash"
        ):
            pass


def test_core13_stream_parser_and_wire_parser() -> None:
    parser = IncrementalJSONStreamParser()
    # 多余右括号不得使 depth 变负
    list(parser.feed(")]}'\n]]]]"))
    assert parser.depth == 0

    # 稀疏 JSPB 帧可正常解析
    p2 = IncrementalJSONStreamParser()
    chunks = list(p2.feed(')]}\'\n[[[[[[, "hello sparse"]], "model"]]]]'))
    assert len(chunks) == 1
    assert "hello sparse" in json.dumps(chunks[0])

    # _decode_wire_value 仅在前导槽全为 None 时解包 Protobuf Value，不破坏普通字符串数组
    assert _decode_wire_value([None, None, "scalar"]) == "scalar"
    assert _decode_wire_value(["a", "b", "c"]) == ["a", "b", "c"]
    assert _parse_auxiliary_rpc_array('[[,"sparse_ok"]]', "TestRpc") == [
        [None, "sparse_ok"]
    ]


# ---------------------------------------------------------------------------
# CORE-14: Schema 深度上限 32 & 排除 bool 数值
# ---------------------------------------------------------------------------


def test_core14_schema_depth_cap_and_bool_exclusion() -> None:
    deep: dict[str, object] = {"type": "string"}
    for _ in range(36):
        deep = {"type": "object", "properties": {"child": deep}}

    with pytest.raises(ValueError, match="depth exceeds maximum limit"):
        encode_schema_to_wire(deep)
    with pytest.raises(ValueError, match="depth exceeds maximum limit"):
        sanitize_json_schema_for_gemini(deep)

    req = openai_request_to_gemini(
        {
            "model": "gemini-3-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "temperature": True,
            "max_tokens": True,
            "top_p": False,
        },
        "gemini-3-flash",
    )
    assert req.generationConfig is None or (
        req.generationConfig.temperature is None
        and req.generationConfig.maxOutputTokens is None
        and req.generationConfig.topP is None
    )


# ---------------------------------------------------------------------------
# CORE-15: h2_keepalive 单流静默隔离与 PING 写异常记录
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_core15_h2_keepalive_per_request_isolation_and_ping_write_error() -> None:
    import httpcore
    from httpcore._async import http2 as hc_http2

    h2_keepalive._install_http2_ping_keepalive()
    conn_cls = hc_http2.AsyncHTTP2Connection
    assert getattr(conn_cls, "_aistudio_h2_ping_installed", False) is True

    # 验证 PING 写入失败时记录 _write_exception 且静默计时存放在单次 request.extensions 中
    class _Lock:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    conn = object.__new__(conn_cls)
    conn._h2_state = MagicMock()
    conn._h2_state.data_to_send.return_value = b"ping_frame"
    conn._network_stream = MagicMock()
    conn._network_stream.read = AsyncMock(side_effect=httpcore.ReadTimeout("slice"))
    conn._network_stream.write = AsyncMock(side_effect=OSError("broken pipe"))
    conn._write_lock = _Lock()
    conn._read_exception = None
    conn._write_exception = None
    conn._connection_error = False
    conn._events = {1: [], 3: []}

    req_a = httpcore.Request(
        "POST", "https://example.test/a", extensions={"timeout": {"read": 120.0}}
    )
    with pytest.raises(OSError, match="broken pipe"):
        await conn._read_incoming_data(req_a)
    assert isinstance(conn._write_exception, OSError)
    assert "_aistudio_silent_since" in req_a.extensions
    assert not hasattr(conn, "_aistudio_silent_since")


# ---------------------------------------------------------------------------
# CORE-16: 太平洋午夜跨 DST、付费模型不回退 Free、日限取 max
# ---------------------------------------------------------------------------


def test_core16_pacific_midnight_dst_paid_tier_and_daily_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "aistudio_api.application.account_rotator._quota_reset_config",
        lambda: {"timezone": "America/Los_Angeles", "hour": 0, "minute": 0},
    )
    la_tz = ZoneInfo("America/Los_Angeles")
    # 2026-03-08 美西春令时跳变日（02:00->03:00，当日仅 23 小时）：00:30 PST 距次日 00:00 PDT 应为 22.5h = 81000s
    spring_ts = datetime(2026, 3, 8, 0, 30, 0, tzinfo=la_tz).timestamp()
    assert abs(get_seconds_until_pacific_midnight(spring_ts) - 81000.0) < 1.0

    # 2026-11-01 美西秋令时回拨日（当日 25 小时）：00:30 PDT 距次日 00:00 PST 应为 24.5h = 88200s
    fall_ts = datetime(2026, 11, 1, 0, 30, 0, tzinfo=la_tz).timestamp()
    assert abs(get_seconds_until_pacific_midnight(fall_ts) - 88200.0) < 1.0

    # 付费模型在仅剩 Free 账号时返回空列表（严禁回退放行 Free 号）
    store = AccountStore(accounts_dir=tmp_path / "accounts_paid")
    store.save_account(
        name="FreeOnly",
        email="free@example.com",
        storage_state={"cookies": [{"name": "SID", "value": "s"}]},
        tier="Free",
    )
    rotator = AccountRotator(store)
    assert rotator._get_eligible_candidates("gemini-4-argon") == []

    # effective_daily=True 且附带短 retryDelay(30s) 时，冷却必须取 max(至午夜, 30s)
    stats = AccountStats(account_id="acc_daily")
    stats.record_rate_limited(
        "gemini-3-flash",
        daily=True,
        quota_info=QuotaErrorInfo(is_daily=True, retry_after_seconds=30.0),
    )
    assert stats.get_cooldown_remaining("gemini-3-flash") >= max(
        30.0, get_seconds_until_pacific_midnight() - 5.0
    )


# ---------------------------------------------------------------------------
# CORE-17: model_discovery _cache_epoch / keepalive run_id / session_recovery Stage1->2
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_core17_model_discovery_epoch_preserves_invalidation() -> None:
    svc = ModelDiscoveryService()
    started = asyncio.Event()
    proceed = asyncio.Event()

    async def _slow_tier_discovery(_tier_groups):
        started.set()
        await proceed.wait()
        return (
            [[{"id": "gemini-3-flash", "name": "models/gemini-3-flash"}]],
            ({"SID": "s"}, "0", "Free"),
            [],
            [],
            False,
            [],
        )

    with (
        patch.object(
            svc,
            "_collect_discovery_credentials_by_tier",
            return_value=[("free", [({"SID": "s"}, "0", "Free", "acc_1")])],
        ),
        patch.object(svc, "_run_tier_discovery", side_effect=_slow_tier_discovery),
    ):
        task = asyncio.create_task(svc.get_models(force_refresh=True))
        await started.wait()
        # 在途拉取期间触发 invalidate_cache()
        svc.invalidate_cache()
        proceed.set()
        await task

    # 并发失效不得被旧请求写回 _last_fetched_at 覆盖
    assert svc._last_fetched_at == 0.0


@pytest.mark.asyncio
async def test_core17_session_recovery_failed_stage1_blocks_stage2() -> None:
    session_recovery.reset_recovery_throttles()
    calls: list[dict[str, object]] = []

    async def _failing_refresh(**kwargs):
        calls.append(kwargs)
        return {"ok": False, "error": "extension_timeout"}

    with (
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.is_connected",
            return_value=True,
        ),
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.request_refresh",
            new=AsyncMock(side_effect=_failing_refresh),
        ),
    ):
        res1 = await session_recovery.recover_session_on_401(
            account_id="acc_sr",
            cookie_id="cid_sr",
            allow_tab_fallback=True,
        )
        res2 = await session_recovery.recover_session_on_401(
            account_id="acc_sr",
            cookie_id="cid_sr",
            allow_tab_fallback=True,
        )

    assert res1.recovered is False and res2.recovered is False
    # Stage 1 失败回滚冷却，绝不直接越过 Stage 1 升级到高风控 Stage 2 (force_tab=True)
    assert all(c.get("force_tab") is False for c in calls)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_core17_keepalive_refresh_all_run_id_guard() -> None:
    cookie_keepalive._state["running"] = False
    started = asyncio.Event()
    release_first = asyncio.Event()

    async def _slow_ext_refresh(**_kwargs):
        if not started.is_set():
            started.set()
            await release_first.wait()
        return {"ok": True, "changed": False, "matched_accounts": []}

    fake_svc = SimpleNamespace(
        list_accounts=lambda: [
            SimpleNamespace(id="a1", enabled=True, needs_verification=False)
        ]
    )
    with (
        patch(
            "aistudio_api.api.state.runtime_state",
            SimpleNamespace(account_service=fake_svc),
        ),
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.is_connected",
            return_value=True,
        ),
        patch(
            "aistudio_api.infrastructure.browser.extension_bridge.request_refresh",
            new=AsyncMock(side_effect=_slow_ext_refresh),
        ),
    ):
        t1 = asyncio.create_task(cookie_keepalive.refresh_all(reason="first"))
        await started.wait()
        # 模拟超时接管：把 running_since 拨回 700 秒前，让第二次 refresh_all 接管
        cookie_keepalive._state["running_since"] -= 700.0
        t2_started = asyncio.Event()
        release_second = asyncio.Event()

        async def _second_refresh(**_kwargs):
            t2_started.set()
            await release_second.wait()
            return {"ok": True, "changed": False, "matched_accounts": []}

        with patch(
            "aistudio_api.infrastructure.browser.extension_bridge.request_refresh",
            new=AsyncMock(side_effect=_second_refresh),
        ):
            t2 = asyncio.create_task(cookie_keepalive.refresh_all(reason="second"))
            await t2_started.wait()
            # 旧任务 t1 退出 finally 时不得把正在运行的 t2 的 running 清成 False
            release_first.set()
            await t1
            assert cookie_keepalive._state["running"] is True
            release_second.set()
            await t2
            assert cookie_keepalive._state["running"] is False
