"""回归测试：流式传输强制 Accept-Encoding: identity，避免 Google 上游 gzip 块缓冲把真流式拖成假流。"""

from __future__ import annotations

import pytest

from aistudio_api.infrastructure.gateway.transport import HTTPStreamTransport


@pytest.mark.asyncio
async def test_streaming_request_forces_identity_accept_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_headers: dict[str, str] = {}

    class _FakeResp:
        status_code = 200
        headers = type("H", (), {"get_list": staticmethod(lambda _k: [])})()

        async def aiter_bytes(self):
            yield b'[[[[[[[[null,"ok"]]]]]]]]'

        async def aclose(self) -> None:
            return None

    class _FakeClient:
        is_closed = False

        def build_request(self, method: str, url: str, *, headers=None, content=None):
            captured_headers.clear()
            for k, v in (headers or {}).items():
                captured_headers[k.lower()] = str(v)
            return (method, url, headers, content)

        async def send(self, _req, *, stream: bool = False):
            assert stream is True
            return _FakeResp()

    transport = HTTPStreamTransport(proxy_url="")

    async def _fake_get_client(*, force_http1: bool = False):
        return _FakeClient(), False

    monkeypatch.setattr(transport, "_get_client", _fake_get_client)

    events = []
    async for ev in transport.send_streaming_request(
        url="https://alkalimakersuite-pa.clients6.google.com/$rpc/test",
        headers={"accept-encoding": "gzip, deflate, br", "User-Agent": "test"},
        body="[]",
        cookies={"SAPISID": "abc", "SID": "def"},
    ):
        events.append(ev)

    assert captured_headers.get("accept-encoding") == "identity"
    assert ("status", 200) in events
    assert any(kind == "chunk" for kind, _ in events)
