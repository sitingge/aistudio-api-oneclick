"""验证从上游移植的核心增强：503 高负载防刷额度、地区隔离、429 JSPB 解析、动态思考、IPC 摘要与 rpc.send 传输。"""

from __future__ import annotations

import base64
import json
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from aistudio_api.application import api_service_gemini
from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.application.chat_service import _normalize_gemini_thinking_config
from aistudio_api.domain.errors import (
    AccountRestrictedError,
    RegionNotSupportedError,
    RequestError,
    UsageLimitExceeded,
    classify_error,
    is_account_restricted_payload,
    is_quota_counting_503_error,
    is_quota_counting_503_payload,
    is_region_restricted_payload,
    parse_quota_error_info,
)
from aistudio_api.infrastructure.account.cookie_parser import (
    invalidate_auth_cookie_cache,
    invalidate_meta_cache,
    load_cookies_from_auth_file,
    parse_benefit_tier_response,
)
from aistudio_api.infrastructure.gateway.transport import HTTPStreamTransport
from aistudio_api.infrastructure.gateway.wire_codec import (
    _supports_long_output_capability,
)
from aistudio_api.infrastructure.gateway.wire_types import (
    AistudioContent,
    AistudioPart,
)
from aistudio_api.infrastructure.waa.signer import WaaSigner, extract_page_prompt


def test_overload_503_detection_and_fail_fast_without_retry(monkeypatch):
    err = RequestError(
        503,
        "This model is currently experiencing high demand. Spikes in demand are usually temporary.",
    )
    assert is_quota_counting_503_payload(str(err)) is True
    assert is_quota_counting_503_error(err) is True
    assert api_service_gemini.is_network_class_error(err) is False

    other_503 = RequestError(503, "upstream gateway temporarily unavailable")
    assert is_quota_counting_503_error(other_503) is False
    assert api_service_gemini.is_network_class_error(other_503) is True

    recorded_rotator: list[tuple[str, str]] = []
    recorded_runtime: list[tuple[str, str]] = []
    monkeypatch.setattr(
        api_service_gemini,
        "_record_request_rotator_event",
        lambda ev, *, model, request_ctx, **kw: recorded_rotator.append((ev, model)),
    )
    monkeypatch.setattr(
        api_service_gemini.runtime_state,
        "record",
        lambda model, ev, **kw: recorded_runtime.append((model, ev)),
    )

    import asyncio

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            api_service_gemini.handle_attempt_exception(
                err,
                attempt=0,
                model_path="gemini-4-hydrogen",
                normalized_model="models/gemini-4-hydrogen",
                request_ctx=None,
            )
        )
    assert exc_info.value.status_code == 503
    assert "计入账号额度" in str(exc_info.value.detail)
    assert recorded_rotator == [("error", "models/gemini-4-hydrogen")]
    assert recorded_runtime == [("models/gemini-4-hydrogen", "errors")]


def test_region_not_supported_is_isolated_from_account_restriction(monkeypatch):
    body = '[null,null,[7,"User location is not supported for the API use."]]'
    classified = classify_error(400, body)
    assert isinstance(classified, RegionNotSupportedError)
    assert is_region_restricted_payload(body) is True
    assert is_account_restricted_payload(body) is False

    restricted_body = (
        '[null,null,[7,"https://myaccount.google.com/restrictions servicerestricted"]]'
    )
    assert isinstance(classify_error(403, restricted_body), AccountRestrictedError)

    disabled_called: list[str] = []
    fake_svc = SimpleNamespace(
        get_active_account=lambda: SimpleNamespace(id="acc_1", auth_user="0"),
        toggle_account_enabled=lambda aid, enabled: disabled_called.append(aid),
        mark_needs_verification=lambda aid, reason: disabled_called.append(aid),
    )
    monkeypatch.setattr(api_service_gemini.runtime_state, "account_service", fake_svc)

    import asyncio

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            api_service_gemini.handle_attempt_exception(
                classified,
                attempt=0,
                model_path="gemini-4-hydrogen",
                normalized_model="models/gemini-4-hydrogen",
                request_ctx=None,
            )
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["type"] == "region_not_supported"
    assert disabled_called == []


def test_quota_error_parser_jspb_field29_field33_and_natural_duration():
    future_ts = int(time.time()) + 7200
    jspb_body = json.dumps(
        [
            8,
            "Quota exceeded",
            [
                [
                    "type.googleapis.com/google.internal.alkalimakersuite.v1.GeminiApiErrorDetails",
                    {
                        "29": [
                            [
                                [
                                    "user",
                                    "Daily token limit reached",
                                    None,
                                    "generate_content_free_tier_input_token_count",
                                    "PerDay",
                                ]
                            ]
                        ],
                        "33": [future_ts, 0],
                    },
                ]
            ],
        ]
    )
    exc = classify_error(429, jspb_body)
    assert isinstance(exc, UsageLimitExceeded)
    assert exc.quota_info is not None
    assert exc.quota_info.dimension == "token"
    assert exc.quota_info.unit == "day"
    assert exc.quota_info.is_daily is True
    assert exc.quota_info.badge_label == "TPD"
    assert 7100 <= (exc.quota_info.retry_after_seconds or 0) <= 7250

    nat = parse_quota_error_info(
        "You have reached your usage limit for requests. It resets in 8 hours, 56 minutes."
    )
    assert nat.dimension == "request"
    assert nat.is_daily is True
    assert nat.badge_label == "RPD"
    assert nat.retry_after_seconds == pytest.approx(8 * 3600 + 56 * 60)


def test_rotator_records_structured_429_badge_and_duration(tmp_path, monkeypatch):
    from aistudio_api.application import account_rotator as rotator_mod

    monkeypatch.setattr(
        rotator_mod,
        "resolve_rotator_state_file",
        lambda: tmp_path / "rotator_stats.json",
    )
    fake_acc = SimpleNamespace(
        id="acc_test_429",
        name="u0",
        email="u0@example.com",
        auth_user="0",
        tier="Free",
        enabled=True,
        needs_verification=False,
        group="default",
        notes="",
        groups=["default"],
    )
    fake_store = SimpleNamespace(
        list_accounts=lambda: [fake_acc],
        get_account=lambda aid: fake_acc if aid == fake_acc.id else None,
    )
    rotator = AccountRotator(fake_store)  # type: ignore[arg-type]
    qinfo = parse_quota_error_info(
        "Quota exceeded for metric: generate_content_free_tier_requests, limit: 50. Please retry in 45s. requests per minute"
    )
    rotator.record_rate_limited(
        fake_acc.id, model="gemini-4-hydrogen", quota_info=qinfo
    )
    all_stats = rotator.get_all_stats()
    model_stat = all_stats[fake_acc.id]["today_models"]["gemini-4-hydrogen"]
    assert model_stat["last_limit_badge"] == "RPM"
    assert 40 <= int(model_stat["cooldown_remaining"]) <= 50


def test_dynamic_thinking_budget_minus_one_and_helium_long_output():
    wire = _normalize_gemini_thinking_config(
        {"thinkingBudget": -1}, model="models/gemini-4-hydrogen"
    )
    assert wire == [1, -1]

    with pytest.raises(ValueError, match="cannot be disabled"):
        _normalize_gemini_thinking_config(
            {"thinkingBudget": 0}, model="models/gemini-4-hydrogen"
        )

    with pytest.raises(ValueError, match="-1"):
        _normalize_gemini_thinking_config(
            {"thinkingBudget": -2}, model="models/gemini-4-hydrogen"
        )

    assert _supports_long_output_capability("gemini-helium") is True
    assert _supports_long_output_capability("models/gemini-helium") is True


def test_benefit_tier_sparse_parsing_and_cookie_mtime_cache(tmp_path):
    assert parse_benefit_tier_response("[,1,0]") == "Free"
    assert parse_benefit_tier_response("[1,null,0]") == "Pro"
    assert parse_benefit_tier_response("[[2]]") == "Ultra"

    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps({"cookies": [{"name": "SAPISID", "value": "v1"}]}),
        encoding="utf-8",
    )
    invalidate_auth_cookie_cache()
    invalidate_meta_cache()
    assert load_cookies_from_auth_file(auth_file)["SAPISID"] == "v1"
    auth_file.write_text(
        json.dumps({"cookies": [{"name": "SAPISID", "value": "v2_longer"}]}),
        encoding="utf-8",
    )
    assert load_cookies_from_auth_file(auth_file)["SAPISID"] == "v2_longer"


def test_waa_signer_sends_digest_and_page_prompt_without_wire_contents():
    captured: list[tuple[str, dict[str, object]]] = []

    class _FakeProc:
        is_running = True

        async def request(self, method: str, params=None, *, timeout=95.0):
            captured.append((method, dict(params or {})))
            return {
                "ok": True,
                "proof": "!fake_proof_token",
                "poolState": "hot",
                "headers": {"User-Agent": "Firefox/159.0"},
            }

    signer = WaaSigner(process=_FakeProc())  # type: ignore[arg-type]
    contents = [
        AistudioContent(role="user", parts=[AistudioPart(text="old turn " * 200)]),
        AistudioContent(role="model", parts=[AistudioPart(text="old reply")]),
        AistudioContent(
            role="user",
            parts=[
                AistudioPart(text="hidden thought", thought=True),
                AistudioPart(text="latest prompt"),
            ],
        ),
    ]
    assert extract_page_prompt(contents) == "latest prompt"

    import asyncio

    proof = asyncio.run(
        signer.generate_snapshot(
            contents=contents,
            cookies={"__Secure-1PSID": "sid1", "SAPISID": "sap1"},
            auth_user="0",
            tier="Pro",
            model="models/gemini-4-hydrogen",
        )
    )
    assert proof == "!fake_proof_token"
    assert len(captured) == 1
    method, payload = captured[0]
    assert method == "proof.mint"
    assert "wireContents" not in payload
    assert payload["prompt"] == ""
    assert payload["pagePrompt"] == "latest prompt"
    assert isinstance(payload["digest"], str) and len(payload["digest"]) == 64


def test_http_transport_uses_ipc_rpc_send_for_unary_and_stream():
    calls: list[tuple[str, dict[str, object]]] = []

    class _FakeIpcProc:
        is_running = True

        async def request(self, method: str, params=None, *, timeout=95.0):
            calls.append((method, dict(params or {})))
            return {
                "ok": True,
                "status": 200,
                "body": base64.b64encode(b'["ok"]').decode("ascii"),
            }

        async def stream_request(self, method: str, params=None, *, timeout=900.0):
            calls.append((method, dict(params or {})))
            yield {"event": "response", "ok": True, "status": 200}
            yield {"event": "chunk", "ok": True, "encoding": "utf8", "data": "hello "}
            yield {
                "event": "chunk",
                "ok": True,
                "encoding": "base64",
                "data": base64.b64encode(b"world").decode("ascii"),
            }
            yield {"event": "done", "ok": True}

    transport = HTTPStreamTransport(ipc_process=_FakeIpcProc(), use_ipc=True)  # type: ignore[arg-type]
    url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkalimakersuite.v1.MakerSuiteService/GenerateContent"
    cookies = {"__Secure-1PSID": "sid1", "SAPISID": "sap1"}
    body = json.dumps(["models/gemini-4-hydrogen", [], None, None, "!proof123"])

    import asyncio

    status, raw = asyncio.run(
        transport.send_request(
            url=url, headers={}, body=body, auth_user="0", tier="Pro", cookies=cookies
        )
    )
    assert status == 200
    assert raw == b'["ok"]'
    assert calls[0][0] == "rpc.send"
    assert calls[0][1]["proof"] == "!proof123"
    assert calls[0][1]["stream"] is False

    async def _collect():
        out = []
        async for ev in transport.send_streaming_request(
            url=url, headers={}, body=body, auth_user="0", tier="Pro", cookies=cookies
        ):
            out.append(ev)
        return out

    events = asyncio.run(_collect())
    assert events == [("status", 200), ("chunk", b"hello "), ("chunk", b"world")]
    assert calls[1][1]["stream"] is True
