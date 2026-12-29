"""单 API Key 模型白名单、次数限额、每分钟速率限制（RPM）与管理接口单元测试。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from aistudio_api.api.app import app
from aistudio_api.api.dependencies import get_client, require_web_auth
from aistudio_api.api.response_models import (
    GeminiCandidateResponse,
    GeminiContentResponse,
    GeminiGenerateContentResponse,
    GeminiPartResponse,
)
from aistudio_api.application.api_key_policy import (
    api_key_usage_store,
    normalize_api_key_record,
)
from aistudio_api.infrastructure.gateway.model_defaults import invalidate_config_cache


def _http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


def _sample_resp(text: str = "ok") -> GeminiGenerateContentResponse:
    return GeminiGenerateContentResponse(
        candidates=[
            GeminiCandidateResponse(
                content=GeminiContentResponse(
                    role="model", parts=[GeminiPartResponse(text=text)]
                ),
                finishReason="STOP",
                index=0,
            )
        ],
        modelVersion="gemini-3-flash",
    )


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("api_keys: []\n", encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    monkeypatch.setattr(
        "aistudio_api.infrastructure.gateway.model_defaults._resolve_config_path",
        lambda _p=None: cfg_file,
    )
    monkeypatch.setattr(
        "aistudio_api.api.routes_system._resolve_config_path",
        lambda _p=None: cfg_file,
    )
    monkeypatch.setattr(
        "aistudio_api.application.api_key_policy.resolve_data_dir",
        lambda: data_dir,
    )
    invalidate_config_cache()
    api_key_usage_store.clear_memory()
    yield cfg_file, data_dir
    invalidate_config_cache()
    api_key_usage_store.clear_memory()


def test_default_api_key_has_no_limits() -> None:
    """默认创建的 Key 与旧版纯字符串 Key 均无任何模型/次数/速率限制。"""
    rec = normalize_api_key_record("sk-legacy-123")
    assert rec is not None
    assert rec["enabled"] is True
    assert rec["allowed_models"] == []
    assert rec["rpm_limit"] == 0
    assert rec["daily_limit"] == 0
    assert rec["total_limit"] == 0
    assert rec["model_limits"] == {}


def test_usage_store_rpm_daily_total_and_cross_day_reset(
    isolated_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = normalize_api_key_record(
        {
            "key": "sk-test-limits",
            "name": "限额测试",
            "allowed_models": ["gemini-4-hydrogen", "gemini-3-flash"],
            "rpm_limit": 2,
            "daily_limit": 3,
            "total_limit": 4,
            "model_limits": {
                "gemini-4-hydrogen": {
                    "rpm_limit": 1,
                    "daily_limit": 2,
                    "total_limit": 2,
                }
            },
        }
    )
    assert policy is not None

    date_box = {"day": "2026-12-18"}
    monkeypatch.setattr(
        "aistudio_api.application.api_key_policy._current_quota_date_key",
        lambda: date_box["day"],
    )

    # 1) 未授权模型 -> 403
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as e_model:
        api_key_usage_store.check_and_consume(
            policy=policy, model_id="gemini-3-pro-流式", now=100.0
        )
    assert e_model.value.status_code == 403

    # 2) 允许模型的变体自动归一化命中，第 1 次 4h 通过
    api_key_usage_store.check_and_consume(
        policy=policy, model_id="gemini-4-hydrogen-流式-high", now=100.0
    )

    # 3) 同一分钟内第 2 次 4h 触发单模型 RPM=1 -> 429 + Retry-After
    with pytest.raises(HTTPException) as e_mrpm:
        api_key_usage_store.check_and_consume(
            policy=policy, model_id="gemini-4-hydrogen", now=110.0
        )
    assert e_mrpm.value.status_code == 429
    assert e_mrpm.value.headers and int(e_mrpm.value.headers["Retry-After"]) > 0

    # 4) 同一分钟内调用另一个允许模型 gemini-3-flash 通过（此时全局 RPM 达 2/2）
    api_key_usage_store.check_and_consume(
        policy=policy, model_id="gemini-3-flash-假流式", now=115.0
    )

    # 5) 同一分钟内第 3 条请求触发全局 RPM=2 -> 429
    with pytest.raises(HTTPException) as e_grpm:
        api_key_usage_store.check_and_consume(
            policy=policy, model_id="gemini-3-flash", now=120.0
        )
    assert e_grpm.value.status_code == 429

    # 6) 61 秒后 RPM 恢复，第 2 次调用 4h 通过（此时全局 today=3/3, 4h total=2/2）
    api_key_usage_store.check_and_consume(
        policy=policy, model_id="gemini-4-hydrogen", now=170.0
    )

    # 7) 再调用 flash -> 触发全局 daily_limit=3
    with pytest.raises(HTTPException) as e_daily:
        api_key_usage_store.check_and_consume(
            policy=policy, model_id="gemini-3-flash", now=240.0
        )
    assert e_daily.value.status_code == 429

    # 8) 跨天后每日计数自动清零，但累计总次数保留！
    date_box["day"] = "2026-12-19"
    # 4h 累计总次数 2/2 仍超限
    with pytest.raises(HTTPException) as e_mtotal:
        api_key_usage_store.check_and_consume(
            policy=policy, model_id="gemini-4-hydrogen", now=310.0
        )
    assert e_mtotal.value.status_code == 429

    # flash 可再调 1 次（总次数达到 4/4）
    api_key_usage_store.check_and_consume(
        policy=policy, model_id="gemini-3-flash", now=310.0
    )
    # 达到全局 total_limit=4 -> 429
    with pytest.raises(HTTPException) as e_gtotal:
        api_key_usage_store.check_and_consume(
            policy=policy, model_id="gemini-3-flash", now=380.0
        )
    assert e_gtotal.value.status_code == 429

    # 9) 清零计数后恢复可用
    api_key_usage_store.reset_usage("sk-test-limits")
    api_key_usage_store.check_and_consume(
        policy=policy, model_id="gemini-4-hydrogen", now=390.0
    )


@pytest.mark.asyncio
async def test_api_key_crud_preserves_rules_and_enforces_on_routes(
    isolated_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端测试：创建/编辑/删除 Key 保留规则，OpenAI/Gemini/模型列表接口全部生效。"""
    app.dependency_overrides[require_web_auth] = lambda: None
    app.dependency_overrides[get_client] = lambda: object()

    try:
        async with _http_client() as client:
            # 1) 创建两个 Key：默认均不限制
            r1 = await client.post(
                "/api-keys", json={"name": "限制Key", "key": "sk-limited-001"}
            )
            assert r1.status_code == 200
            assert r1.json()["allowed_models"] == []
            assert r1.json()["rpm_limit"] == 0

            r2 = await client.post(
                "/api-keys", json={"name": "不限Key", "key": "sk-unlimited-002"}
            )
            assert r2.status_code == 200

            # 2) 给 sk-limited-001 配置模型白名单 + 单模型限额 + 每分钟 1 条
            upd = await client.put(
                "/api-keys/sk-limited-001",
                json={
                    "name": "朋友试用",
                    "enabled": True,
                    "allowed_models": ["gemini-3-flash"],
                    "rpm_limit": 1,
                    "daily_limit": 5,
                    "total_limit": 10,
                    "model_limits": {
                        "gemini-3-flash": {
                            "rpm_limit": 1,
                            "daily_limit": 2,
                            "total_limit": 2,
                        }
                    },
                },
            )
            assert upd.status_code == 200
            assert upd.json()["allowed_models"] == ["gemini-3-flash"]
            assert upd.json()["model_limits"]["gemini-3-flash"]["daily_limit"] == 2

            # 3) 创建第 3 个 Key 再删除第 3 个 Key，验证 sk-limited-001 的规则完整保留不被抹掉
            r3 = await client.post(
                "/api-keys", json={"name": "临时Key", "key": "sk-temp-003"}
            )
            assert r3.status_code == 200
            d3 = await client.delete("/api-keys/sk-temp-003")
            assert d3.status_code == 200

            listed = await client.get("/api-keys")
            by_key = {k["key"]: k for k in listed.json()}
            assert by_key["sk-limited-001"]["allowed_models"] == ["gemini-3-flash"]
            assert by_key["sk-limited-001"]["rpm_limit"] == 1
            assert by_key["sk-unlimited-002"]["allowed_models"] == []

            # 4) 模型列表按 Key 白名单过滤
            fake_models = [
                {"id": "gemini-3-flash", "name": "models/gemini-3-flash"},
                {"id": "gemini-4-hydrogen", "name": "models/gemini-4-hydrogen"},
            ]
            with patch(
                "aistudio_api.infrastructure.gateway.model_discovery.model_discovery.get_models",
                new=AsyncMock(return_value=fake_models),
            ):
                m_lim = await client.get(
                    "/v1/models", headers={"Authorization": "Bearer sk-limited-001"}
                )
                assert m_lim.status_code == 200
                ids_lim = [x["id"] for x in m_lim.json()["data"]]
                assert ids_lim and all("gemini-3-flash" in mid for mid in ids_lim)
                assert not any("hydrogen" in mid for mid in ids_lim)

                m_unlim = await client.get(
                    "/v1/models", headers={"Authorization": "Bearer sk-unlimited-002"}
                )
                ids_unlim = [x["id"] for x in m_unlim.json()["data"]]
                assert any("hydrogen" in mid for mid in ids_unlim)

            # 5) OpenAI /v1/chat/completions 校验白名单 + RPM
            with (
                patch(
                    "aistudio_api.infrastructure.gateway.model_discovery.model_discovery.get_models",
                    new=AsyncMock(return_value=fake_models),
                ),
                patch(
                    "aistudio_api.application.api_service_gemini.generate_complete",
                    new=AsyncMock(return_value=_sample_resp("hello")),
                ),
            ):
                # 调未授权模型 -> 403
                bad = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk-limited-001"},
                    json={
                        "model": "gemini-4-hydrogen",
                        "messages": [{"role": "user", "content": "hi"}],
                        "stream": False,
                    },
                )
                assert bad.status_code == 403

                # 调允许模型（第 1 条）-> 200
                ok1 = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk-limited-001"},
                    json={
                        "model": "gemini-3-flash",
                        "messages": [{"role": "user", "content": "hi"}],
                        "stream": False,
                    },
                )
                assert ok1.status_code == 200

                # 同一分钟内第 2 条 -> 429，且绝不触发号池切号或账号冷却
                from types import SimpleNamespace

                from aistudio_api.api.state import runtime_state

                rotator_calls: list[str] = []
                spy_rotator = SimpleNamespace(
                    record_rate_limited=lambda *a, **kw: rotator_calls.append(
                        "rate_limited"
                    ),
                    select_best_account=lambda *a, **kw: rotator_calls.append(
                        "select_best"
                    ),
                )
                monkeypatch.setattr(runtime_state, "rotator", spy_rotator)
                rl = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk-limited-001"},
                    json={
                        "model": "gemini-3-flash",
                        "messages": [{"role": "user", "content": "hi"}],
                        "stream": False,
                    },
                )
                assert rl.status_code == 429
                assert "retry-after" in {k.lower() for k in rl.headers}
                assert rl.headers.get("X-RateLimit-Scope") == "api_key"
                assert rotator_calls == []
                monkeypatch.setattr(runtime_state, "rotator", None)

                # 不限 Key 连续调用无任何限制 -> 200
                for _ in range(3):
                    ok_u = await client.post(
                        "/v1/chat/completions",
                        headers={"Authorization": "Bearer sk-unlimited-002"},
                        json={
                            "model": "gemini-4-hydrogen",
                            "messages": [{"role": "user", "content": "hi"}],
                            "stream": False,
                        },
                    )
                    assert ok_u.status_code == 200

            # 6) 重置用量接口生效
            rst = await client.post(
                "/api-keys/reset-usage", json={"key": "sk-limited-001"}
            )
            assert rst.status_code == 200
            assert rst.json()["usage"]["total_requests"] == 0

            # 7) Gemini 原生接口同样受限（禁用 Key -> 403）
            await client.put("/api-keys/sk-limited-001", json={"enabled": False})
            with patch(
                "aistudio_api.api.routes_gemini.handle_gemini_generate_content",
                new=AsyncMock(return_value=_sample_resp("g")),
            ):
                g_dis = await client.post(
                    "/v1beta/models/gemini-3-flash:generateContent",
                    headers={"x-goog-api-key": "sk-limited-001"},
                    json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
                )
                assert g_dis.status_code == 403
    finally:
        app.dependency_overrides.pop(require_web_auth, None)
        app.dependency_overrides.pop(get_client, None)


@pytest.mark.asyncio
async def test_api_key_templates_and_batch_create_and_delete(isolated_env) -> None:
    """配置设定模板 CRUD + 按模板批量创建同配置密钥 + 批量删除。"""
    cfg_file, _ = isolated_env
    app.dependency_overrides[require_web_auth] = lambda: None
    try:
        async with _http_client() as client:
            # 1) 创建配置模板
            tpl_resp = await client.post(
                "/api-keys/templates",
                json={
                    "name": "7天体验卡",
                    "description": "群友试用",
                    "key_name_prefix": "体验卡",
                    "allowed_models": ["gemini-3.8-flash", "gemini-4-hydrogen"],
                    "rpm_limit": 5,
                    "daily_limit": 30,
                    "total_limit": 100,
                    "model_limits": {
                        "gemini-4-hydrogen": {
                            "rpm_limit": 2,
                            "daily_limit": 10,
                            "total_limit": 20,
                        }
                    },
                    "default_expire_value": 7,
                    "default_expire_unit": "days",
                },
            )
            assert tpl_resp.status_code == 200
            tpl = tpl_resp.json()
            tpl_id = tpl["id"]
            assert tpl["name"] == "7天体验卡"
            assert tpl["default_expire_value"] == 7
            assert tpl["default_expire_unit"] == "days"

            # 2) 更新模板
            upd_tpl = await client.put(
                f"/api-keys/templates/{tpl_id}",
                json={
                    "daily_limit": 40,
                    "default_expire_value": 3,
                    "default_expire_unit": "days",
                },
            )
            assert upd_tpl.status_code == 200
            assert upd_tpl.json()["daily_limit"] == 40
            assert upd_tpl.json()["default_expire_value"] == 3

            # 3) 按模板批量创建 4 个同配置密钥
            batch_resp = await client.post(
                "/api-keys/batch",
                json={"count": 4, "template_id": tpl_id},
            )
            assert batch_resp.status_code == 200
            batch_data = batch_resp.json()
            assert batch_data["ok"] is True
            assert batch_data["count"] == 4
            items = batch_data["items"]
            assert len(items) == 4
            keys = [it["key"] for it in items]
            assert len(set(keys)) == 4
            for idx, it in enumerate(items, start=1):
                assert it["name"] == f"体验卡 #{idx}"
                assert it["allowed_models"] == ["gemini-3.8-flash", "gemini-4-hydrogen"]
                assert it["rpm_limit"] == 5
                assert it["daily_limit"] == 40
                assert it["total_limit"] == 100
                assert it["model_limits"]["gemini-4-hydrogen"]["daily_limit"] == 10
                assert it["expires_at"] is not None

            # 4) 批量创建时可显式覆盖为永不过期
            batch_never = await client.post(
                "/api-keys/batch",
                json={
                    "count": 2,
                    "template_id": tpl_id,
                    "name_prefix": "永久VIP",
                    "never_expire": True,
                },
            )
            assert batch_never.status_code == 200
            assert all(it["expires_at"] is None for it in batch_never.json()["items"])

            # 5) 批量删除前 3 个密钥
            del_resp = await client.post(
                "/api-keys/batch-delete",
                json={"keys": keys[:3]},
            )
            assert del_resp.status_code == 200
            assert del_resp.json()["deleted_count"] == 3

            listed = await client.get("/api-keys")
            assert listed.status_code == 200
            assert len(listed.json()) == 3  # 剩 1 个体验卡 + 2 个永久VIP

            # 6) 删除模板（不影响已创建的密钥）
            del_tpl = await client.delete(f"/api-keys/templates/{tpl_id}")
            assert del_tpl.status_code == 200
            assert (await client.get("/api-keys/templates")).json() == []
            assert len((await client.get("/api-keys")).json()) == 3
            assert cfg_file.exists()
    finally:
        app.dependency_overrides.pop(require_web_auth, None)


@pytest.mark.asyncio
async def test_expired_api_key_auto_deleted_and_blocked_with_401(
    isolated_env,
) -> None:
    """密钥到期后：调用鉴权立即返回 401 并自动从 config.yaml 删除，列表拉取也会自动清理。"""
    from datetime import UTC, datetime, timedelta

    import yaml

    cfg_file, _ = isolated_env
    past_iso = (datetime.now(UTC) - timedelta(minutes=5)).isoformat(timespec="seconds")
    future_iso = (datetime.now(UTC) + timedelta(days=2)).isoformat(timespec="seconds")

    # 场景 A：仅有一把已过期 Key 时，带该 Key 请求仍必须被 401 拒绝并自动删除，绝不能误放行
    cfg_file.write_text(
        yaml.dump(
            {
                "api_keys": [
                    {
                        "name": "唯一过期卡",
                        "key": "sk-expired-only-one",
                        "created_at": "2026-12-20 00:00:00",
                        "expires_at": past_iso,
                    }
                ]
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    invalidate_config_cache()

    app.dependency_overrides[require_web_auth] = lambda: None
    app.dependency_overrides[get_client] = lambda: object()
    try:
        async with _http_client() as client:
            resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer sk-expired-only-one"},
                json={
                    "model": "gemini-3-flash",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": False,
                },
            )
            assert resp.status_code == 401
            # 已自动标记为 expired=True / enabled=False 并保留记录，防止最后一把 Key 过期后意外退化为免密
            parsed_after = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
            saved_keys = parsed_after.get("api_keys") or []
            assert len(saved_keys) == 1
            assert saved_keys[0]["key"] == "sk-expired-only-one"
            assert saved_keys[0]["enabled"] is False
            assert saved_keys[0]["expired"] is True

            # 场景 B：混合过期与未过期 Key，GET /api-keys 自动标记过期项为禁用、保留有效项可用
            cfg_file.write_text(
                yaml.dump(
                    {
                        "api_keys": [
                            {
                                "name": "过期卡",
                                "key": "sk-expired-mix",
                                "created_at": "2026-12-20 00:00:00",
                                "expires_at": past_iso,
                            },
                            {
                                "name": "有效卡",
                                "key": "sk-valid-mix",
                                "created_at": "2026-12-20 00:00:00",
                                "expires_at": future_iso,
                            },
                        ]
                    },
                    allow_unicode=True,
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
            invalidate_config_cache()

            listed = await client.get("/api-keys")
            assert listed.status_code == 200
            rows = {r["key"]: r for r in listed.json()}
            assert rows["sk-expired-mix"]["enabled"] is False
            assert rows["sk-valid-mix"]["enabled"] is True
            assert rows["sk-valid-mix"]["expires_at"] is not None

            # 场景 C：单 Key 编辑可清除过期时间变为永不过期
            cleared = await client.put(
                "/api-keys/sk-valid-mix",
                json={"clear_expires_at": True},
            )
            assert cleared.status_code == 200
            assert cleared.json()["expires_at"] is None
    finally:
        app.dependency_overrides.pop(require_web_auth, None)
        app.dependency_overrides.pop(get_client, None)
