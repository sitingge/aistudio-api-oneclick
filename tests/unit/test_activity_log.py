"""调用活动表（实时进行中数量 + 模型/方式/结果/token/耗时）的单元测试。"""

from __future__ import annotations

import time

from aistudio_api.infrastructure.utils import activity_log


def setup_function() -> None:
    activity_log.clear()
    activity_log.set_protocol("gemini")


def test_begin_marks_active_and_finish_records_usage():
    entry_id = activity_log.begin(
        model="models/gemini-3.8-flash",
        mode="流式",
        stream=True,
        protocol="openai",
        account_id="acc_1",
        account_email="a@example.com",
        auth_user="0",
    )
    snap = activity_log.snapshot(limit=10)
    assert snap["active"] == 1
    assert snap["items"][0]["status"] == "active"
    assert snap["items"][0]["protocol"] == "openai"
    assert snap["items"][0]["account_email"] == "a@example.com"

    time.sleep(0.01)
    activity_log.finish(
        entry_id,
        status="ok",
        http_status=200,
        prompt_tokens=120,
        completion_tokens=80,
        total_tokens=200,
    )
    snap = activity_log.snapshot(limit=10)
    assert snap["active"] == 0
    row = snap["items"][0]
    assert row["status"] == "ok"
    assert row["prompt_tokens"] == 120
    assert row["completion_tokens"] == 80
    assert row["total_tokens"] == 200
    assert row["duration_ms"] is not None and row["duration_ms"] >= 0
    assert snap["totals"]["ok"] == 1


def test_error_entry_keeps_message_and_counts_as_failed():
    entry_id = activity_log.begin(model="models/x", mode="同步")
    activity_log.finish(entry_id, status="error", http_status=429, error="rate limited")
    snap = activity_log.snapshot(limit=5)
    row = snap["items"][0]
    assert row["status"] == "error"
    assert row["http_status"] == 429
    assert "rate limited" in (row["error"] or "")
    assert snap["totals"]["error"] == 1


def test_protocol_defaults_and_override():
    assert activity_log.current_protocol() == "gemini"
    activity_log.set_protocol("openai")
    assert activity_log.current_protocol() == "openai"
    entry_id = activity_log.begin(model="m")
    activity_log.finish(entry_id)
    assert activity_log.snapshot()["items"][0]["protocol"] == "openai"


def test_finish_is_idempotent_and_clear_works():
    entry_id = activity_log.begin(model="m")
    activity_log.finish(entry_id, status="ok", prompt_tokens=1)
    activity_log.finish(entry_id, status="error")  # 第二次调用应被忽略
    row = activity_log.snapshot()["items"][0]
    assert row["status"] == "ok"
    assert activity_log.clear() >= 1
    assert activity_log.snapshot()["items"] == []
    assert activity_log.active_count() == 0


def test_thinking_recorded_and_updated():
    entry_id = activity_log.begin(model="models/gemini-4-argon", thinking="auto")
    assert activity_log.snapshot()["items"][0]["thinking"] == "auto"

    activity_log.update_current_thinking("xhigh")
    assert activity_log.snapshot()["items"][0]["thinking"] == "xhigh"

    activity_log.update_current_thinking("high")
    activity_log.finish(entry_id, status="ok")
    row = activity_log.snapshot()["items"][0]
    assert row["thinking"] == "high"
    assert any(ev["stage"] == "思考档位调整" for ev in row["events"])


def test_detailed_timing_and_request_context_recorded():
    tok = activity_log.set_request_context(
        received_at=time.time() - 0.05,
        path="/v1/chat/completions",
        method="POST",
        client_ip="127.0.0.1",
        api_key_label=activity_log.mask_api_key("sk-aistudio-1234567890abcdef", note="测试卡"),
        requested_model="gemini-4-hydrogen-流式-xhigh",
        protocol="openai",
        reset=True,
    )
    try:
        entry_id = activity_log.begin(
            model="models/gemini-4-hydrogen",
            mode="流式",
            stream=True,
            thinking="xhigh",
            message_count=4,
        )
        activity_log.mark_account(
            entry_id,
            account_id="acc_42",
            account_email="user@example.com",
            auth_user="1",
            attempt=1,
        )
        activity_log.mark_upstream_start(entry_id, model="models/gemini-4-hydrogen", attempt=1)
        time.sleep(0.02)
        activity_log.mark_first_token(entry_id, detail="正文首包")
        active_snap = activity_log.snapshot(limit=5)
        active_row = active_snap["items"][0]
        assert active_row["status"] == "active"
        assert active_row["elapsed_ms"] >= 50
        assert active_row["prepare_ms"] is not None and active_row["prepare_ms"] >= 0
        assert active_row["ttft_ms"] is not None and active_row["ttft_ms"] >= active_row["prepare_ms"]

        time.sleep(0.06)
        activity_log.finish(
            entry_id,
            status="ok",
            http_status=200,
            prompt_tokens=300,
            completion_tokens=120,
            reasoning_tokens=40,
            total_tokens=420,
            finish_reason="STOP",
        )
    finally:
        activity_log.reset_request_context(tok)

    snap = activity_log.snapshot(limit=5)
    row = snap["items"][0]
    assert row["path"] == "/v1/chat/completions"
    assert row["client_ip"] == "127.0.0.1"
    assert row["api_key_label"] == "测试卡"
    assert row["requested_model"] == "gemini-4-hydrogen-流式-xhigh"
    assert row["message_count"] == 4
    assert row["finish_reason"] == "STOP"
    assert row["reasoning_tokens"] == 40
    assert row["received_time"] and "." in row["received_time"]
    assert row["finished_time"] and "." in row["finished_time"]
    assert row["first_token_time"] and "." in row["first_token_time"]
    assert row["generation_ms"] is not None and row["generation_ms"] >= 40
    assert row["duration_ms"] >= row["ttft_ms"]
    assert row["tokens_per_sec"] is not None and row["tokens_per_sec"] > 0
    assert snap["totals"]["avg_ttft_ms"] > 0
    stages = [ev["stage"] for ev in row["events"]]
    assert "收到请求" in stages
    assert "分配账号" in stages
    assert "发送上游请求" in stages
    assert "首次响应" in stages
    assert "请求完成" in stages
    assert activity_log.mask_api_key("sk-aistudio-1234567890abcdef") == "sk-ais...cdef"


def test_auto_retry_config_defaults_disabled_and_validates(tmp_path):
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_auto_retry_settings,
        get_configured_enhancements,
        validate_config_sections,
    )

    defaults = get_configured_enhancements(config_path=tmp_path / "missing.yaml")
    assert defaults["auto_retry"] == {"enabled": False, "max_retries": 0}
    assert get_configured_auto_retry_settings() == {"enabled": False, "max_retries": 0}

    validate_config_sections({"enhancements": {"auto_retry": {"enabled": True, "max_retries": 3}}})
    try:
        validate_config_sections({"enhancements": {"auto_retry": {"enabled": True, "max_retries": 99}}})
    except ValueError as exc:
        assert "auto_retry" in str(exc)
    else:
        raise AssertionError("expected ValueError for invalid max_retries")
