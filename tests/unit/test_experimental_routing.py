"""Unit tests for experimental account-switching and model-affinity routing."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from aistudio_api.api.routes_system import (
    ExperimentalRoutingUpdateRequest,
    get_pool_experimental_routing,
    update_pool_experimental_routing,
)
from aistudio_api.api.state import runtime_state
from aistudio_api.application import account_orchestrator
from aistudio_api.application.account_orchestrator import (
    ensure_active_account,
    try_switch_account,
)
from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.application.account_service import AccountService
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.gateway import model_defaults
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.gateway.session import GatewaySession


def _write_test_config(
    cfg_path: Path,
    *,
    experimental_routing: dict[str, object] | None = None,
    pro_contains: list[str] | None = None,
    free_daily_limit: int = 5,
    pro_daily_limit: int = 5,
) -> Path:
    data: dict[str, object] = {
        "rotator": {
            "max_retries": 5,
            "strategy": "sticky",
            "stickiness_bonus": 400.0,
            "stickiness_threshold": 0.8,
            "drip_penalty": 500.0,
            "tier_weights": {
                "Free": 0.0,
                "Plus": 0.5,
                "Pro": 1.0,
                "Ultra": 2.0,
                "Ultra_20X": 3.0,
            },
            "cooldowns": {
                "rate_limited_short": 60,
                "rate_limited_drip": 300,
                "rate_limited_drip_extended": 600,
            },
            "quota_reset": {
                "timezone": "Asia/Shanghai",
                "hour": 16,
                "minute": 0,
            },
            "network": {
                "same_account_retries": 2,
                "retry_backoff_seconds": 0.8,
                "rotate_after": 2,
                "avoid_seconds": 20,
            },
        },
        "paid_model_rules": {
            "pro_required": {
                "contains": pro_contains
                or ["argon", "gemini-3.6-flash", "gemini-3.1-pro"],
                "required_tiers": ["Pro", "Ultra", "Ultra_20X"],
            }
        },
        "tier_quotas": {
            "Free": {"default_limit": free_daily_limit},
            "Pro": {"default_limit": pro_daily_limit},
            "Ultra": {"default_limit": pro_daily_limit},
        },
    }
    if experimental_routing is not None:
        rot = data["rotator"]
        assert isinstance(rot, dict)
        rot["experimental_routing"] = experimental_routing
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    model_defaults.invalidate_config_cache()
    return cfg_path


async def _setup_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    specs: list[tuple[str, str]],
    *,
    experimental_routing: dict[str, object] | None = None,
    initial_active: str | None = None,
    free_daily_limit: int = 5,
    pro_daily_limit: int = 5,
):
    """Build a real AccountStore / AccountService / AccountRotator / GatewaySession."""
    cfg_path = _write_test_config(
        tmp_path / "config.yaml",
        experimental_routing=experimental_routing,
        free_daily_limit=free_daily_limit,
        pro_daily_limit=pro_daily_limit,
    )
    monkeypatch.setattr(
        model_defaults,
        "_resolve_config_path",
        lambda config_path=None: Path(config_path) if config_path else cfg_path,
    )
    monkeypatch.setattr(
        "aistudio_api.api.routes_system._resolve_config_path",
        lambda config_path=None: Path(config_path) if config_path else cfg_path,
    )
    monkeypatch.setattr(
        "aistudio_api.application.account_rotator.resolve_rotator_state_file",
        lambda: tmp_path / "rotator_state.json",
    )
    model_defaults.invalidate_config_cache()
    monkeypatch.setattr(model_discovery, "_cached_models", [])
    monkeypatch.setattr(model_discovery, "_last_fetched_at", 0.0)
    monkeypatch.setattr(model_discovery, "_is_fallback", False)

    store = AccountStore(accounts_dir=tmp_path / "accounts")
    service = AccountService(store)
    for acc_id, tier in specs:
        service.save_account_from_cookies(
            account_id=acc_id,
            name=acc_id,
            email=f"{acc_id}@example.test",
            tier=tier,
            storage_state={"cookies": [{"name": "SID", "value": f"sid_{acc_id}"}]},
            cookie_id=f"gen_{acc_id}",
        )

    session = GatewaySession()
    first_id = initial_active or specs[0][0]
    await service.activate_account(first_id, session)

    rotator = AccountRotator(store)
    client = MagicMock()
    client.session = session
    monkeypatch.setattr(runtime_state, "account_service", service)
    monkeypatch.setattr(runtime_state, "rotator", rotator)
    monkeypatch.setattr(runtime_state, "client", client)
    monkeypatch.setattr(account_orchestrator, "_last_switch_time", 0.0)
    return service, rotator, session, cfg_path


@pytest.mark.asyncio
async def test_default_off_preserves_existing_sticky_behavior(tmp_path, monkeypatch):
    """默认关闭开关时，不会按专号规则主动切离当前健康活跃账号。"""
    service, _, _, _ = await _setup_pool(
        tmp_path,
        monkeypatch,
        [("1pro", "Pro"), ("2free", "Free"), ("3free", "Free"), ("4pro", "Pro")],
        experimental_routing={
            "enabled": False,
            "account_models": {"1pro": ["gemini-4-neon", "gemini-4-argon"]},
        },
        initial_active="2free",
    )

    await ensure_active_account(attempt=0, model="gemini-4-neon")
    active = service.get_active_account()
    assert active is not None and active.id == "2free"


@pytest.mark.asyncio
async def test_full_user_scenario_designated_same_tier_free_first_and_pro_only(
    tmp_path, monkeypatch
):
    """完整覆盖 1pro(4n,4a) + 2free + 3free + 4pro 的全部切号与独立额度规则。"""
    service, rotator, _, _ = await _setup_pool(
        tmp_path,
        monkeypatch,
        [("1pro", "Pro"), ("2free", "Free"), ("3free", "Free"), ("4pro", "Pro")],
        experimental_routing={
            "enabled": True,
            "prefer_free_for_unassigned": True,
            "same_tier_failover": True,
            "independent_model_quotas": True,
            "account_models": {"1pro": ["gemini-4-neon", "gemini-4-argon"]},
        },
        initial_active="2free",
        free_daily_limit=2,
        pro_daily_limit=2,
    )

    # 1. 请求指定模型 4n / 4a -> 从 2free 切到 1pro
    await ensure_active_account(attempt=0, model="gemini-4-neon")
    assert service.get_active_account().id == "1pro"  # type: ignore[union-attr]

    await ensure_active_account(attempt=0, model="gemini-4-argon")
    assert service.get_active_account().id == "1pro"  # type: ignore[union-attr]

    # 2. 请求未指定且 Free 可用的模型 -> 优先 2free（保护 1pro）
    await ensure_active_account(attempt=0, model="gemini-3.8-flash")
    assert service.get_active_account().id == "2free"  # type: ignore[union-attr]
    rotator.record_success("2free", model="gemini-3.8-flash")

    # 交替调用 4n 后再调 3.8f，2free 未耗尽前继续由 2free 承担
    await ensure_active_account(attempt=0, model="gemini-4-neon")
    assert service.get_active_account().id == "1pro"  # type: ignore[union-attr]
    await ensure_active_account(attempt=0, model="gemini-3.8-flash")
    assert service.get_active_account().id == "2free"  # type: ignore[union-attr]

    # 3. 2free 的 3.8f 额度用完（达到 2/2） -> 自动切到 3free
    rotator.record_success("2free", model="gemini-3.8-flash")
    await ensure_active_account(attempt=0, model="gemini-3.8-flash")
    assert service.get_active_account().id == "3free"  # type: ignore[union-attr]

    # 4. 请求未指定的 Pro 专属模型 3.6f -> 优先切到未设专号的 4pro（保护 1pro）
    await ensure_active_account(attempt=0, model="gemini-3.6-flash")
    assert service.get_active_account().id == "4pro"  # type: ignore[union-attr]

    # 5. 1pro 的 4n 触发 429 -> 4n 自动切换同订阅等级的 4pro，但 1pro 的 4a 独立不受影响！
    rotator.record_rate_limited("1pro", model="gemini-4-neon")
    await ensure_active_account(attempt=0, model="gemini-4-neon")
    assert service.get_active_account().id == "4pro"  # type: ignore[union-attr]

    await ensure_active_account(attempt=0, model="gemini-4-argon")
    assert service.get_active_account().id == "1pro"  # type: ignore[union-attr]

    # 6. 1pro 的 4a 软配额用完（2/2） -> 4a 也自动切到同订阅等级 4pro
    rotator.record_success("1pro", model="gemini-4-argon")
    rotator.record_success("1pro", model="gemini-4-argon")
    await ensure_active_account(attempt=0, model="gemini-4-argon")
    assert service.get_active_account().id == "4pro"  # type: ignore[union-attr]

    # 7. 验证每个账号 × 每个模型的独立统计均准确记录
    all_stats = rotator.get_all_stats()
    assert all_stats["1pro"]["today_models"]["gemini-4-neon"]["rate_limited"] == 1
    assert all_stats["1pro"]["today_models"]["gemini-4-argon"]["requests"] == 2
    assert all_stats["2free"]["today_models"]["gemini-3.8-flash"]["requests"] == 2
    assert all_stats["1pro"]["assigned_models"] == ["gemini-4-neon", "gemini-4-argon"]


@pytest.mark.asyncio
async def test_single_pro_and_single_account_fallbacks(tmp_path, monkeypatch):
    """仅有一个 Pro 或全池仅有一个账号时，自动兜底使用自己不报错。"""
    # 场景 A：只有 1pro（设了专号）+ 2free，没有 4pro，请求 Pro 专属未指定模型 3.6f -> 兜底用 1pro
    service, _, _, _ = await _setup_pool(
        tmp_path / "single_pro",
        monkeypatch,
        [("1pro", "Pro"), ("2free", "Free")],
        experimental_routing={
            "enabled": True,
            "account_models": {"1pro": ["gemini-4-neon", "gemini-4-argon"]},
        },
        initial_active="2free",
    )
    await ensure_active_account(attempt=0, model="gemini-3.6-flash")
    assert service.get_active_account().id == "1pro"  # type: ignore[union-attr]

    # 场景 B：全池只有 1 个号 -> 任何模型都兜底用自己（即使软配额已满）
    service2, rotator2, _, _ = await _setup_pool(
        tmp_path / "single_only",
        monkeypatch,
        [("only_pro", "Pro")],
        experimental_routing={
            "enabled": True,
            "account_models": {"only_pro": ["gemini-4-neon"]},
        },
        pro_daily_limit=1,
    )
    rotator2.record_success("only_pro", model="gemini-4-neon")
    await ensure_active_account(attempt=0, model="gemini-4-neon")
    assert service2.get_active_account().id == "only_pro"  # type: ignore[union-attr]
    await ensure_active_account(attempt=0, model="gemini-3.8-flash")
    assert service2.get_active_account().id == "only_pro"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_multiple_accounts_designated_for_same_model(tmp_path, monkeypatch):
    """支持多个号指定同一个模型：优先在指定号之间承接，全用完再切同级备用号。"""
    service, rotator, _, _ = await _setup_pool(
        tmp_path,
        monkeypatch,
        [("1pro", "Pro"), ("4pro", "Pro"), ("5pro", "Pro"), ("2free", "Free")],
        experimental_routing={
            "enabled": True,
            "same_tier_failover": True,
            "account_models": {
                "1pro": ["gemini-4-neon"],
                "4pro": ["gemini-4-neon"],
            },
        },
        initial_active="2free",
        pro_daily_limit=1,
    )

    # 先选 1pro
    await ensure_active_account(attempt=0, model="gemini-4-neon")
    assert service.get_active_account().id == "1pro"  # type: ignore[union-attr]

    # 1pro 用完 -> 切到同为指定号的 4pro
    rotator.record_success("1pro", model="gemini-4-neon")
    await ensure_active_account(attempt=0, model="gemini-4-neon")
    assert service.get_active_account().id == "4pro"  # type: ignore[union-attr]

    # 4pro 也触发 429 -> 切到未指定专号的同级 5pro（而不是 2free）
    rotator.record_rate_limited("4pro", model="gemini-4-neon")
    switched = await try_switch_account(
        model="gemini-4-neon", failed_account_id="4pro"
    )
    assert switched is True
    assert service.get_active_account().id == "5pro"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_independent_model_quotas_disables_sibling_cooldown_coupling(
    tmp_path, monkeypatch
):
    """开启按模型独立统计后，即使模型被归为同一配额族，单个模型 429 也不会连坐同号其他模型。"""
    _, rotator, _, _ = await _setup_pool(
        tmp_path,
        monkeypatch,
        [("1pro", "Pro")],
        experimental_routing={
            "enabled": True,
            "independent_model_quotas": True,
            "account_models": {"1pro": ["gemini-4-neon", "gemini-4-argon"]},
        },
    )
    monkeypatch.setattr(
        model_discovery,
        "get_quota_family_siblings",
        lambda _m: ("gemini-4-neon", "gemini-4-argon"),
    )

    rotator.record_rate_limited("1pro", model="gemini-4-neon")
    assert rotator.is_account_available("1pro", model="gemini-4-neon") is False
    assert rotator.is_account_available("1pro", model="gemini-4-argon") is True


@pytest.mark.asyncio
async def test_experimental_routing_api_get_and_put_roundtrip(tmp_path, monkeypatch):
    """验证 /pool/experimental-routing GET/PUT 接口拉取纯本名模型、去变体规范化与热重载。"""
    _, _, _, cfg_path = await _setup_pool(
        tmp_path,
        monkeypatch,
        [("1pro", "Pro"), ("2free", "Free")],
        experimental_routing=None,
    )

    async def _fake_get_models(session=None, force_refresh=False):
        return [
            {"id": "models/gemini-4-neon", "displayName": "Gemini 4 Neon"},
            {"id": "gemini-4-neon-流式", "displayName": "Gemini 4 Neon Stream"},
            {"id": "gemini-4-argon-抗截断", "displayName": "Gemini 4 Argon"},
            {"id": "gemini-3.8-flash", "displayName": "Gemini 3.8 Flash"},
        ]

    monkeypatch.setattr(model_discovery, "get_models", _fake_get_models)

    initial = await get_pool_experimental_routing(refresh=False, runtime_state=runtime_state)
    assert initial["routing"]["enabled"] is False  # type: ignore[index]
    assert len(initial["accounts"]) == 2  # type: ignore[arg-type]
    pulled_ids = [m["id"] for m in initial["available_models"]]  # type: ignore[index]
    assert pulled_ids == ["gemini-4-neon", "gemini-4-argon", "gemini-3.8-flash"]

    updated = await update_pool_experimental_routing(
        ExperimentalRoutingUpdateRequest(
            enabled=True,
            prefer_free_for_unassigned=True,
            same_tier_failover=True,
            independent_model_quotas=True,
            account_models={
                "1pro": [
                    "models/Gemini-4-Neon-流式",
                    "gemini-4-argon-抗截断",
                    "gemini-4-neon",
                ],
                "2free": [],
            },
        )
    )
    assert updated["ok"] is True
    routing = updated["routing"]
    assert isinstance(routing, dict)
    assert routing["enabled"] is True
    assert routing["account_models"] == {"1pro": ["gemini-4-neon", "gemini-4-argon"]}

    # 重新从落盘 YAML 读取确认持久化成功
    disk_cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert disk_cfg["rotator"]["experimental_routing"]["enabled"] is True
    assert disk_cfg["rotator"]["experimental_routing"]["account_models"] == {
        "1pro": ["gemini-4-neon", "gemini-4-argon"]
    }


@pytest.mark.asyncio
async def test_disabled_accounts_are_hidden_and_never_selected(tmp_path, monkeypatch):
    """未开启（禁用）的账号在实验性切号接口中不可见，且切号绝不会切到这些账号。"""
    service, rotator, _, _ = await _setup_pool(
        tmp_path,
        monkeypatch,
        [("off_pro", "Pro"), ("on_free", "Free"), ("on_pro", "Pro")],
        experimental_routing={
            "enabled": True,
            "prefer_free_for_unassigned": True,
            "same_tier_failover": True,
            "account_models": {"off_pro": ["gemini-3.8-flash", "gemini-4-argon"]},
        },
        initial_active="on_free",
    )
    service.toggle_account_enabled("off_pro", False)

    # 1. 接口返回中完全隐藏未开启的 off_pro，只返回已开启账号
    res = await get_pool_experimental_routing(refresh=False, runtime_state=runtime_state)
    returned_ids = [a["id"] for a in res["accounts"]]  # type: ignore[index]
    assert "off_pro" not in returned_ids
    assert returned_ids == ["on_free", "on_pro"]
    assert res["hidden_disabled_count"] == 1

    # 2. 请求曾指定给 off_pro 的 Free 可用模型 gemini-3.8-flash：绝不切到 off_pro，也不受其 Pro 等级干扰，按未指定走 on_free
    await ensure_active_account(attempt=0, model="gemini-3.8-flash")
    assert service.get_active_account().id == "on_free"  # type: ignore[union-attr]

    # 3. 请求曾指定给 off_pro 的 Pro 模型 gemini-4-argon：绝不切到 off_pro，只切到已开启的 on_pro
    await ensure_active_account(attempt=0, model="gemini-4-argon")
    assert service.get_active_account().id == "on_pro"  # type: ignore[union-attr]

    # 4. 即使 on_pro 在 Pro 专属模型触发 429，也绝不会切到已禁用的 off_pro
    rotator.record_rate_limited("on_pro", model="gemini-4-argon")
    next_acc = await rotator.get_next_account(
        model="gemini-4-argon",
        current_account_id="on_pro",
        required_tiers=("Pro", "Ultra", "Ultra_20X"),
    )
    assert next_acc is None

