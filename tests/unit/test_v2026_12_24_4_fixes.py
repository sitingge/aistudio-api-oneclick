"""v2026.12.24.4 修复的回归测试：慢失败报错、假流式中断、半个表情、配置校验、更新包校验。"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException

from aistudio_api.api.schemas import GeminiGenerateContentRequest
from aistudio_api.application import api_service_gemini as svc
from aistudio_api.application.api_key_policy import (
    normalize_api_key_record,
    normalize_api_key_template,
)
from aistudio_api.infrastructure.gateway.model_defaults import (
    _defaults_from_mapping,
    validate_config_sections,
)
from aistudio_api.infrastructure.gateway.wire_codec import encode_count_tokens_body
from aistudio_api.infrastructure.gateway.wire_types import AistudioContent
from aistudio_api.infrastructure.utils import activity_log, error_log

MODEL = "gemini-3.8-flash"
REPO = "sitingge/aistudio-api-oneclick"


def _request() -> GeminiGenerateContentRequest:
    return GeminiGenerateContentRequest.model_validate(
        {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
    )


@pytest.fixture
def fast_keepalive(monkeypatch):
    """把 10 秒等待缩短，并跳过模型名解析。"""
    real = asyncio.wait_for

    async def short(awaitable, timeout=None):
        return await real(awaitable, timeout=0.01 if timeout == 10.0 else timeout)

    async def same_name(name, _client):
        return name

    monkeypatch.setattr(asyncio, "wait_for", short)
    monkeypatch.setattr(svc, "resolve_model_path", same_name)
    error_log.clear_errors()


# ---------- 调用 ----------


@pytest.mark.asyncio
async def test_slow_failure_returns_error_body(monkeypatch, fast_keepalive):
    """非流式请求 10 秒后才失败：客户端要收到错误内容，错误日志里也要有记录。"""

    async def slow_fail(*_a, **_k):
        await asyncio.sleep(0.05)
        raise HTTPException(429, detail={"message": "Rate limit exceeded"})

    monkeypatch.setattr(svc, "generate_complete", slow_fail)
    resp = await svc.handle_gemini_generate_content(
        MODEL, _request(), object(), stream=False
    )
    body = b"".join([chunk async for chunk in resp.body_iterator])
    assert json.loads(body)["error"]["code"] == 429
    assert len(error_log.list_errors()) == 1


@pytest.mark.asyncio
async def test_fake_stream_disconnect_finishes_activity(monkeypatch, fast_keepalive):
    """假流式进行中客户端断开：生成任务被取消，调用记录不能一直停在进行中。"""
    cancelled = asyncio.Event()
    finished: list[str] = []

    async def never_ends(*_a, **_k):
        try:
            await asyncio.sleep(60)
        finally:
            cancelled.set()

    monkeypatch.setattr(svc, "generate_complete", never_ends)
    monkeypatch.setattr(
        activity_log, "finish", lambda _id, **kw: finished.append(kw.get("status"))
    )
    resp = await svc.handle_gemini_generate_content(
        f"{MODEL}-假流式", _request(), object(), stream=True
    )
    stream = resp.body_iterator
    await stream.__anext__()
    await stream.aclose()
    assert cancelled.is_set()
    assert finished == ["aborted"]


def test_half_emoji_never_breaks_request_body():
    body = encode_count_tokens_body(
        model=MODEL, contents=[AistudioContent.from_user_prompt("a\ud83d b 😀 中文")]
    )
    assert "a\ufffd b 😀 中文" in body
    body.encode("utf-8")


# ---------- 配置 ----------


@pytest.mark.parametrize("value", [-1, 100000, True, "x"])
def test_bad_clear_index_is_rejected_on_save(value):
    rule = {
        "name": "r",
        "match": {"contains": ["gemini"]},
        "clear_generation_config_indexes": [value],
    }
    with pytest.raises(ValueError):
        validate_config_sections({"model_defaults": {"profiles": [rule]}})


def test_generation_default_aliases():
    got = _defaults_from_mapping(
        {"generation_config_defaults": {"max_output_tokens": 1111, "topP": 0.5}}
    ).generation_config_defaults
    assert got == {"max_tokens": 1111, "top_p": 0.5}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("gemini-9-other", ["gemini-9-other"]),
        ("gemini-a, models/gemini-b", ["gemini-a", "gemini-b"]),
        (["gemini-a", "gemini-a"], ["gemini-a"]),
        (None, []),
    ],
)
def test_allowed_models_written_as_text(raw, expected):
    assert (
        normalize_api_key_record({"key": "k", "allowed_models": raw})["allowed_models"]
        == expected
    )
    assert (
        normalize_api_key_template({"name": "t", "allowed_models": raw})[
            "allowed_models"
        ]
        == expected
    )


def test_allowed_models_wrong_type_is_rejected_on_save():
    with pytest.raises(ValueError):
        validate_config_sections(
            {"api_keys": [{"key": "k", "allowed_models": {"a": 1}}]}
        )


# ---------- 更新包校验 ----------


@pytest.fixture
def updater():
    path = Path(__file__).resolve().parents[2] / "scripts" / "updater.py"
    spec = importlib.util.spec_from_file_location("updater_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _zip(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("main.py", text)
    return buf.getvalue()


GOOD, EVIL = _zip("good"), _zip("evil")
DIGEST = hashlib.sha256(GOOD).hexdigest()
ASSET = f"https://github.com/{REPO}/releases/download/v1-stable/aistudio-api-oneclick-stable.zip"


def _network(monkeypatch, updater, replies, page=""):
    """replies: 域名前缀 -> 内容；没列出的一律当作连不上。"""
    visited: list[str] = []

    def download(url, **_k):
        visited.append(url)
        for prefix, data in replies.items():
            if url.startswith(prefix):
                return data
        raise OSError("unreachable")

    def text(url, **_k):
        visited.append(url)
        if page and url.startswith("https://github.com/"):
            return page
        raise OSError("unreachable")

    monkeypatch.setattr(updater, "_http_download_bytes", download)
    monkeypatch.setattr(updater, "_http_get_text", text)
    return visited


def _remote(**extra):
    return {
        "tag_name": "v1-stable",
        "asset_url": ASSET,
        "asset_digest": DIGEST,
        **extra,
    }


def test_update_rejects_tampered_mirror(monkeypatch, updater):
    _network(
        monkeypatch,
        updater,
        {"https://ghfast.top/": EVIL, "https://ghproxy.net/": EVIL},
    )
    with pytest.raises(RuntimeError, match="SHA-256"):
        updater._download_release_archive(REPO, _remote())


def test_update_uses_next_mirror_when_digest_matches(monkeypatch, updater):
    _network(
        monkeypatch,
        updater,
        {"https://ghfast.top/": EVIL, "https://ghproxy.net/": GOOD},
    )
    assert updater._download_release_archive(REPO, _remote()) == GOOD


def test_update_without_digest_never_touches_mirrors(monkeypatch, updater):
    visited = _network(monkeypatch, updater, {"https://ghfast.top/": EVIL})
    with pytest.raises(RuntimeError, match="代理"):
        updater._download_release_archive(REPO, _remote(asset_digest=""))
    with pytest.raises(RuntimeError, match="代理"):
        updater._download_archive(REPO, "save")
    assert visited and all(
        u.startswith(("https://github.com/", "https://codeload.github.com/"))
        for u in visited
    )


def test_update_reads_digest_from_official_page(monkeypatch, updater):
    page = f'<a href="/{REPO}/releases/download/v1-stable/aistudio-api-oneclick-stable.zip">x</a> sha256:{DIGEST}'
    _network(monkeypatch, updater, {"https://ghproxy.net/": GOOD}, page)
    assert (
        updater._download_release_archive(REPO, _remote(asset_url="", asset_digest=""))
        == GOOD
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"asset_url": "https://evil.example/a.zip"},
        {
            "asset_url": f"https://github.com/{REPO}/../../other/repo/releases/download/v1/a.zip"
        },
        {"tag_name": "../../../other/repo/releases/download/v1"},
    ],
)
def test_update_refuses_foreign_address(monkeypatch, updater, extra):
    visited = _network(monkeypatch, updater, {"https://": EVIL})
    with pytest.raises(RuntimeError):
        updater._download_release_archive(REPO, _remote(**extra))
    assert visited == []
