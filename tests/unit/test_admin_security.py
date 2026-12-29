"""后台与密钥接口的安全回归测试：模拟真实启动时的来源判断（含 uvicorn 代理头处理），逐条复现已知攻击方式。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from aistudio_api.api import app as app_module
from aistudio_api.application import admin_access
from aistudio_api.application.admin_access import AdminAccessStore, AuthRateLimiter
from aistudio_api.config import settings
from aistudio_api.infrastructure.gateway import model_defaults
from aistudio_api.infrastructure.utils import activity_log, error_log

PASSWORD = "correct-horse-battery"
LOCAL = ("127.0.0.1", 50000)
OUTSIDE = ("203.0.113.7", 50000)
JSON = {"accept": "application/json"}


@pytest.fixture
def server(monkeypatch, tmp_path):
    """全新安装的服务：没有密码、没有 Key，且不使用任何测试专用放行。"""
    config = tmp_path / "config.yaml"
    config.write_text("api_keys: []\n", encoding="utf-8")
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(config))
    monkeypatch.delenv("AISTUDIO_LOCAL_HOSTNAMES", raising=False)
    monkeypatch.setattr(activity_log, "_TEST_PEER_NAMES", frozenset())
    monkeypatch.setattr(settings, "web_password", None)
    monkeypatch.setattr(settings, "api_keys", frozenset())
    monkeypatch.setattr(admin_access, "auth_rate_limiter", AuthRateLimiter())
    monkeypatch.setattr(admin_access, "admin_access_store", AdminAccessStore())
    monkeypatch.setattr(app_module, "_auth_noise_seen", {})
    error_log.clear_errors()
    model_defaults.invalidate_config_cache()
    yield tmp_path
    model_defaults.invalidate_config_cache()


def _client(peer=LOCAL, base_url="http://127.0.0.1:8080") -> httpx.AsyncClient:
    asgi = ProxyHeadersMiddleware(app_module.app, trusted_hosts="127.0.0.1,::1")
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=asgi, client=peer),
        base_url=base_url,
        headers=JSON,
    )


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------- 没有设置密码时 ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["127.0.0.1:8080", "localhost:8080", "[::1]:8080"])
async def test_local_browser_enters_without_password(server, host):
    async with _client() as c:
        assert (await c.get("/api-keys", headers={"host": host})).status_code == 200
        assert (await c.get("/auth/check", headers={"host": host})).json()[
            "admin_access_allowed"
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("peer", "headers"),
    [
        (OUTSIDE, {}),
        (OUTSIDE, {"x-forwarded-for": "127.0.0.1"}),
        (LOCAL, {"x-forwarded-for": "127.0.0.1"}),
        (LOCAL, {"x-forwarded-for": "testclient"}),
        (LOCAL, {"x-real-ip": "127.0.0.1"}),
        (LOCAL, {"forwarded": "for=127.0.0.1"}),
        (LOCAL, {"cf-ray": "1", "cf-connecting-ip": "127.0.0.1"}),
        (LOCAL, {"via": "1.1 frp"}),
        (LOCAL, {"host": "ai.example.com"}),
        (LOCAL, {"host": "203.0.113.9:8080"}),
        (LOCAL, {"host": "127.0.0.1.evil.example:8080"}),
    ],
)
async def test_outsider_cannot_enter_without_password(server, peer, headers):
    async with _client(peer) as c:
        assert (await c.get("/api-keys", headers=headers)).status_code == 403
        created = await c.post("/api-keys", headers=headers, json={"name": "x"})
        assert created.status_code == 403
        check = (await c.get("/auth/check", headers=headers)).json()
        assert check["admin_access_allowed"] is False
        # 对话接口同样不能免密调用
        chat = await c.post(
            "/v1/chat/completions", headers=headers, json={"model": "m"}
        )
        assert chat.status_code == 401
    assert "sk-" not in (server / "config.yaml").read_text(encoding="utf-8")


def test_http10_reverse_proxy_is_not_local(server):
    def request(version: str) -> SimpleNamespace:
        return SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"host": "127.0.0.1:8080"},
            scope={"http_version": version},
        )

    assert activity_log.is_direct_local_request(request("1.1"))
    assert not activity_log.is_direct_local_request(request("1.0"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("origin", "status"),
    [
        ("https://evil.example", 401),
        ("null", 401),
        ("chrome-extension://abc", 401),
        ("moz-extension://12345678-1234-1234-1234-1234567890ab", 401),
        # 没有账号，本机合法页面放行后会停在“服务未就绪”
        ("http://localhost:3000", 503),
    ],
)
async def test_foreign_website_cannot_use_keyless_api(server, origin, status):
    async with _client() as c:
        resp = await c.post(
            "/v1/chat/completions", headers={"origin": origin}, json={"model": "m"}
        )
    assert resp.status_code == status


# ---------- 密码输错锁定 ----------


@pytest.mark.asyncio
async def test_background_polling_never_locks_out_correct_password(server):
    """浏览器扩展用旧密码 / 没填密码不停轮询时，管理员输入正确密码必须能进。"""
    admin_access.admin_access_store.set_ui_password(new_password=PASSWORD)
    async with _client() as c:
        for _ in range(40):
            assert (await c.get("/pool/extension/status")).status_code == 401
            old = await c.get("/pool/extension/status", headers=_bearer("old-password"))
            assert old.status_code == 401
        assert (await c.get("/api-keys", headers=_bearer(PASSWORD))).status_code == 200
    # 同样的失败不会把错误日志刷满
    assert len(error_log.list_errors()) <= 3


@pytest.mark.asyncio
async def test_password_guessing_is_locked(server):
    admin_access.admin_access_store.set_ui_password(new_password=PASSWORD)
    async with _client(OUTSIDE) as c:
        codes = [
            (await c.get("/api-keys", headers=_bearer(f"guess-{i}"))).status_code
            for i in range(12)
        ]
        assert codes == [401] * 9 + [429] * 3
        locked = await c.get("/api-keys", headers=_bearer(PASSWORD))
        assert locked.status_code == 429
        assert "秒后再试" in locked.json()["error"]["message"]
    async with _client() as c:
        assert (await c.get("/api-keys", headers=_bearer(PASSWORD))).status_code == 200


def test_rate_limiter_rules():
    limiter = AuthRateLimiter()
    # 同一个 IPv6 /64 内换地址不能重置计数
    for i in range(10):
        limiter.record_auth_failure(f"2001:db8::{i:x}", f"guess-{i}")
    assert limiter.check_auth_allowed("2001:db8::ffff")[0] is False
    assert limiter.check_auth_allowed("2001:db8:1::1")[0] is True

    # 表被刷满时，已锁定的来源不能被顺带放出来
    limiter._MAX_SOURCES = 20
    limiter._GLOBAL_MAX_DISTINCT = 10_000
    for i in range(60):
        limiter.record_auth_failure(f"198.51.100.{i}", "guess")
    assert limiter.check_auth_allowed("2001:db8::1")[0] is False

    # 不断更换来源 IP 也受全局上限约束；最近登录成功过的来源与本机不受影响
    limiter = AuthRateLimiter()
    limiter.record_auth_success("192.0.2.1")
    for i in range(300):
        limiter.record_auth_failure(f"10.0.{i // 250}.{i % 250}", f"guess-{i}")
    assert limiter.check_auth_allowed("192.0.2.2")[0] is False
    assert limiter.check_auth_allowed("192.0.2.1")[0] is True
    assert limiter.check_auth_allowed("127.0.0.1")[0] is True


@pytest.mark.asyncio
async def test_forged_cloudflare_header_cannot_change_identity(server, monkeypatch):
    """容器内的可信网桥 + 普通 Nginx：伪造 CF 头不能冒充白名单 IP，也不能靠换 IP 无限猜密码。"""
    monkeypatch.setenv("AISTUDIO_TRUSTED_PROXIES", "172.18.0.1")
    request = SimpleNamespace(
        client=SimpleNamespace(host="172.18.0.1"),
        scope={"http_version": "1.1"},
        headers={
            "x-forwarded-for": "203.0.113.7",
            "cf-ray": "forged",
            "cf-connecting-ip": "198.51.100.1",
        },
    )
    assert activity_log.extract_client_ip(request) == "203.0.113.7"
    monkeypatch.setenv("AISTUDIO_TRUST_CF_HEADERS", "1")
    assert activity_log.extract_client_ip(request) == "198.51.100.1"


def test_container_only_trusts_its_own_bridge():
    route = (
        "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
        "eth0\t00000000\t010012AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
        "eth0\t000012AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
    )
    assert [str(n) for n in activity_log._parse_proc_net_route(route)] == [
        "172.18.0.0/16"
    ]


# ---------- 白名单与密码管理 ----------


@pytest.mark.asyncio
async def test_whitelist_mode_does_not_treat_proxied_request_as_localhost(server):
    store = admin_access.admin_access_store
    store.update_settings(mode="whitelist", operator_ip="127.0.0.1")
    async with _client() as c:
        assert (await c.get("/api-keys")).status_code == 200
        proxied = await c.get("/api-keys", headers={"host": "ai.example.com"})
        assert proxied.status_code == 403
        assert proxied.json()["detail"]["can_request_approval"] is False
    assert store.get_snapshot()["pending"] == []
    with pytest.raises(ValueError, match="来源 IP"):
        store.update_settings(mode="whitelist", operator_ip="unknown")


@pytest.mark.asyncio
async def test_password_rules(server):
    async with _client() as c:
        for weak in ("1234567", "12345678", "aaaaaaaa", "Admin123"):
            r = await c.put("/admin/access/password", json={"new_password": weak})
            assert r.status_code == 400, weak
        ok = await c.put("/admin/access/password", json={"new_password": PASSWORD})
        assert ok.status_code == 200
    # 远程清除密码会立刻把自己锁在外面，直接拒绝
    async with _client(OUTSIDE) as c:
        body = {"new_password": "", "current_password": PASSWORD}
        r = await c.put("/admin/access/password", json=body, headers=_bearer(PASSWORD))
        assert r.status_code == 400
    async with _client() as c:
        r = await c.put("/admin/access/password", json=body, headers=_bearer(PASSWORD))
        assert r.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content", ["{broken", "[]", '{"web_password": {"hash": "zz"}}']
)
async def test_corrupted_access_file_never_opens_the_door(server, monkeypatch, content):
    store = admin_access.admin_access_store
    store.set_ui_password(new_password=PASSWORD)
    path = server / "admin_access.json"
    path.write_text(content, encoding="utf-8")
    # 运行中损坏：继续使用内存里的上一份配置
    async with _client() as c:
        assert (await c.get("/api-keys")).status_code == 401
        assert (await c.get("/api-keys", headers=_bearer(PASSWORD))).status_code == 200
    # 重启后才发现损坏：锁定，而不是退回免密
    monkeypatch.setattr(admin_access, "admin_access_store", AdminAccessStore())
    async with _client() as c:
        locked = await c.get("/api-keys")
        assert locked.status_code == 503
        assert "admin_access.json" in locked.json()["detail"]["message"]
        # 环境变量密码始终是可用的救急入口
        monkeypatch.setattr(settings, "web_password", "emergency-password")
        ok = await c.get("/api-keys", headers=_bearer("emergency-password"))
        assert ok.status_code == 200
    # 远端无 Key 推理请求仍被 401 拦截
    async with _client(OUTSIDE) as c_out:
        assert (
            await c_out.post("/v1/chat/completions", json={"model": "m"})
        ).status_code == 401
    # 重新保存时，损坏的原文件会留一份备份
    admin_access.admin_access_store.update_settings(mode="off", operator_ip="127.0.0.1")
    assert json.loads(path.read_text(encoding="utf-8"))["mode"] == "off"
    assert list(server.glob("admin_access.json.broken-*"))


def test_server_gets_initial_password_once(server, monkeypatch):
    monkeypatch.setattr(admin_access, "_is_unattended_server", lambda: False)
    assert admin_access.ensure_initial_password() is None
    monkeypatch.setattr(admin_access, "_is_unattended_server", lambda: True)
    monkeypatch.setenv("AISTUDIO_AUTO_PASSWORD", "0")
    assert admin_access.ensure_initial_password() is None
    monkeypatch.delenv("AISTUDIO_AUTO_PASSWORD")

    password = admin_access.ensure_initial_password()
    assert password and admin_access.verify_web_password(password)
    note = server / admin_access.INITIAL_PASSWORD_FILENAME
    assert note.read_text(encoding="utf-8").strip() == password
    assert password not in (server / "admin_access.json").read_text(encoding="utf-8")
    assert admin_access.ensure_initial_password() is None
    admin_access.admin_access_store.set_ui_password(
        new_password=PASSWORD, current_password=password
    )
    assert not note.exists()


# ---------- 其它加固 ----------


@pytest.mark.asyncio
async def test_large_body_is_rejected_before_it_is_read(server):
    admin_access.admin_access_store.set_ui_password(new_password=PASSWORD)
    sent = 0

    async def body():
        nonlocal sent
        for _ in range(64):
            sent += 1
            yield b"x" * 65536

    async with _client(OUTSIDE) as c:
        for path, code in (
            ("/v1/chat/completions", 401),
            ("//v1//responses", 401),
            ("/pool/import", 401),
        ):
            sent = 0
            resp = await c.post(path, content=body())
            assert resp.status_code == code
            assert sent <= 1


@pytest.mark.asyncio
async def test_pages_cannot_be_framed_by_other_sites(server):
    async with _client() as c:
        resp = await c.get("/", headers={"accept": "text/html"})
    assert resp.headers["x-frame-options"] == "SAMEORIGIN"
    assert "frame-ancestors" in resp.headers["content-security-policy"]


@pytest.mark.asyncio
async def test_config_error_message_does_not_reveal_keys(server):
    (server / "config.yaml").write_text(
        "rotator: [1, 2\napi_keys: sk-secret-value\n", encoding="utf-8"
    )
    model_defaults.invalidate_config_cache()
    async with _client() as c:
        resp = await c.post("/api-keys", json={"name": "x"})
        assert resp.status_code == 400
        assert "sk-secret-value" not in resp.text and "第" in resp.text
