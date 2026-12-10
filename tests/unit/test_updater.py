"""Unit tests for scripts/updater.py upstream check and safe self-update."""

from __future__ import annotations

import importlib.util
import io
import json
import zipfile
from pathlib import Path
from unittest.mock import patch


def _load_updater_module():
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "updater.py"
    spec = importlib.util.spec_from_file_location("aistudio_updater", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_archive_zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            zf.writestr(f"aistudio-api-oneclick-save/{rel}", content)
    return buf.getvalue()


def test_check_update_detects_new_commit_and_lists_changes(tmp_path: Path) -> None:
    updater = _load_updater_module()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "update_state.json").write_text(
        json.dumps({"commit_sha": "1111111aaaaaaa"}), encoding="utf-8"
    )

    commits_payload = [
        {
            "sha": "2222222bbbbbbb",
            "commit": {
                "message": "feat: add new feature\n\ndetails here",
                "committer": {"date": "2026-12-08T08:00:00Z"},
            },
        },
        {
            "sha": "1111111aaaaaaa",
            "commit": {
                "message": "chore: previous commit",
                "committer": {"date": "2026-12-07T08:00:00Z"},
            },
        },
    ]
    compare_payload = {
        "files": [
            {"status": "modified", "filename": "scripts/launcher.ps1"},
            {"status": "added", "filename": "scripts/updater.py"},
        ]
    }

    def fake_get_json(url: str, *, timeout: float = 8.0):
        if "/compare/" in url:
            return compare_payload
        return commits_payload

    with patch.object(updater, "_http_get_json", side_effect=fake_get_json):
        res = updater.check_upstream_update(
            tmp_path, repo="sitingge/aistudio-api-oneclick", branch="save"
        )

    assert res["ok"] is True
    assert res["has_update"] is True
    assert res["remote"]["short_sha"] == "2222222"
    assert len(res["commits"]) == 1
    assert "add new feature" in res["commits"][0]["message"]
    assert len(res["changed_files"]) == 2


def test_check_update_reports_up_to_date_when_sha_matches(tmp_path: Path) -> None:
    updater = _load_updater_module()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "update_state.json").write_text(
        json.dumps({"commit_sha": "2222222bbbbbbb"}), encoding="utf-8"
    )

    commits_payload = [
        {
            "sha": "2222222bbbbbbb",
            "commit": {
                "message": "feat: latest",
                "committer": {"date": "2026-12-08T08:00:00Z"},
            },
        }
    ]
    with patch.object(updater, "_http_get_json", return_value=commits_payload):
        res = updater.check_upstream_update(
            tmp_path,
            repo="sitingge/aistudio-api-oneclick",
            branch="save",
            include_files=False,
        )

    assert res["ok"] is True
    assert res["has_update"] is False


def test_apply_update_preserves_user_data_and_records_state(tmp_path: Path) -> None:
    updater = _load_updater_module()
    (tmp_path / "data" / "accounts").mkdir(parents=True)
    (tmp_path / "data" / "accounts" / "secret.json").write_text("my-secret", encoding="utf-8")
    (tmp_path / "config.yaml").write_text("api_keys: [my-key]\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("old-code", encoding="utf-8")

    archive = _make_archive_zip(
        {
            "src/app.py": "new-code",
            "extension/background.js": "// v2.1.2",
            "config.yaml": "api_keys: []\n",
            "data/accounts/secret.json": "overwritten",
            "waa-signer/.deps/keep.txt": "should-skip",
        }
    )

    res = updater.apply_upstream_update(
        tmp_path,
        repo="sitingge/aistudio-api-oneclick",
        branch="save",
        archive_bytes=archive,
        remote_override={
            "commit_sha": "3333333ccccccc",
            "short_sha": "3333333",
            "date_iso": "2026-12-08T09:00:00Z",
            "date_local": "2026-12-08 17:00:00",
            "message": "feat: release",
        },
    )

    assert res["ok"] is True
    assert res["updated_count"] == 2
    assert res["extension_updated"] is True
    assert (tmp_path / "src" / "app.py").read_text(encoding="utf-8") == "new-code"
    assert (tmp_path / "extension" / "background.js").read_text(encoding="utf-8") == "// v2.1.2"
    # User secrets and config must remain untouched
    assert (tmp_path / "data" / "accounts" / "secret.json").read_text(encoding="utf-8") == "my-secret"
    assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == "api_keys: [my-key]\n"
    assert not (tmp_path / "waa-signer" / ".deps" / "keep.txt").exists()

    saved = json.loads((tmp_path / "data" / "update_state.json").read_text(encoding="utf-8"))
    assert saved["commit_sha"] == "3333333ccccccc"


def test_check_update_falls_back_to_atom_on_403_rate_limit(tmp_path: Path) -> None:
    """当 api.github.com 报 403 rate limit exceeded 时自动回退到无 API 限额的 Atom 订阅源。"""
    import urllib.error

    updater = _load_updater_module()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "update_state.json").write_text(
        json.dumps({"commit_sha": "1111111aaaaaaa"}), encoding="utf-8"
    )

    atom_xml = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>tag:github.com,2008:Grit::Commit/696afa61234567890abcdef1234567890abcdef1</id>
    <link rel="alternate" type="text/html" href="https://github.com/sitingge/aistudio-api-oneclick/commit/696afa61234567890abcdef1234567890abcdef1"/>
    <title>chore: sync dist oneclick build (2026-12-10 23:51)</title>
    <updated>2026-12-10T15:51:00Z</updated>
    <content type="html">&lt;pre style='white-space:pre-wrap'&gt;chore: sync dist oneclick build (2026-12-10 23:51)

feat(browser): add Mozilla Firefox support&lt;/pre&gt;</content>
  </entry>
  <entry>
    <id>tag:github.com,2008:Grit::Commit/1111111aaaaaaa11111111111111111111111111</id>
    <title>old commit</title>
    <updated>2026-12-09T10:00:00Z</updated>
  </entry>
</feed>"""

    rate_limit_err = urllib.error.HTTPError(
        "https://api.github.com/repos/sitingge/aistudio-api-oneclick/commits",
        403,
        "rate limit exceeded",
        hdrs=None,  # type: ignore[arg-type]
        fp=None,
    )

    with (
        patch.object(updater, "_http_get_json", side_effect=rate_limit_err),
        patch.object(updater, "_http_get_text", return_value=atom_xml),
    ):
        res = updater.check_upstream_update(
            tmp_path, repo="sitingge/aistudio-api-oneclick", branch="save"
        )

    assert res["ok"] is True
    assert res["has_update"] is True
    assert res["remote"]["short_sha"] == "696afa6"
    assert len(res["commits"]) == 1
    assert "add Mozilla Firefox support" in res["commits"][0]["message"]


def test_git_clone_uses_update_state_after_zip_apply(tmp_path: Path) -> None:
    """用户目录存在 .git 时，通过菜单 10 ZIP 更新后必须以 update_state.json 为准，不再误报有更新。"""
    updater = _load_updater_module()
    (tmp_path / ".git").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("old", encoding="utf-8")

    archive = _make_archive_zip({"src/app.py": "new"})
    remote_latest = {
        "commit_sha": "fea789f111111111111111111111111111111111",
        "short_sha": "fea789f",
        "date_iso": "2026-12-10T16:28:00Z",
        "date_local": "2026-12-11 00:28:00",
        "message": "chore: sync dist oneclick build",
    }

    applied = updater.apply_upstream_update(
        tmp_path,
        repo="sitingge/aistudio-api-oneclick",
        branch="save",
        archive_bytes=archive,
        remote_override=remote_latest,
    )
    assert applied["ok"] is True

    # 模拟旧 .git HEAD 停在更早的提交 ddf8524
    def fake_git_output(cmd, **kwargs):
        if "rev-parse" in cmd:
            return "ddf8524000000000000000000000000000000000\n"
        if "show" in cmd:
            return "2026-12-08T14:47:00+00:00\n"
        return ""

    commits_payload = [
        {
            "sha": "fea789f111111111111111111111111111111111",
            "commit": {
                "message": "chore: sync dist oneclick build",
                "committer": {"date": "2026-12-10T16:28:00Z"},
            },
        },
        {
            "sha": "ddf8524000000000000000000000000000000000",
            "commit": {
                "message": "old git head",
                "committer": {"date": "2026-12-08T14:47:00Z"},
            },
        },
    ]

    with (
        patch.object(updater.subprocess, "check_output", side_effect=fake_git_output),
        patch.object(updater, "_http_get_json", return_value=commits_payload),
    ):
        res = updater.check_upstream_update(
            tmp_path,
            repo="sitingge/aistudio-api-oneclick",
            branch="save",
            include_files=False,
        )

    assert res["ok"] is True
    assert res["has_update"] is False
    assert res["local"]["short_sha"] == "fea789f"
    assert res["local"]["source"] == "update_state"


