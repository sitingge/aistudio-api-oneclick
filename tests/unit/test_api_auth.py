from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import Depends, FastAPI, HTTPException, Request

from aistudio_api.api.dependencies import require_api_key, require_web_auth
from aistudio_api.config import settings


def _build_client() -> httpx.AsyncClient:
    app = FastAPI()

    @app.get("/protected", dependencies=[Depends(require_api_key)])
    async def protected():
        return {"ok": True}

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


@pytest.mark.asyncio
async def test_auth_is_disabled_when_no_api_key_is_configured(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset())
    async with _build_client() as client:
        response = await client.get("/protected")
        assert response.status_code == 200
        assert response.json() == {"ok": True}


@pytest.mark.asyncio
async def test_bearer_token_is_accepted(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret-token"}))
    async with _build_client() as client:
        response = await client.get(
            "/protected", headers={"Authorization": "Bearer secret-token"}
        )
        assert response.status_code == 200
        assert response.json() == {"ok": True}


@pytest.mark.asyncio
async def test_x_api_key_is_accepted(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret-token"}))
    async with _build_client() as client:
        response = await client.get("/protected", headers={"X-API-Key": "secret-token"})
        assert response.status_code == 200
        assert response.json() == {"ok": True}


@pytest.mark.asyncio
async def test_x_goog_api_key_is_accepted(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret-token"}))
    async with _build_client() as client:
        response = await client.get(
            "/protected", headers={"x-goog-api-key": "secret-token"}
        )
        assert response.status_code == 200
        assert response.json() == {"ok": True}


@pytest.mark.asyncio
async def test_query_param_key_is_accepted(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret-token"}))
    async with _build_client() as client:
        response = await client.get("/protected?key=secret-token")
        assert response.status_code == 200
        assert response.json() == {"ok": True}


@pytest.mark.asyncio
async def test_missing_or_invalid_api_key_returns_401(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret-token"}))
    async with _build_client() as client:
        response = await client.get("/protected")
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"


def test_dependencies_timing_safe_auth(monkeypatch):
    """Verify constant-time comparison and empty password guard."""
    monkeypatch.setattr(settings, "web_password", "super_secret_admin_pass")
    monkeypatch.setattr(settings, "api_keys", frozenset({"key123"}))

    # require_web_auth with correct password
    req_good = MagicMock(spec=Request)
    req_good.method = "POST"
    req_good.headers = {"authorization": "Bearer super_secret_admin_pass"}
    req_good.query_params = {}
    require_web_auth(req_good)

    # require_web_auth with wrong password
    req_bad = MagicMock(spec=Request)
    req_bad.method = "POST"
    req_bad.headers = {"authorization": "Bearer wrong"}
    req_bad.query_params = {}
    with pytest.raises(HTTPException) as exc_info:
        require_web_auth(req_bad)
    assert exc_info.value.status_code == 401

    # require_api_key must NOT fall back to admin web_password (AUTH-03 Decision 2)
    req_admin_api = MagicMock(spec=Request)
    req_admin_api.method = "POST"
    req_admin_api.headers = {"x-api-key": "super_secret_admin_pass"}
    req_admin_api.query_params = {}
    with pytest.raises(HTTPException) as exc_api_admin:
        require_api_key(req_admin_api)
    assert exc_api_admin.value.status_code == 401

    # Empty web_password guard
    monkeypatch.setattr(settings, "web_password", "")
    req_empty_pass = MagicMock(spec=Request)
    req_empty_pass.method = "POST"
    req_empty_pass.headers = {"x-api-key": ""}
    req_empty_pass.query_params = {}
    with pytest.raises(HTTPException):
        require_api_key(req_empty_pass)


def test_require_api_key_failures_never_lock_admin_panel(monkeypatch):
    """AUTH-03: 超过 300 次错误 API Key 绝不能污染后台防爆破限流器导致管理员被全局锁死。"""
    from aistudio_api.application import admin_access
    from aistudio_api.application.admin_access import AuthRateLimiter

    limiter = AuthRateLimiter()
    monkeypatch.setattr(admin_access, "auth_rate_limiter", limiter)
    monkeypatch.setattr(settings, "web_password", "super_secret_admin_pass")
    monkeypatch.setattr(settings, "api_keys", frozenset({"sk-real-key"}))

    for i in range(320):
        req_bad_key = MagicMock(spec=Request)
        req_bad_key.method = "POST"
        req_bad_key.client = MagicMock(host=f"203.0.113.{(i % 200) + 1}")
        req_bad_key.url = MagicMock(path="/v1/chat/completions")
        req_bad_key.headers = {"authorization": f"Bearer sk-fake-{i}"}
        req_bad_key.query_params = {}
        with pytest.raises(HTTPException) as exc_info:
            require_api_key(req_bad_key)
        assert exc_info.value.status_code == 401

    # 后台管理密码鉴权依然完全可用，未受全局 429 锁定
    assert limiter.check_auth_allowed("198.51.100.9")[0] is True
    req_admin = MagicMock(spec=Request)
    req_admin.method = "GET"
    req_admin.client = MagicMock(host="198.51.100.9")
    req_admin.url = MagicMock(path="/api-keys")
    req_admin.headers = {"authorization": "Bearer super_secret_admin_pass"}
    req_admin.query_params = {}
    require_web_auth(req_admin)


def test_require_web_auth_rejects_html_accept_spoofing(monkeypatch):
    """验证客户端伪造 Accept: text/html 无法绕过管理控制台密码校验。"""
    monkeypatch.setattr(settings, "web_password", "super_secret_admin_pass")

    req_spoof = MagicMock(spec=Request)
    req_spoof.method = "GET"
    req_spoof.headers = {"accept": "text/html,application/xhtml+xml"}
    req_spoof.query_params = {}
    with pytest.raises(HTTPException) as exc_info:
        require_web_auth(req_spoof)
    assert exc_info.value.status_code == 401
