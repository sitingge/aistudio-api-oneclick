"""Upstream GitHub update checker and safe self-updater for aistudio-api oneclick.

Designed to be called by ``scripts/launcher.ps1`` (menu item 10) with zero
third-party dependencies beyond Python stdlib (plus optional ``git`` detection):

- ``check``: query upstream GitHub repository (default ``sitingge/aistudio-api-oneclick``),
  compare against local state (``.git`` HEAD > ``data/update_state.json`` > ``VERSION.txt``),
  and print structured JSON with ``has_update``, commits, and changed files.
- ``apply``: download the upstream release zip (proxy supported; mirrors only when the
  official SHA-256 is known and matches), or the branch zip directly from GitHub,
  safely copy updated files while preserving user ``data/``, ``config.yaml``,
  ``.venv/``, ``dumps/``, and ``waa-signer/.deps/``, and record the applied commit.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import html
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_REPO = "sitingge/aistudio-api-oneclick"
DEFAULT_BRANCH = "save"
DEFAULT_CHANNEL = "stable"
UPDATER_PROTOCOL_VERSION = 6
USER_AGENT = "aistudio-api-oneclick-updater/6.0"
SIGNER_SOURCE_FINGERPRINT_REL = "waa-signer/.signer_source_sha256"

# 下载与解压安全上限（防 OOM / Zip 炸弹）
MAX_DOWNLOAD_BYTES = 150 * 1024 * 1024
MAX_TEXT_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_EXTRACT_TOTAL_BYTES = 512 * 1024 * 1024
MAX_EXTRACT_SINGLE_FILE_BYTES = 150 * 1024 * 1024
MAX_EXTRACT_FILES = 10000
# 第三方镜像只用来加速：查询更新信息，以及下载「已知官方 SHA-256」的发布包（下载后必须比对一致）。
# 没有官方校验值时一律只走 GitHub 官方地址，避免镜像站被劫持或替换后把恶意代码装进来。
GITHUB_MIRRORS: tuple[str, ...] = (
    "",
    "https://ghfast.top/",
    "https://ghproxy.net/",
)

# 受管源码/资产目录：大规模重构删除或重命名文件时，若更新包内含对应目录则同步清理已废弃旧文件
# （严格避开 data/、config.yaml、.venv/、waa-signer/.deps/、web/node_modules/ 等用户数据与缓存）
MANAGED_SYNC_DIRS: tuple[str, ...] = (
    "src/aistudio_api",
    "scripts",
    "waa-signer/cmd",
    "waa-signer/internal",
    "web/src",
    "extension",
    "extension-firefox",
    "tests",
)

# Paths relative to project root that must NEVER be overwritten during update (case-insensitive)
PRESERVED_TOP_LEVEL: frozenset[str] = frozenset(
    {
        "data",
        "dumps",
        ".venv",
        ".git",
        ".pytest_cache",
        ".ruff_cache",
        "config.yaml",
        ".env",
        ".env.local",
    }
)
PRESERVED_PREFIXES: tuple[str, ...] = (
    "data/",
    "dumps/",
    ".venv/",
    ".git/",
    "web/node_modules/",
    "waa-signer/.deps/",
)

# Text extensions whose CRLF/LF differences should NOT be treated as real content changes
TEXT_FILE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".vue",
        ".json",
        ".html",
        ".htm",
        ".css",
        ".scss",
        ".toml",
        ".yaml",
        ".yml",
        ".txt",
        ".md",
        ".ps1",
        ".bat",
        ".cmd",
        ".sh",
        ".cfg",
        ".ini",
        ".env",
        ".gitignore",
        ".gitattributes",
        ".dockerignore",
        ".repomixignore",
        ".svg",
        ".xml",
    }
)
TEXT_FILE_NAMES: frozenset[str] = frozenset(
    {
        "Dockerfile",
        "LICENSE",
        "NOTICE",
        ".gitignore",
        ".gitattributes",
        ".dockerignore",
        ".repomixignore",
        ".env.example",
    }
)


def _is_text_file(path: Path) -> bool:
    return path.suffix.lower() in TEXT_FILE_EXTENSIONS or path.name in TEXT_FILE_NAMES


def _files_have_same_content(src: Path, dst: Path) -> bool:
    """Compare src and dst bytes, ignoring pure CRLF vs LF line-ending differences for text files."""
    if not dst.is_file():
        return False
    try:
        src_bytes = src.read_bytes()
        dst_bytes = dst.read_bytes()
    except OSError:
        return False
    if src_bytes == dst_bytes:
        return True
    if _is_text_file(src) and b"\x00" not in src_bytes and b"\x00" not in dst_bytes:
        return src_bytes.replace(b"\r\n", b"\n") == dst_bytes.replace(b"\r\n", b"\n")
    return False


def _extract_pyproject_dependency_spec(path: Path) -> Any:
    """Extract only dependency declarations from pyproject.toml so version/tool edits don't trigger deps_updated."""
    if not path.is_file():
        return None
    try:
        import tomllib

        data = tomllib.loads(path.read_text(encoding="utf-8", errors="replace"))
        proj = data.get("project") if isinstance(data, dict) else {}
        if not isinstance(proj, dict):
            return None
        return {
            "requires-python": proj.get("requires-python"),
            "dependencies": proj.get("dependencies"),
            "optional-dependencies": proj.get("optional-dependencies"),
        }
    except Exception:
        # 解析失败时退回按文本内容比对
        try:
            return path.read_bytes().replace(b"\r\n", b"\n")
        except OSError:
            return None


def _pyproject_deps_changed(src: Path, dst: Path) -> bool:
    if not dst.is_file():
        return True
    return _extract_pyproject_dependency_spec(
        src
    ) != _extract_pyproject_dependency_spec(dst)


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with contextlib.suppress(Exception):
                stream.reconfigure(encoding="utf-8", errors="replace")


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _data_dir(root: Path) -> Path:
    env_dir = (os.getenv("AISTUDIO_DATA_DIR") or "").strip()
    if env_dir and root.resolve() == _project_root().resolve():
        return Path(env_dir)
    return root / "data"


def _state_file(root: Path) -> Path:
    return _data_dir(root) / "update_state.json"


def _detect_repo_and_branch(
    root: Path, repo_arg: str | None = None, branch_arg: str | None = None
) -> tuple[str, str]:
    repo = (repo_arg or os.getenv("AISTUDIO_UPDATE_REPO") or "").strip()
    branch = (branch_arg or os.getenv("AISTUDIO_UPDATE_BRANCH") or "").strip()

    if not repo and (root / ".git").exists():
        try:
            url = subprocess.check_output(
                ["git", "-C", str(root), "config", "--get", "remote.origin.url"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            ).strip()
            m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", url)
            if m:
                repo = m.group(1)
        except Exception:
            pass

    if not branch and (root / ".git").exists():
        try:
            b = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            ).strip()
            if b and b != "HEAD":
                branch = b
        except Exception:
            pass

    return repo or DEFAULT_REPO, branch or DEFAULT_BRANCH


def _parse_iso_ts(value: str | None) -> float | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            dt = datetime.strptime(text, fmt).astimezone()
            return dt.timestamp()
        except Exception:
            continue
    return None


def _format_local_time(iso_str: str | None) -> str:
    ts = _parse_iso_ts(iso_str)
    if ts is None:
        return str(iso_str or "")
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def read_app_version_metadata(root: Path) -> tuple[str, str]:
    """Read semantic app version from pyproject.toml and build summary from VERSION.txt."""
    app_version = ""
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            txt = pyproject.read_text(encoding="utf-8", errors="replace")
            m = re.search(r'^\s*version\s*=\s*["\']([^"\']+)["\']', txt, re.M)
            if m:
                app_version = m.group(1).strip()
        except Exception:
            pass

    version_summary = ""
    ver_path = root / "VERSION.txt"
    if ver_path.is_file():
        try:
            txt = ver_path.read_text(encoding="utf-8", errors="replace")
            m_inc = re.search(r"(?:包含|说明|summary)\s*[:：]\s*(.+)", txt, re.I)
            if m_inc:
                version_summary = m_inc.group(1).strip()
        except Exception:
            pass

    return app_version or "0.1.0", version_summary


def _normalize_channel(value: str | None) -> str:
    raw = str(value or "").strip().lower()
    if raw in ("beta", "test", "testing", "prerelease", "pre", "测试", "测试版"):
        return "beta"
    return "stable"


def _read_version_txt_fields(root: Path) -> dict[str, str]:
    """解析 VERSION.txt 中的版本标签、通道、提交与构建时间字段。"""
    out: dict[str, str] = {}
    ver_path = root / "VERSION.txt"
    if not ver_path.is_file():
        return out
    try:
        txt = ver_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return out
    m_tag = re.search(
        r"(?:版本标签|发行标签|release_tag|tag)\s*[:：]\s*([A-Za-z0-9._\-]+)",
        txt,
        re.I,
    )
    if m_tag:
        out["release_tag"] = m_tag.group(1).strip()
    m_ch = re.search(
        r"(?:通道|渠道|channel)\s*[:：]\s*(stable|beta|test|测试版|稳定版)",
        txt,
        re.I,
    )
    if m_ch:
        out["channel"] = _normalize_channel(m_ch.group(1))
    m_sha = re.search(r"(?:提交|commit|sha)\s*[:：]\s*([0-9a-fA-F]{7,40})", txt, re.I)
    if m_sha:
        out["commit_sha"] = m_sha.group(1).strip().lower()
    m_time = re.search(
        r"(?:构建时间|更新时间|build_time)\s*[:：]\s*([0-9T:\-\s/+Z]+)", txt, re.I
    )
    if m_time:
        out["updated_at"] = m_time.group(1).strip()
    return out


def _resolve_update_channel(root: Path, channel_arg: str | None = None) -> str:
    """解析更新通道：显式参数 > 环境变量 > update_state.json > VERSION.txt > 默认 stable。"""
    if channel_arg and str(channel_arg).strip():
        return _normalize_channel(channel_arg)
    env_ch = (os.getenv("AISTUDIO_UPDATE_CHANNEL") or "").strip()
    if env_ch:
        return _normalize_channel(env_ch)
    st_path = _state_file(root)
    if st_path.is_file():
        try:
            data = json.loads(st_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("channel"):
                return _normalize_channel(str(data["channel"]))
        except Exception:
            pass
    vfields = _read_version_txt_fields(root)
    if vfields.get("channel"):
        return _normalize_channel(vfields["channel"])
    return DEFAULT_CHANNEL


def read_local_version_info(root: Path) -> dict[str, Any]:
    """Read local release tag, channel, commit SHA and build timestamp.

    Priority for Release metadata: ``data/update_state.json`` > ``VERSION.txt``.
    When both ``.git`` and ``data/update_state.json`` exist, pick whichever record is newer.
    """
    app_version, version_summary = read_app_version_metadata(root)
    vfields = _read_version_txt_fields(root)
    resolved_channel = _resolve_update_channel(root)
    info: dict[str, Any] = {
        "app_version": app_version,
        "version_summary": version_summary,
        "channel": resolved_channel,
        "release_tag": vfields.get("release_tag", ""),
        "release_prerelease": bool(
            vfields.get("channel") == "beta"
            or "beta" in vfields.get("release_tag", "").lower()
        ),
        "commit_sha": "",
        "short_sha": "",
        "updated_at": "",
        "updated_ts": None,
        "source": "unknown",
    }

    git_info: dict[str, Any] | None = None
    if (root / ".git").exists():
        try:
            sha = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            ).strip()
            dt = subprocess.check_output(
                ["git", "-C", str(root), "show", "-s", "--format=%cI", "HEAD"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            ).strip()
            if sha:
                git_info = {
                    "app_version": app_version,
                    "version_summary": version_summary,
                    "channel": resolved_channel,
                    "release_tag": vfields.get("release_tag", ""),
                    "release_prerelease": info["release_prerelease"],
                    "commit_sha": sha.lower(),
                    "short_sha": sha[:7].lower(),
                    "updated_at": _format_local_time(dt),
                    "updated_ts": _parse_iso_ts(dt),
                    "source": "git",
                }
        except Exception:
            pass

    state_info: dict[str, Any] | None = None
    state_effective_ts: float | None = None
    st_path = _state_file(root)
    if st_path.is_file():
        try:
            data = json.loads(st_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and (
                data.get("release_tag") or data.get("commit_sha")
            ):
                sha = str(data.get("commit_sha") or "").strip().lower()
                rel_tag = str(data.get("release_tag") or "").strip()
                commit_ts = _parse_iso_ts(
                    str(
                        data.get("release_updated_at")
                        or data.get("release_published_at")
                        or data.get("commit_date")
                        or ""
                    )
                )
                applied_ts = _parse_iso_ts(str(data.get("applied_at") or ""))
                ts_candidates = [t for t in (commit_ts, applied_ts) if t is not None]
                state_effective_ts = max(ts_candidates) if ts_candidates else None
                state_info = {
                    "app_version": app_version,
                    "version_summary": version_summary,
                    "channel": _normalize_channel(
                        str(data.get("channel") or resolved_channel)
                    ),
                    "release_tag": rel_tag or vfields.get("release_tag", ""),
                    "release_asset_id": str(data.get("release_asset_id") or "").strip(),
                    "release_prerelease": bool(
                        data.get("release_prerelease")
                        if data.get("release_prerelease") is not None
                        else ("beta" in (rel_tag or "").lower())
                    ),
                    "commit_sha": sha,
                    "short_sha": rel_tag or (sha[:7] if sha else ""),
                    "updated_at": str(
                        data.get("commit_date_local") or data.get("applied_at") or ""
                    ),
                    "updated_ts": commit_ts or applied_ts,
                    "source": "update_state",
                }
        except Exception:
            pass

    if git_info is not None and state_info is not None:
        git_ts = git_info.get("updated_ts")
        if state_info.get("release_tag") or (
            state_effective_ts is not None
            and (git_ts is None or state_effective_ts >= float(git_ts))
        ):
            return state_info
        return git_info
    if state_info is not None:
        return state_info
    if git_info is not None:
        return git_info

    # 3. VERSION.txt metadata (for freshly unpacked one-click packages)
    if vfields:
        if vfields.get("release_tag"):
            info["release_tag"] = vfields["release_tag"]
            info["short_sha"] = vfields["release_tag"]
            info["source"] = "version_txt"
        if vfields.get("commit_sha"):
            sha = vfields["commit_sha"]
            info["commit_sha"] = sha
            if not info["short_sha"]:
                info["short_sha"] = sha[:7]
            info["source"] = "version_txt"
        if vfields.get("updated_at"):
            raw_t = vfields["updated_at"]
            info["updated_at"] = raw_t
            info["updated_ts"] = _parse_iso_ts(raw_t)
            if info["source"] == "unknown":
                info["source"] = "version_txt"

    # Fallback: latest mtime of src/aistudio_api/*.py (useful if VERSION.txt wasn't bumped)
    src_dir = root / "src" / "aistudio_api"
    if src_dir.is_dir():
        try:
            latest_mtime = max(
                (p.stat().st_mtime for p in src_dir.rglob("*.py")),
                default=0.0,
            )
            if latest_mtime > 0 and (
                info["updated_ts"] is None or latest_mtime > float(info["updated_ts"])
            ):
                info["updated_ts"] = latest_mtime
                info["updated_at"] = (
                    datetime.fromtimestamp(latest_mtime)
                    .astimezone()
                    .strftime("%Y-%m-%d %H:%M:%S")
                )
                if info["source"] == "unknown":
                    info["source"] = "file_mtime"
        except Exception:
            pass

    return info


def _normalized_host_port(parsed: urllib.parse.ParseResult) -> tuple[str, int]:
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80
    return host, port


class _SafeHTTPRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止 HTTPS->HTTP 协议降级与非 HTTP(S) 跳转，并在跨主机重定向时剥离敏感认证头。"""

    _SENSITIVE_HEADERS: frozenset[str] = frozenset(
        {"authorization", "cookie", "proxy-authorization"}
    )

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        orig_url = req.full_url
        resolved_url = urllib.parse.urljoin(orig_url, newurl)
        orig_parsed = urllib.parse.urlparse(orig_url)
        new_parsed = urllib.parse.urlparse(resolved_url)
        orig_scheme = orig_parsed.scheme.lower()
        new_scheme = new_parsed.scheme.lower()

        if new_scheme not in ("http", "https"):
            raise urllib.error.HTTPError(
                resolved_url,
                code,
                f"Refused redirect to unsupported scheme: {new_scheme!r}",
                headers,
                fp,
            )
        if orig_scheme == "https" and new_scheme != "https":
            raise urllib.error.HTTPError(
                resolved_url,
                code,
                "Refused insecure HTTPS-to-HTTP redirect",
                headers,
                fp,
            )

        new_req = super().redirect_request(req, fp, code, msg, headers, resolved_url)
        if new_req is None:
            return None

        if _normalized_host_port(orig_parsed) != _normalized_host_port(new_parsed):
            for hdr_dict in (new_req.headers, new_req.unredirected_hdrs):
                for hdr_name in list(hdr_dict.keys()):
                    if hdr_name.lower() in self._SENSITIVE_HEADERS:
                        del hdr_dict[hdr_name]
        return new_req


def _build_opener(proxy_url: str | None = None) -> urllib.request.OpenerDirector:
    resolved_proxy = (
        proxy_url
        if proxy_url is not None
        else (
            os.getenv("AISTUDIO_PROXY")
            or os.getenv("HTTPS_PROXY")
            or os.getenv("https_proxy")
            or os.getenv("HTTP_PROXY")
            or os.getenv("http_proxy")
            or ""
        )
    ).strip()
    handlers: list[urllib.request.BaseHandler] = [_SafeHTTPRedirectHandler()]
    if resolved_proxy:
        handlers.append(
            urllib.request.ProxyHandler(
                {"http": resolved_proxy, "https": resolved_proxy}
            )
        )
    return urllib.request.build_opener(*handlers)


def _read_stream_bounded(resp: Any, *, max_bytes: int, url: str) -> bytes:
    content_len_hdr = None
    if hasattr(resp, "headers") and resp.headers is not None:
        with contextlib.suppress(Exception):
            content_len_hdr = resp.headers.get("Content-Length")
    if content_len_hdr:
        with contextlib.suppress(ValueError, TypeError):
            declared = int(str(content_len_hdr).strip())
            if declared > max_bytes:
                raise RuntimeError(
                    f"响应体积 ({declared} bytes) 超过安全上限 ({max_bytes} bytes): {url}"
                )
    buf = bytearray()
    chunk_size = 64 * 1024
    while True:
        chunk = resp.read(chunk_size)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise RuntimeError(
                f"响应体积超过安全上限 ({max_bytes} bytes)，已中止下载: {url}"
            )
    return bytes(buf)


def _http_get_json(
    url: str, *, timeout: float = 8.0, proxy_url: str | None = None
) -> Any:
    opener = _build_opener(proxy_url)
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    }
    parsed = urllib.parse.urlparse(url)
    token = (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or "").strip()
    if token and (parsed.hostname or "").lower() in ("api.github.com", "github.com"):
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with opener.open(req, timeout=timeout) as resp:
        raw = _read_stream_bounded(
            resp, max_bytes=MAX_TEXT_RESPONSE_BYTES, url=url
        ).decode("utf-8", errors="replace")
        return json.loads(raw)


def _http_get_text(
    url: str, *, timeout: float = 8.0, proxy_url: str | None = None
) -> str:
    opener = _build_opener(proxy_url)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/atom+xml, application/xml, text/xml, */*",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        return _read_stream_bounded(
            resp, max_bytes=MAX_TEXT_RESPONSE_BYTES, url=url
        ).decode("utf-8", errors="replace")


def _parse_github_commits_atom(
    xml_text: str, *, limit: int = 10
) -> list[dict[str, Any]]:
    """Parse GitHub's public commits/{branch}.atom feed into GitHub API commit shape."""
    root = ET.fromstring(xml_text)
    entries: list[dict[str, Any]] = []
    for elem in root:
        if not elem.tag.endswith("entry"):
            continue
        entry_id = ""
        link_href = ""
        title_text = ""
        content_text = ""
        updated_text = ""
        for child in elem:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "id" and child.text:
                entry_id = child.text.strip()
            elif tag == "link":
                href = (child.attrib.get("href") or "").strip()
                if href:
                    link_href = href
            elif tag == "title" and child.text:
                title_text = child.text.strip()
            elif tag == "content" and child.text:
                content_text = child.text
            elif tag == "updated" and child.text:
                updated_text = child.text.strip()

        sha = ""
        for candidate in (entry_id, link_href):
            m = re.search(r"(?:Commit/|/commit/)([0-9a-fA-F]{7,40})", candidate)
            if m:
                sha = m.group(1).lower()
                break
        if not sha:
            continue

        msg = ""
        if content_text:
            cleaned = re.sub(r"<[^>]+>", "", content_text)
            msg = html.unescape(cleaned).strip()
        if not msg:
            msg = html.unescape(title_text).strip()

        entries.append(
            {
                "sha": sha,
                "commit": {
                    "message": msg,
                    "committer": {"date": updated_text},
                },
            }
        )
        if len(entries) >= limit:
            break
    return entries


def _fetch_commits_via_atom(
    repo_name: str,
    branch_name: str,
    *,
    timeout: float = 8.0,
    proxy_url: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch commit list from github.com Atom feed (no 60/hr api.github.com rate limit)."""
    raw_url = f"https://github.com/{repo_name}/commits/{branch_name}.atom"
    last_err: Exception | None = None
    for prefix in GITHUB_MIRRORS:
        target = f"{prefix}{raw_url}" if prefix else raw_url
        try:
            xml_text = (
                _http_get_text(target, timeout=timeout, proxy_url=proxy_url)
                if proxy_url is not None
                else _http_get_text(target, timeout=timeout)
            )
            parsed = _parse_github_commits_atom(xml_text, limit=10)
            if parsed:
                return parsed
        except Exception as exc:
            last_err = exc
            continue
    if last_err is not None:
        raise last_err
    raise RuntimeError("Atom 订阅源未返回有效提交记录")


def _fetch_head_via_git_ls_remote(
    repo_name: str, branch_name: str, *, timeout: float = 8.0
) -> list[dict[str, Any]]:
    """Last-resort fallback: query remote branch HEAD SHA via git ls-remote (zero API quota)."""
    git_bin = shutil.which("git")
    if not git_bin:
        return []
    url = f"https://github.com/{repo_name}.git"
    out = subprocess.check_output(
        [git_bin, "ls-remote", "--heads", url, branch_name],
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=max(3.0, timeout),
    ).strip()
    for line in out.splitlines():
        parts = line.split()
        if parts and re.fullmatch(r"[0-9a-fA-F]{40}", parts[0]):
            return [
                {
                    "sha": parts[0].lower(),
                    "commit": {
                        "message": f"上游分支 {branch_name} 最新提交（git ls-remote）",
                        "committer": {"date": ""},
                    },
                }
            ]
    return []


def _http_download_bytes(
    url: str,
    *,
    timeout: float = 60.0,
    proxy_url: str | None = None,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
) -> bytes:
    opener = _build_opener(proxy_url)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with opener.open(req, timeout=timeout) as resp:
        return _read_stream_bounded(resp, max_bytes=max_bytes, url=url)


def _normalize_sha256_digest(value: Any) -> str:
    """把 GitHub 资产的 ``sha256:<hex>`` 统一成 64 位小写十六进制；格式不对时返回空串。"""
    text = str(value or "").strip().lower()
    if text.startswith("sha256:"):
        text = text[len("sha256:") :]
    return text if re.fullmatch(r"[0-9a-f]{64}", text) else ""


def _is_official_repo_url(url: str, repo_name: str) -> bool:
    """只认本仓库在 GitHub 官方域名下的地址（更新信息可能来自第三方镜像，不能照单全收）。"""
    text = str(url or "").strip()
    if any(token in text for token in ("..", "\\", "%", "@", "#")):
        return False
    return text.lower().startswith(
        (
            f"https://github.com/{repo_name}/".lower(),
            f"https://api.github.com/repos/{repo_name}/".lower(),
            f"https://codeload.github.com/{repo_name}/".lower(),
        )
    )


def _is_safe_tag_name(tag_name: str) -> bool:
    return bool(re.fullmatch(r"[\w][\w.+\-]*", tag_name)) and ".." not in tag_name


def _is_prerelease_tag(tag_name: str, title: str = "") -> bool:
    combined = f"{tag_name} {title}".lower()
    return any(
        token in combined
        for token in (
            "-beta",
            ".beta",
            "beta",
            "-alpha",
            "-rc",
            "测试版",
            "preview",
            "canary",
        )
    )


def _normalize_release_record(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or raw.get("draft"):
        return None
    tag_name = str(raw.get("tag_name") or "").strip()
    if not tag_name:
        return None
    name = str(raw.get("name") or tag_name).strip()
    body = str(raw.get("body") or "").strip()
    prerelease = bool(raw.get("prerelease"))
    published_at = str(raw.get("published_at") or raw.get("created_at") or "").strip()
    published_ts = _parse_iso_ts(published_at) or 0.0
    effective_at = published_at
    effective_ts = published_ts
    html_url = str(raw.get("html_url") or "").strip()
    zipball_url = str(raw.get("zipball_url") or "").strip()
    assets: list[dict[str, Any]] = []
    for asset in raw.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        a_name = str(asset.get("name") or "").strip()
        a_url = str(asset.get("browser_download_url") or "").strip()
        a_upd = str(asset.get("updated_at") or asset.get("created_at") or "").strip()
        a_upd_ts = _parse_iso_ts(a_upd) or 0.0
        if a_name.lower().endswith(".zip") and a_upd_ts > effective_ts:
            effective_ts = a_upd_ts
            effective_at = a_upd
        if a_name and a_url:
            assets.append(
                {
                    "id": str(asset.get("id") or "").strip(),
                    "name": a_name,
                    "label": str(asset.get("label") or "").strip(),
                    "size": int(asset.get("size") or 0),
                    "updated_at": a_upd,
                    "browser_download_url": a_url,
                    "digest": _normalize_sha256_digest(asset.get("digest")),
                }
            )
    return {
        "tag_name": tag_name,
        "name": name,
        "body": body,
        "prerelease": prerelease,
        "published_at": effective_at,
        "published_ts": effective_ts,
        "published_local": _format_local_time(effective_at),
        "html_url": html_url,
        "zipball_url": zipball_url,
        "assets": assets,
    }


def _parse_github_releases_atom(xml_text: str, repo_name: str) -> list[dict[str, Any]]:
    """Parse github.com/{repo}/releases.atom feed (zero GitHub API quota)."""
    root = ET.fromstring(xml_text)
    releases: list[dict[str, Any]] = []
    for elem in root:
        if not elem.tag.endswith("entry"):
            continue
        entry_id = ""
        link_href = ""
        title_text = ""
        content_text = ""
        updated_text = ""
        for child in elem:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "id" and child.text:
                entry_id = child.text.strip()
            elif tag == "link":
                href = (child.attrib.get("href") or "").strip()
                if href:
                    link_href = href
            elif tag == "title" and child.text:
                title_text = child.text.strip()
            elif tag == "content" and child.text:
                content_text = child.text
            elif tag == "updated" and child.text:
                updated_text = child.text.strip()

        tag_name = ""
        m = re.search(r"/releases/tag/([^/?#]+)", link_href)
        if m:
            tag_name = m.group(1).strip()
        if not tag_name and ":Repository/" in entry_id:
            tag_name = entry_id.rsplit("/", 1)[-1].strip()
        if not tag_name:
            continue

        body = ""
        if content_text:
            cleaned = re.sub(r"<br\s*/?>", "\n", content_text, flags=re.I)
            cleaned = re.sub(r"</p>|</li>|</h[1-6]>", "\n", cleaned, flags=re.I)
            cleaned = re.sub(r"<[^>]+>", "", cleaned)
            body = re.sub(r"\n{3,}", "\n\n", html.unescape(cleaned)).strip()
        title = html.unescape(title_text).strip() or tag_name
        prerelease = _is_prerelease_tag(tag_name, title)
        html_url = (
            link_href
            if link_href.startswith("http")
            else f"https://github.com/{repo_name}/releases/tag/{tag_name}"
        )
        releases.append(
            {
                "tag_name": tag_name,
                "name": title,
                "body": body,
                "prerelease": prerelease,
                "published_at": updated_text,
                "published_ts": _parse_iso_ts(updated_text) or 0.0,
                "published_local": _format_local_time(updated_text),
                "html_url": html_url,
                "zipball_url": f"https://github.com/{repo_name}/archive/refs/tags/{tag_name}.zip",
                "assets": [],
            }
        )
    return releases


def _fetch_github_releases(
    repo_name: str,
    *,
    timeout: float = 8.0,
    proxy_url: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Fetch published GitHub Releases (GitHub API first, Atom feed fallback with mirror support)."""
    last_err: Exception | None = None
    try:
        api_url = f"https://api.github.com/repos/{repo_name}/releases?per_page=15"
        raw_list = (
            _http_get_json(api_url, timeout=timeout, proxy_url=proxy_url)
            if proxy_url is not None
            else _http_get_json(api_url, timeout=timeout)
        )
        if isinstance(raw_list, list):
            normalized = [
                r
                for item in raw_list
                if (r := _normalize_release_record(item)) is not None
            ]
            if normalized:
                return normalized, "api"
    except Exception as exc:
        last_err = exc

    raw_atom_url = f"https://github.com/{repo_name}/releases.atom"
    for prefix in GITHUB_MIRRORS:
        target = f"{prefix}{raw_atom_url}" if prefix else raw_atom_url
        try:
            xml_text = (
                _http_get_text(target, timeout=timeout, proxy_url=proxy_url)
                if proxy_url is not None
                else _http_get_text(target, timeout=timeout)
            )
            parsed = _parse_github_releases_atom(xml_text, repo_name)
            if parsed:
                return parsed, ("atom_mirror" if prefix else "atom")
        except Exception as exc:
            last_err = exc
            continue

    if last_err is not None:
        raise last_err
    return [], "empty"


def _select_release_zip_asset(
    release: dict[str, Any],
) -> tuple[str, str, int]:
    """Pick the best .zip asset attached to a GitHub Release."""
    assets = release.get("assets") or []
    zip_assets = [
        a
        for a in assets
        if isinstance(a, dict)
        and str(a.get("name") or "").lower().endswith(".zip")
        and str(a.get("browser_download_url") or "").startswith("http")
    ]
    if not zip_assets:
        return "", "", 0
    is_pre = bool(release.get("prerelease"))
    preferred_tokens = ("beta", "test", "测试") if is_pre else ("stable", "稳定")
    for asset in zip_assets:
        hay = f"{asset.get('name', '')} {asset.get('label', '')}".lower()
        if any(tok in hay for tok in preferred_tokens):
            return (
                str(asset["browser_download_url"]),
                str(asset.get("label") or asset["name"]),
                int(asset.get("size") or 0),
            )
    first = zip_assets[0]
    return (
        str(first["browser_download_url"]),
        str(first.get("label") or first["name"]),
        int(first.get("size") or 0),
    )


def select_release_for_channel(
    releases: list[dict[str, Any]], channel: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """按通道规则挑选目标 Release：

    - stable 通道：始终只选最新正式版（prerelease == False）。
    - beta 通道：按发布时间选最新（如果最新稳定版比最新测试版更新，说明测试版已转正，
      自动跟随该最新稳定版；当后续又有新的测试版发布时，再自动跟进最新测试版）。
    返回 (target_release, latest_stable, latest_beta)。
    """
    ordered = sorted(
        enumerate(releases),
        key=lambda pair: (float(pair[1].get("published_ts") or 0.0), -pair[0]),
        reverse=True,
    )
    sorted_releases = [item for _, item in ordered]
    latest_stable = next((r for r in sorted_releases if not r.get("prerelease")), None)
    latest_beta = next((r for r in sorted_releases if r.get("prerelease")), None)
    norm_channel = _normalize_channel(channel)
    if norm_channel == "stable":
        target = latest_stable
    else:
        # beta 通道取全局最新（谁发布时间更新选谁；无更新测试版时自动归位最新稳定版）
        target = sorted_releases[0] if sorted_releases else None
    return target, latest_stable, latest_beta


def _scrape_release_zip_assets(
    repo_name: str,
    tag_name: str,
    *,
    timeout: float = 10.0,
    proxy_url: str | None = None,
) -> list[tuple[str, str]]:
    """走 Atom 兜底拿不到 API 资产列表时，从 GitHub 官方页面解析 .zip 直链与其 SHA-256。

    校验值的作用就是防镜像篡改，所以这里只访问官方域名，不走镜像。
    """
    raw_url = f"https://github.com/{repo_name}/releases/expanded_assets/{tag_name}"
    try:
        page = (
            _http_get_text(raw_url, timeout=timeout, proxy_url=proxy_url)
            if proxy_url is not None
            else _http_get_text(raw_url, timeout=timeout)
        )
    except Exception:
        return []
    links = list(
        re.finditer(r'href="(/[^"]+/releases/download/[^"]+\.zip)"', page, flags=re.I)
    )
    assets: list[tuple[str, str]] = []
    for index, match in enumerate(links):
        url = f"https://github.com{match.group(1)}"
        if any(url == known for known, _ in assets):
            continue
        end = links[index + 1].start() if index + 1 < len(links) else len(page)
        digest = re.search(r"sha256:[0-9a-fA-F]{64}", page[match.end() : end])
        assets.append(
            (url, _normalize_sha256_digest(digest.group(0)) if digest else "")
        )
    return assets


def _download_release_archive(
    repo_name: str,
    remote: dict[str, Any],
    *,
    timeout: float = 120.0,
    proxy_url: str | None = None,
) -> bytes:
    """下载指定 Release 的 ZIP 更新包，并强制核对 GitHub 官方公布的 SHA-256（Fail-Closed）。

    严禁静默降级至无 SHA-256 摘要的 archive/refs/tags/*.zip 或 zipball_url。
    """
    tag_name = str(remote.get("tag_name") or "").strip()
    if tag_name and not _is_safe_tag_name(tag_name):
        raise RuntimeError(f"Release 标签名格式异常，已中止更新: {tag_name[:80]!r}")

    verified_candidates: dict[str, str] = {}

    asset_url = str(remote.get("asset_url") or "").strip()
    if asset_url:
        if not _is_official_repo_url(asset_url, repo_name):
            raise RuntimeError("更新包地址不属于上游仓库，已中止更新")
        digest = _normalize_sha256_digest(remote.get("asset_digest"))
        if digest:
            verified_candidates[asset_url] = digest

    if tag_name and not verified_candidates:
        for url, digest in _scrape_release_zip_assets(
            repo_name, tag_name, timeout=10.0, proxy_url=proxy_url
        ):
            if (
                digest
                and _is_official_repo_url(url, repo_name)
                and (not asset_url or url == asset_url)
            ):
                verified_candidates[url] = digest

    if not verified_candidates:
        raise RuntimeError(
            "无法获取 GitHub 官方 SHA-256 摘要，已拒绝未经完整性校验的更新包"
            "（无法直连 GitHub 时请先开启代理再试）"
        )

    errors: list[str] = []
    sha_mismatch_errors: list[str] = []
    for base_url, digest in verified_candidates.items():
        if not digest:
            continue
        for mirror in GITHUB_MIRRORS:
            url = f"{mirror}{base_url}"
            try:
                data = (
                    _http_download_bytes(url, timeout=timeout, proxy_url=proxy_url)
                    if proxy_url is not None
                    else _http_download_bytes(url, timeout=timeout)
                )
                if not data or data[:2] != b"PK":
                    errors.append(f"{url}: 响应不是有效的 ZIP 包")
                    continue
                if hashlib.sha256(data).hexdigest() != digest:
                    msg = f"{url}: 文件与 GitHub 官方 SHA-256 不一致，已丢弃"
                    errors.append(msg)
                    sha_mismatch_errors.append(msg)
                    continue
                return data
            except Exception as exc:
                errors.append(f"{url}: {exc}")

    if sha_mismatch_errors:
        raise RuntimeError(
            "Release 更新包 SHA-256 完整性校验失败，已中止更新: "
            + " | ".join(sha_mismatch_errors[:3])
        )
    raise RuntimeError(
        "下载 Release 更新包失败（无法直连 GitHub 时请先开启代理再试）: "
        + " | ".join(errors[:3])
    )


def _parse_release_version_tuple(tag: str) -> tuple[int, ...] | None:
    """从 Release 标签（如 v2026.12.28-stable / v2026.12.24.4-beta）提取主版本号元组。"""
    m = re.match(r"^\s*v?(\d+(?:\.\d+)*)", str(tag or "").strip(), re.I)
    if not m:
        return None
    parts = [int(seg) for seg in m.group(1).split(".")]
    return tuple(parts) if parts else None


def _compare_version_tuples(left: tuple[int, ...], right: tuple[int, ...]) -> int:
    max_len = max(len(left), len(right))
    a = left + (0,) * (max_len - len(left))
    b = right + (0,) * (max_len - len(right))
    if a < b:
        return -1
    if a > b:
        return 1
    return 0


def _is_release_downgrade(
    local: dict[str, Any],
    target_tag: str,
    target_ts: float,
    *,
    feed_source: str,
    is_channel_switch: bool,
) -> bool:
    """校验目标 Release 是否构成降级回滚（非显式切换通道时拒绝回滚至更旧版本）。"""
    if is_channel_switch:
        return False
    local_tag = str(local.get("release_tag") or "").strip()
    if not local_tag or local_tag.lower() == target_tag.lower():
        return False

    local_ts = local.get("updated_ts")
    local_ts_f = float(local_ts) if isinstance(local_ts, (int, float)) else None
    local_ver = _parse_release_version_tuple(local_tag)
    target_ver = _parse_release_version_tuple(target_tag)

    if local_ver is not None and target_ver is not None:
        cmp = _compare_version_tuples(target_ver, local_ver)
        if cmp < 0:
            return True
        if (
            cmp == 0
            and local_ts_f is not None
            and target_ts > 0
            and target_ts < (local_ts_f - 60.0)
        ):
            return True
        return bool(
            feed_source in ("atom", "atom_mirror")
            and local_ts_f is not None
            and target_ts > 0
            and target_ts < (local_ts_f - 86400.0)
        )

    if local_ts_f is not None:
        if target_ts > 0 and target_ts < (local_ts_f - 60.0):
            return True
        if feed_source in ("atom", "atom_mirror") and target_ts <= 0:
            return True
    return False


def _summarize_release_channel_item(
    rel: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not rel:
        return None
    asset_url, asset_name, asset_size = _select_release_zip_asset(rel)
    return {
        "tag_name": rel.get("tag_name") or "",
        "name": rel.get("name") or rel.get("tag_name") or "",
        "prerelease": bool(rel.get("prerelease")),
        "published_at": rel.get("published_at") or "",
        "published_local": rel.get("published_local") or "",
        "html_url": rel.get("html_url") or "",
        "asset_name": asset_name,
        "asset_size": asset_size,
        "asset_url": asset_url,
    }


def _check_release_update(
    *,
    repo_name: str,
    branch_name: str,
    channel: str,
    local: dict[str, Any],
    timeout: float,
    proxy_url: str | None,
    releases_override: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """从 GitHub Releases 检查更新；若仓库尚无 Release 则返回 None 交由分支模式兜底。"""
    app_version = str(local.get("app_version") or "0.1.0")
    version_summary = str(local.get("version_summary") or "")
    releases_url = f"https://github.com/{repo_name}/releases"

    feed_source = "api"
    if releases_override is not None:
        releases = [
            r
            for item in releases_override
            if (r := _normalize_release_record(item)) is not None
        ]
    else:
        releases, feed_source = _fetch_github_releases(
            repo_name, timeout=timeout, proxy_url=proxy_url
        )

    if not releases:
        return None

    target, latest_stable, latest_beta = select_release_for_channel(releases, channel)
    if target is None:
        return {
            "ok": False,
            "source": "release",
            "channel": channel,
            "has_update": False,
            "app_version": app_version,
            "version_summary": version_summary,
            "repo": repo_name,
            "branch": branch_name,
            "repo_url": releases_url,
            "local": local,
            "available_channels": {
                "stable": _summarize_release_channel_item(latest_stable),
                "beta": _summarize_release_channel_item(latest_beta),
            },
            "error": f"上游仓库暂无可用的 {'稳定版' if channel == 'stable' else '测试版'} Release",
        }

    target_tag = str(target.get("tag_name") or "")
    target_title = str(target.get("name") or target_tag)
    target_body = str(target.get("body") or "").strip()
    target_is_pre = bool(target.get("prerelease"))
    target_date_iso = str(target.get("published_at") or "")
    target_date_local = str(
        target.get("published_local") or _format_local_time(target_date_iso)
    )
    target_ts = float(
        target.get("published_ts") or _parse_iso_ts(target_date_iso) or 0.0
    )
    asset_url, asset_name, asset_size = _select_release_zip_asset(target)
    asset_id = ""
    asset_digest = ""
    for a in target.get("assets") or []:
        if (
            isinstance(a, dict)
            and str(a.get("browser_download_url") or "") == asset_url
        ):
            asset_id = str(a.get("id") or "").strip()
            asset_digest = str(a.get("digest") or "")
            break
    target_html_url = str(target.get("html_url") or f"{releases_url}/tag/{target_tag}")

    local_tag = str(local.get("release_tag") or "").strip()
    local_asset_id = str(local.get("release_asset_id") or "").strip()
    local_ts = local.get("updated_ts")
    effective_channel_label = "测试版" if target_is_pre else "稳定版"
    local_is_pre = bool(local.get("release_prerelease")) or (
        "beta" in local_tag.lower() if local_tag else local.get("channel") == "beta"
    )
    local_release_type = "beta" if local_is_pre else "stable"
    effective_release_type = "beta" if target_is_pre else "stable"
    is_channel_switch = bool(local_tag) and (
        local_release_type != effective_release_type
    )
    switch_direction = (
        ("to_beta" if effective_release_type == "beta" else "to_stable")
        if is_channel_switch
        else ""
    )
    downgrade_blocked = _is_release_downgrade(
        local,
        target_tag,
        target_ts,
        feed_source=feed_source,
        is_channel_switch=is_channel_switch,
    )
    if downgrade_blocked:
        has_update = False
    elif local_tag:
        if local_tag.lower() != target_tag.lower():
            has_update = True
        elif asset_id and local_asset_id and asset_id != local_asset_id:
            # 同名 Release 重新上传了新版压缩包（asset_id 变化）
            has_update = True
        elif (
            isinstance(local_ts, (int, float))
            and target_ts > 0
            and (target_ts - float(local_ts)) > 60.0
        ):
            # 同名 Release 的更新时间/资产上传时间晚于本地安装时间超过 60 秒
            has_update = True
        else:
            has_update = False
    else:
        # 旧版（无 release_tag 记录）默认提示可升级到最新 Release
        has_update = True
        if (
            isinstance(local_ts, (int, float))
            and target_ts > 0
            and (float(local_ts) - target_ts) > 86400
        ):
            has_update = False

    def _release_to_entry(rel: dict[str, Any]) -> dict[str, str]:
        tag = str(rel.get("tag_name") or "")
        title = str(rel.get("name") or tag).strip()
        body = str(rel.get("body") or "").strip()
        badge = "[测试版] " if rel.get("prerelease") else "[稳定版] "
        msg = f"{badge}{title}"
        if body:
            msg = f"{msg}\n{body}"
        return {
            "sha": tag,
            "date": str(
                rel.get("published_local")
                or _format_local_time(str(rel.get("published_at") or ""))
            ),
            "message": msg,
        }

    # 按当前通道组织更新记录：永远将当前目标 Release 排在最顶部，稳定版通道只展示稳定版历史
    sorted_all = sorted(
        releases,
        key=lambda r: float(r.get("published_ts") or 0.0),
        reverse=True,
    )
    if channel == "stable":
        ordered_for_display = [r for r in sorted_all if not r.get("prerelease")]
    else:
        ordered_for_display = [target] + [
            r for r in sorted_all if str(r.get("tag_name") or "") != target_tag
        ]
    recent_entries = [_release_to_entry(r) for r in ordered_for_display[:8]]
    pending_entries = [_release_to_entry(target)] if has_update else recent_entries[:5]

    return {
        "ok": True,
        "source": "release",
        "feed_source": feed_source,
        "downgrade_blocked": downgrade_blocked,
        "channel": channel,
        "local_release_type": local_release_type,
        "effective_release_type": effective_release_type,
        "effective_release_label": effective_channel_label,
        "is_channel_switch": is_channel_switch,
        "switch_direction": switch_direction,
        "has_update": has_update,
        "app_version": app_version,
        "version_summary": version_summary,
        "repo": repo_name,
        "branch": branch_name,
        "repo_url": target_html_url,
        "local": local,
        "remote": {
            "tag_name": target_tag,
            "name": target_title,
            "body": target_body,
            "prerelease": target_is_pre,
            "commit_sha": target_tag,
            "short_sha": target_tag,
            "date_iso": target_date_iso,
            "date_local": target_date_local,
            "message": f"{target_title}\n{target_body}".strip()
            if target_body
            else target_title,
            "asset_id": asset_id,
            "asset_name": asset_name,
            "asset_size": asset_size,
            "asset_url": asset_url,
            "asset_digest": asset_digest,
            "zipball_url": str(target.get("zipball_url") or ""),
            "html_url": target_html_url,
        },
        "available_channels": {
            "stable": _summarize_release_channel_item(latest_stable),
            "beta": _summarize_release_channel_item(latest_beta),
        },
        "commits": pending_entries,
        "recent_commits": recent_entries,
        "changed_files": [],
    }


def check_upstream_update(
    root: Path,
    *,
    repo: str | None = None,
    branch: str | None = None,
    channel: str | None = None,
    timeout: float = 6.0,
    include_files: bool = True,
    proxy_url: str | None = None,
    releases_override: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Check upstream GitHub Releases (stable / beta dual-channel) with branch commit fallback."""
    repo_name, branch_name = _detect_repo_and_branch(root, repo, branch)
    resolved_channel = _resolve_update_channel(root, channel)
    local = read_local_version_info(root)
    app_version = str(local.get("app_version") or "0.1.0")
    version_summary = str(local.get("version_summary") or "")
    repo_url = f"https://github.com/{repo_name}/releases"

    # 优先从 GitHub Releases 检查更新（支持稳定版/测试版双通道）
    release_err: Exception | None = None
    try:
        rel_res = _check_release_update(
            repo_name=repo_name,
            branch_name=branch_name,
            channel=resolved_channel,
            local=local,
            timeout=timeout,
            proxy_url=proxy_url,
            releases_override=releases_override,
        )
        if rel_res is not None:
            rel_res.update(_get_docker_update_status(root))
            return rel_res
    except Exception as exc:
        release_err = exc

    # 若仓库尚无任何 Release（或 Release 接口全部失败），回退到分支 commit 检查
    repo_url = f"https://github.com/{repo_name}/commits/{branch_name}"
    api_ok = False
    commits_raw: Any = None
    last_err: Exception | None = release_err
    try:
        commits_url = f"https://api.github.com/repos/{repo_name}/commits?sha={branch_name}&per_page=10"
        commits_raw = (
            _http_get_json(commits_url, timeout=timeout, proxy_url=proxy_url)
            if proxy_url is not None
            else _http_get_json(commits_url, timeout=timeout)
        )
        api_ok = isinstance(commits_raw, list) and bool(commits_raw)
    except Exception as exc:
        last_err = exc

    # GitHub API 触发 403 rate limit 或网络失败时，自动切换至无 API 限额的 Atom 订阅源（含镜像兜底）
    if not api_ok:
        try:
            commits_raw = (
                _fetch_commits_via_atom(
                    repo_name, branch_name, timeout=timeout, proxy_url=proxy_url
                )
                if proxy_url is not None
                else _fetch_commits_via_atom(repo_name, branch_name, timeout=timeout)
            )
        except Exception as atom_exc:
            try:
                commits_raw = _fetch_head_via_git_ls_remote(
                    repo_name, branch_name, timeout=timeout
                )
            except Exception:
                commits_raw = None
            if not commits_raw:
                detail = str(last_err or atom_exc)
                return {
                    "ok": False,
                    "has_update": False,
                    "app_version": app_version,
                    "version_summary": version_summary,
                    "repo": repo_name,
                    "branch": branch_name,
                    "repo_url": repo_url,
                    "local": local,
                    "error": f"无法连接上游仓库 ({repo_name}): {detail}",
                }

    if not isinstance(commits_raw, list) or not commits_raw:
        return {
            "ok": False,
            "has_update": False,
            "app_version": app_version,
            "version_summary": version_summary,
            "repo": repo_name,
            "branch": branch_name,
            "repo_url": repo_url,
            "local": local,
            "error": "上游仓库未返回有效提交记录",
        }

    latest = commits_raw[0]
    remote_sha = str(latest.get("sha") or "")
    remote_commit = (
        latest.get("commit") if isinstance(latest.get("commit"), dict) else {}
    )
    remote_committer = (
        remote_commit.get("committer")
        if isinstance(remote_commit.get("committer"), dict)
        else {}
    )
    remote_date_iso = str(remote_committer.get("date") or "")
    remote_ts = _parse_iso_ts(remote_date_iso)
    remote_msg_full = str(remote_commit.get("message") or "").strip()

    local_sha = str(local.get("commit_sha") or "").strip().lower()
    local_ts = local.get("updated_ts")

    has_update = False
    pending_commits: list[dict[str, str]] = []

    if local_sha:
        matched_idx: int | None = None
        for idx, item in enumerate(commits_raw):
            c_sha = str(item.get("sha") or "").strip().lower()
            if not c_sha:
                continue
            if (
                c_sha == local_sha
                or c_sha.startswith(local_sha)
                or local_sha.startswith(c_sha[:7])
            ):
                matched_idx = idx
                break
        if matched_idx == 0:
            has_update = False
        else:
            has_update = True
            slice_items = (
                commits_raw[:matched_idx]
                if matched_idx is not None
                else commits_raw[:5]
            )
            for item in slice_items:
                c_obj = item.get("commit") or {}
                c_dt = (c_obj.get("committer") or {}).get("date") or ""
                pending_commits.append(
                    {
                        "sha": str(item.get("sha") or "")[:7],
                        "date": _format_local_time(c_dt),
                        "message": str(c_obj.get("message") or "").strip(),
                    }
                )
    else:
        # Without a recorded SHA, compare remote commit timestamp vs local build/code mtime
        # (allow 180s grace so freshly synced local copies don't false-trigger).
        if remote_ts is not None and isinstance(local_ts, (int, float)):
            has_update = (remote_ts - float(local_ts)) > 180.0
        else:
            has_update = True
        for item in commits_raw[:5]:
            c_obj = item.get("commit") or {}
            c_dt = (c_obj.get("committer") or {}).get("date") or ""
            c_ts = _parse_iso_ts(c_dt)
            if (
                has_update
                and isinstance(local_ts, (int, float))
                and c_ts is not None
                and c_ts <= float(local_ts) + 180.0
            ):
                break
            pending_commits.append(
                {
                    "sha": str(item.get("sha") or "")[:7],
                    "date": _format_local_time(c_dt),
                    "message": str(c_obj.get("message") or "").strip(),
                }
            )
        if not pending_commits:
            pending_commits.append(
                {
                    "sha": remote_sha[:7],
                    "date": _format_local_time(remote_date_iso),
                    "message": remote_msg_full,
                }
            )

    changed_files: list[dict[str, str]] = []
    if include_files and api_ok and remote_sha:
        try:
            if local_sha and has_update:
                cmp_url = f"https://api.github.com/repos/{repo_name}/compare/{local_sha}...{remote_sha}"
                cmp_data = (
                    _http_get_json(cmp_url, timeout=timeout, proxy_url=proxy_url)
                    if proxy_url is not None
                    else _http_get_json(cmp_url, timeout=timeout)
                )
                raw_files = cmp_data.get("files") if isinstance(cmp_data, dict) else []
            else:
                det_url = (
                    f"https://api.github.com/repos/{repo_name}/commits/{remote_sha}"
                )
                detail = (
                    _http_get_json(det_url, timeout=timeout, proxy_url=proxy_url)
                    if proxy_url is not None
                    else _http_get_json(det_url, timeout=timeout)
                )
                raw_files = detail.get("files") if isinstance(detail, dict) else []
            if isinstance(raw_files, list):
                for f in raw_files[:30]:
                    if isinstance(f, dict) and f.get("filename"):
                        changed_files.append(
                            {
                                "status": str(f.get("status") or "modified"),
                                "filename": str(f.get("filename")),
                            }
                        )
        except Exception:
            pass

    recent_commits: list[dict[str, str]] = []
    for item in commits_raw[:8]:
        c_obj = item.get("commit") if isinstance(item.get("commit"), dict) else {}
        c_committer = (
            c_obj.get("committer") if isinstance(c_obj.get("committer"), dict) else {}
        )
        c_dt = str(c_committer.get("date") or "")
        c_sha = str(item.get("sha") or "")
        if c_sha:
            recent_commits.append(
                {
                    "sha": c_sha[:7],
                    "date": _format_local_time(c_dt),
                    "message": str(c_obj.get("message") or "").strip(),
                }
            )

    docker_meta = _get_docker_update_status(root)
    return {
        "ok": True,
        "has_update": has_update,
        "app_version": app_version,
        "version_summary": version_summary,
        "repo": repo_name,
        "branch": branch_name,
        "repo_url": repo_url,
        "local": local,
        "remote": {
            "commit_sha": remote_sha,
            "short_sha": remote_sha[:7],
            "date_iso": remote_date_iso,
            "date_local": _format_local_time(remote_date_iso),
            "message": remote_msg_full,
        },
        "commits": pending_commits,
        "recent_commits": recent_commits,
        "changed_files": changed_files,
        **docker_meta,
    }


def _collect_dynamic_preserved_paths(
    root: Path,
) -> tuple[frozenset[str], tuple[str, ...]]:
    """根据环境变量收集位于项目根目录内的自定义配置/数据保护路径（大小写不敏感）。"""
    exact: set[str] = set()
    prefixes: list[str] = []
    try:
        root_resolved = root.resolve()
    except OSError:
        return frozenset(), ()

    file_env_vars = (
        "AISTUDIO_CONFIG_FILE",
        "AISTUDIO_STATS_FILE",
        "AISTUDIO_ROTATOR_STATE_FILE",
    )
    dir_env_vars = (
        "AISTUDIO_DATA_DIR",
        "AISTUDIO_ACCOUNTS_DIR",
    )
    for var in file_env_vars:
        raw = (os.getenv(var) or "").strip()
        if not raw:
            continue
        cand = Path(raw)
        if not cand.is_absolute():
            cand = root_resolved / cand
        with contextlib.suppress(OSError, ValueError):
            rel = (
                cand.resolve()
                .relative_to(root_resolved)
                .as_posix()
                .casefold()
                .strip("/")
            )
            if rel:
                exact.add(rel)

    for var in dir_env_vars:
        raw = (os.getenv(var) or "").strip()
        if not raw:
            continue
        cand = Path(raw)
        if not cand.is_absolute():
            cand = root_resolved / cand
        with contextlib.suppress(OSError, ValueError):
            rel = (
                cand.resolve()
                .relative_to(root_resolved)
                .as_posix()
                .casefold()
                .strip("/")
            )
            if rel:
                exact.add(rel)
                prefixes.append(f"{rel}/")

    return frozenset(exact), tuple(prefixes)


def _should_preserve(
    rel_posix: str,
    *,
    extra_exact: frozenset[str] = frozenset(),
    extra_prefixes: tuple[str, ...] = (),
) -> bool:
    norm = rel_posix.replace("\\", "/").lstrip("/").casefold()
    if not norm:
        return True
    top = norm.split("/", 1)[0]
    if top in PRESERVED_TOP_LEVEL:
        return True
    if top.startswith(".env.") and top != ".env.example":
        return True
    if any(norm.startswith(prefix) for prefix in PRESERVED_PREFIXES):
        return True
    if norm in extra_exact:
        return True
    return any(norm.startswith(prefix) for prefix in extra_prefixes)


def _safe_extract_zip(
    raw_zip: bytes,
    dest_dir: Path,
    *,
    max_files: int = MAX_EXTRACT_FILES,
    max_single_file_bytes: int = MAX_EXTRACT_SINGLE_FILE_BYTES,
    max_total_bytes: int = MAX_EXTRACT_TOTAL_BYTES,
) -> None:
    """安全解压 ZIP：逐成员校验路径越界、拒绝符号链接并限制单文件与总解压字节数。"""
    dest_resolved = dest_dir.resolve()
    extracted_files = 0
    total_written = 0

    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        infos = zf.infolist()
        if len(infos) > max_files:
            raise RuntimeError(
                f"更新包文件数 ({len(infos)}) 超过安全上限 ({max_files})，已中止更新"
            )

        for info in infos:
            unix_mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(unix_mode):
                raise RuntimeError(
                    f"更新包包含非法的符号链接条目，已中止更新: {info.filename!r}"
                )

            raw_name = info.filename.replace("\\", "/")
            if (
                not raw_name
                or raw_name.startswith("/")
                or re.match(r"^[A-Za-z]:", raw_name)
            ):
                raise RuntimeError(
                    f"更新包包含非法绝对路径条目，已中止更新: {info.filename!r}"
                )
            parts = [p for p in raw_name.split("/") if p and p != "."]
            if not parts:
                continue
            if any(p == ".." for p in parts):
                raise RuntimeError(
                    f"更新包包含路径穿越条目，已中止更新: {info.filename!r}"
                )

            target = dest_resolved.joinpath(*parts)
            cur = dest_resolved
            for part in parts[:-1]:
                cur = cur / part
                if cur.is_symlink():
                    raise RuntimeError(
                        f"解压目录包含符号链接，已中止更新: {info.filename!r}"
                    )
            if target.is_symlink():
                raise RuntimeError(f"解压目标为符号链接，已中止更新: {info.filename!r}")

            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                if not target.resolve().is_relative_to(dest_resolved):
                    raise RuntimeError(f"更新包目录越界，已中止更新: {info.filename!r}")
                continue

            extracted_files += 1
            if extracted_files > max_files:
                raise RuntimeError(
                    f"更新包文件数超过安全上限 ({max_files})，已中止更新"
                )
            if info.file_size > max_single_file_bytes:
                raise RuntimeError(
                    f"更新包单文件体积超过安全上限 ({max_single_file_bytes} bytes): {info.filename!r}"
                )

            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.parent.resolve().is_relative_to(dest_resolved):
                raise RuntimeError(f"更新包文件路径越界，已中止更新: {info.filename!r}")

            file_written = 0
            with zf.open(info, "r") as src_stream, target.open("wb") as out_stream:
                while True:
                    chunk = src_stream.read(64 * 1024)
                    if not chunk:
                        break
                    file_written += len(chunk)
                    total_written += len(chunk)
                    if file_written > max_single_file_bytes:
                        raise RuntimeError(
                            f"更新包单文件实际解压体积超限 ({max_single_file_bytes} bytes): {info.filename!r}"
                        )
                    if total_written > max_total_bytes:
                        raise RuntimeError(
                            f"更新包总解压体积超过安全上限 ({max_total_bytes} bytes)，疑似 Zip 炸弹，已中止"
                        )
                    out_stream.write(chunk)


def _assert_safe_destination(root: Path, dst_file: Path) -> None:
    """落盘前校验目标路径位于项目根目录内，且目标及其各级父目录均非符号链接。"""
    root_resolved = root.resolve()
    try:
        rel_parts = dst_file.relative_to(root).parts
    except ValueError as exc:
        raise RuntimeError(f"目标路径越出项目根目录，拒绝写入: {dst_file}") from exc

    cur = root
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise RuntimeError(f"目标路径包含符号链接，拒绝覆盖: {cur}")

    parent_resolved = dst_file.parent.resolve()
    if not parent_resolved.is_relative_to(root_resolved):
        raise RuntimeError(f"目标父目录越出项目根目录，拒绝写入: {dst_file}")


def _download_archive(
    repo_name: str,
    branch_name: str,
    *,
    commit_sha: str = "",
    timeout: float = 90.0,
    proxy_url: str | None = None,
) -> bytes:
    base_urls: list[str] = []
    sha = commit_sha.strip()
    if re.fullmatch(r"[0-9a-fA-F]{40}", sha):
        base_urls.append(f"https://github.com/{repo_name}/archive/{sha}.zip")
    base_urls.extend(
        [
            f"https://github.com/{repo_name}/archive/refs/heads/{branch_name}.zip",
            f"https://codeload.github.com/{repo_name}/zip/refs/heads/{branch_name}",
        ]
    )
    # 分支压缩包没有官方校验值，镜像站给的内容无从核对，因此只直连 GitHub
    errors: list[str] = []
    for url in base_urls:
        try:
            data = (
                _http_download_bytes(url, timeout=timeout, proxy_url=proxy_url)
                if proxy_url is not None
                else _http_download_bytes(url, timeout=timeout)
            )
            if data and data[:2] == b"PK":
                return data
            errors.append(f"{url}: 响应不是有效的 ZIP 包")
        except Exception as exc:
            errors.append(f"{url}: {exc}")
    raise RuntimeError(
        "下载上游更新包失败（无法直连 GitHub 时请先开启代理再试）: "
        + " | ".join(errors[:3])
    )


def _save_update_state(
    root: Path,
    *,
    repo: str,
    branch: str,
    channel: str,
    remote: dict[str, Any],
) -> None:
    st_path = _state_file(root)
    st_path.parent.mkdir(parents=True, exist_ok=True)
    tag_name = str(remote.get("tag_name") or "").strip()
    payload = {
        "repo": repo,
        "branch": branch,
        "channel": _normalize_channel(channel),
        "release_tag": tag_name,
        "release_name": str(remote.get("name") or tag_name),
        "release_asset_id": str(remote.get("asset_id") or ""),
        "release_prerelease": bool(remote.get("prerelease")),
        "release_published_at": str(remote.get("date_iso") or ""),
        "release_updated_at": str(remote.get("date_iso") or ""),
        "commit_sha": str(remote.get("commit_sha") or tag_name),
        "short_sha": str(remote.get("short_sha") or tag_name),
        "commit_date": str(remote.get("date_iso") or ""),
        "commit_date_local": str(remote.get("date_local") or ""),
        "commit_message": str(remote.get("message") or ""),
        "applied_at": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
    }
    tmp = st_path.with_name(f"{st_path.name}.tmp.{os.getpid()}.{id(payload)}")
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        with contextlib.suppress(OSError):
            os.fsync(fh.fileno())
    tmp.replace(st_path)


def _stop_local_signer_processes(root: Path) -> bool:
    """在 Windows 下精准结束位于当前项目目录内的 waa-signer.exe，释放文件锁（不误杀其他目录实例）。"""
    if os.name != "nt":
        return False
    try:
        root_prefix = str(root.resolve()).rstrip("\\") + "\\"
        ps_script = (
            f"$p = '{root_prefix.replace(chr(39), chr(39) * 2)}'; "
            "Get-CimInstance Win32_Process -Filter \"Name='waa-signer.exe'\" -ErrorAction SilentlyContinue | "
            "Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($p, [System.StringComparison]::OrdinalIgnoreCase) } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; Write-Output $_.ProcessId }"
        )
        out = subprocess.check_output(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                ps_script,
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=6,
        ).strip()
        return bool(out)
    except Exception:
        return False


def _cleanup_old_binary_backups(root: Path) -> None:
    """清理上一次热替换或重编译残留的 *.old / *.old.* / *.tmp 二进制备份文件。"""
    bin_dir = root / "waa-signer" / "bin"
    if not bin_dir.is_dir():
        return
    for item in bin_dir.iterdir():
        if not item.is_file() or item.is_symlink():
            continue
        name_low = item.name.lower()
        if (
            name_low.endswith(".old")
            or ".old." in name_low
            or name_low.endswith(".tmp")
        ):
            with contextlib.suppress(OSError):
                item.unlink()


def _copy_file_with_lock_recovery(
    src_file: Path, dst_file: Path, *, root: Path, rel_posix: str
) -> Path | None:
    """安全覆盖目标文件；拒绝覆盖符号链接，遇到 Windows 运行中二进制文件锁时尝试热替换。

    若触发了 .old 重命名热替换，返回备份的 .old 路径以便失败回滚，否则返回 None。
    """
    _assert_safe_destination(root, dst_file)
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    if dst_file.is_symlink():
        raise RuntimeError(f"目标文件为符号链接，拒绝覆盖: {dst_file}")

    is_signer_bin = rel_posix.casefold().startswith(
        "waa-signer/bin/"
    ) and dst_file.suffix.lower() in (
        ".exe",
        ".dll",
    )
    if is_signer_bin and dst_file.exists():
        _stop_local_signer_processes(root)

    try:
        shutil.copy2(src_file, dst_file)
        return None
    except PermissionError:
        if os.name != "nt" or not dst_file.exists():
            raise

    # Windows 允许将正在运行的 .exe 重命名为 .old，再原地写入新版 .exe，重启后即加载新版
    _stop_local_signer_processes(root)
    backup = dst_file.with_name(dst_file.name + ".old")
    with contextlib.suppress(OSError):
        if backup.exists() and not backup.is_symlink():
            backup.unlink()
    moved_backup = backup
    try:
        dst_file.replace(backup)
    except OSError:
        # 若 .old 也被占用，换带时间戳的备份名再试一次
        ts_backup = dst_file.with_name(
            f"{dst_file.name}.{int(datetime.now().timestamp())}.old"
        )
        dst_file.replace(ts_backup)
        moved_backup = ts_backup
    shutil.copy2(src_file, dst_file)
    return moved_backup


def _prune_removed_managed_files(
    extract_root: Path,
    root: Path,
    *,
    skip_prefixes: tuple[str, ...] = (),
    extra_exact: frozenset[str] = frozenset(),
    extra_prefixes: tuple[str, ...] = (),
) -> list[str]:
    """清理受管源码目录中上游已删除的旧文件，避免大规模重构后残留旧模块或冲突 Go/Python 文件。"""
    removed: list[str] = []
    for rel_dir in MANAGED_SYNC_DIRS:
        if skip_prefixes and any(rel_dir.startswith(p) for p in skip_prefixes):
            continue
        src_dir = extract_root / rel_dir
        dst_dir = root / rel_dir
        if not src_dir.is_dir() or not dst_dir.is_dir() or dst_dir.is_symlink():
            continue
        expected_rel = {
            p.relative_to(extract_root).as_posix().casefold()
            for p in src_dir.rglob("*")
            if p.is_file() and not p.is_symlink()
        }
        for existing in list(dst_dir.rglob("*")):
            if existing.is_symlink() or not existing.is_file():
                continue
            rel_posix = existing.relative_to(root).as_posix()
            if _should_preserve(
                rel_posix, extra_exact=extra_exact, extra_prefixes=extra_prefixes
            ):
                continue
            if "__pycache__/" in rel_posix or existing.suffix.lower() in (
                ".pyc",
                ".pyo",
                ".old",
            ):
                continue
            if rel_posix.casefold() not in expected_rel:
                try:
                    existing.unlink()
                    removed.append(rel_posix)
                except OSError:
                    pass
        # 清理空子目录
        for sub in sorted(
            (p for p in dst_dir.rglob("*") if p.is_dir() and not p.is_symlink()),
            key=lambda p: len(p.parts),
            reverse=True,
        ):
            if sub.name == "__pycache__":
                continue
            with contextlib.suppress(OSError):
                if not any(sub.iterdir()):
                    sub.rmdir()
    return removed


def _is_running_in_docker() -> bool:
    """Detect whether the current process is running inside a Docker/OCI container."""
    env_flag = (os.getenv("AISTUDIO_IN_DOCKER") or "").strip().lower()
    if env_flag in ("1", "true", "yes"):
        return True
    if env_flag in ("0", "false", "no"):
        return False
    if sys.platform == "win32":
        return False
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return True
    try:
        cgroup = (
            Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="ignore").lower()
        )
        if any(tok in cgroup for tok in ("docker", "containerd", "kubepods", "podman")):
            return True
    except OSError:
        pass
    return False


def compute_signer_source_fingerprint(
    root: Path,
    *,
    signer_dir: Path | None = None,
) -> str:
    """计算 waa-signer 源码（排除 bin/、.deps/ 与构建产物）的跨平台确定性 SHA-256 指纹。"""
    base = signer_dir if signer_dir is not None else (root / "waa-signer")
    if not base.is_dir():
        return ""
    hasher = hashlib.sha256()
    file_count = 0
    for p in sorted(base.rglob("*"), key=lambda x: x.relative_to(base).as_posix()):
        if not p.is_file():
            continue
        rel = p.relative_to(base).as_posix()
        top = rel.split("/", 1)[0]
        if top in ("bin", ".deps", "__pycache__") or rel == ".signer_source_sha256":
            continue
        if p.suffix.lower() in (
            ".exe",
            ".old",
            ".dll",
            ".so",
            ".dylib",
            ".a",
            ".o",
            ".tmp",
        ):
            continue
        raw = p.read_bytes()
        # 统一文本文件换行符为 LF，确保 Windows 打包与 Linux Docker 构建算出的指纹完全一致
        if _is_text_file(p) or p.suffix.lower() in (
            ".go",
            ".mod",
            ".sum",
            ".c",
            ".h",
            ".zig",
            ".sh",
            ".env",
        ):
            raw = raw.replace(b"\r\n", b"\n")
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(raw)
        hasher.update(b"\x00")
        file_count += 1
    return hasher.hexdigest() if file_count > 0 else ""


def read_local_signer_source_fingerprint(root: Path) -> str:
    """读取本地签名器源码指纹（优先读取镜像构建时落盘的 .signer_source_sha256，其次实时计算）。"""
    fp_file = root / SIGNER_SOURCE_FINGERPRINT_REL
    if fp_file.is_file():
        with contextlib.suppress(OSError):
            val = fp_file.read_text(encoding="utf-8", errors="ignore").strip().lower()
            if len(val) == 64 and all(ch in "0123456789abcdef" for ch in val):
                return val
    return compute_signer_source_fingerprint(root)


def _infer_local_release_type(local: dict[str, Any]) -> str:
    local_tag = str(local.get("release_tag") or "").strip()
    local_is_pre = bool(local.get("release_prerelease")) or (
        "beta" in local_tag.lower() if local_tag else local.get("channel") == "beta"
    )
    return "beta" if local_is_pre else "stable"


def _get_docker_update_status(root: Path) -> dict[str, Any]:
    in_docker = _is_running_in_docker()
    supervised = os.getenv("AISTUDIO_DOCKER_SUPERVISED") == "1"
    has_fp = bool(read_local_signer_source_fingerprint(root)) if in_docker else False
    return {
        "in_docker": in_docker,
        "docker_supervised": supervised,
        "docker_hot_update_supported": bool(in_docker and has_fp),
    }


def _parse_requirement_specs(req_file: Path) -> dict[str, str]:
    """解析 requirements.txt 中的规范化依赖行（忽略注释与空行），返回 {norm_pkg_name: normalized_line}。"""
    if not req_file.is_file():
        return {}
    specs: dict[str, str] = {}
    with contextlib.suppress(OSError):
        for raw_line in req_file.read_text(
            encoding="utf-8", errors="ignore"
        ).splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line or line.startswith(("-", "--")):
                continue
            m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", line)
            if not m:
                continue
            norm_name = re.sub(r"[-_.]+", "-", m.group(1)).lower()
            specs[norm_name] = re.sub(r"\s+", "", line)
    return specs


def _parse_pep440_fallback(
    version_str: str,
) -> tuple[int, tuple[int, ...], int, int, int, int] | None:
    """无 packaging 第三方库时的 PEP 440 常见版本号元组解析器。"""
    text = str(version_str or "").strip().split("+", 1)[0]
    m = re.match(
        r"^(?:(?P<epoch>\d+)!)?"
        r"(?P<release>\d+(?:\.\d+)*)"
        r"(?:[-_.]?(?P<pre_l>a|alpha|b|beta|c|rc|pre|preview)[-_.]?(?P<pre_n>\d*))?"
        r"(?:[-_.]?(?:post|rev|r)[-_.]?(?P<post_n>\d*))?"
        r"(?:[-_.]?dev[-_.]?(?P<dev_n>\d*))?$",
        text,
        re.I,
    )
    if not m:
        return None
    epoch = int(m.group("epoch") or 0)
    release = tuple(int(p) for p in m.group("release").split("."))
    pre_label = (m.group("pre_l") or "").lower()
    if pre_label in ("a", "alpha"):
        pre_rank = -3
    elif pre_label in ("b", "beta"):
        pre_rank = -2
    elif pre_label in ("c", "rc", "pre", "preview"):
        pre_rank = -1
    else:
        pre_rank = 0
    pre_num = int(m.group("pre_n") or 0) if pre_label else 0
    post_num = int(m.group("post_n") or 0) if m.group("post_n") is not None else -1
    dev_num = int(m.group("dev_n") or 0) if m.group("dev_n") is not None else 10**9
    return (epoch, release, pre_rank, pre_num, post_num, dev_num)


def _compare_pep440_fallback(installed: str, target: str) -> int | None:
    a = _parse_pep440_fallback(installed)
    b = _parse_pep440_fallback(target)
    if a is None or b is None:
        return None
    max_rel = max(len(a[1]), len(b[1]))
    rel_a = a[1] + (0,) * (max_rel - len(a[1]))
    rel_b = b[1] + (0,) * (max_rel - len(b[1]))
    norm_a = (a[0], rel_a, a[2], a[3], a[4], a[5])
    norm_b = (b[0], rel_b, b[2], b[3], b[4], b[5])
    if norm_a < norm_b:
        return -1
    if norm_a > norm_b:
        return 1
    return 0


def _match_specifier_fallback(installed_ver: str, spec_str: str) -> bool:
    """无 packaging 时的 PEP 440 版本范围约束校验（支持 >=, <=, >, <, ==, !=, ~=, .*）。"""
    spec_clean = spec_str.strip()
    if not spec_clean:
        return True
    for raw_clause in spec_clean.split(","):
        clause = raw_clause.strip()
        if not clause:
            continue
        m = re.match(r"^(===|==|~=|!=|>=|<=|>|<)\s*(.+)$", clause)
        if not m:
            return False
        op, target = m.group(1), m.group(2).strip()
        if op == "===":
            if installed_ver.strip() != target:
                return False
            continue
        if op == "~=":
            parsed_t = _parse_pep440_fallback(target)
            if parsed_t is None or len(parsed_t[1]) < 2:
                return False
            cmp_lo = _compare_pep440_fallback(installed_ver, target)
            if cmp_lo is None or cmp_lo < 0:
                return False
            upper_rel = list(parsed_t[1][:-1])
            upper_rel[-1] += 1
            upper_str = ".".join(str(x) for x in upper_rel)
            if parsed_t[0]:
                upper_str = f"{parsed_t[0]}!{upper_str}"
            cmp_hi = _compare_pep440_fallback(installed_ver, upper_str)
            if cmp_hi is None or cmp_hi >= 0:
                return False
            continue
        if target.endswith(".*") and op in ("==", "!="):
            prefix = target[:-2]
            parsed_i = _parse_pep440_fallback(installed_ver)
            parsed_p = _parse_pep440_fallback(prefix)
            if parsed_i is None or parsed_p is None:
                return False
            rel_len = len(parsed_p[1])
            rel_i = parsed_i[1] + (0,) * max(0, rel_len - len(parsed_i[1]))
            matched = parsed_i[0] == parsed_p[0] and rel_i[:rel_len] == parsed_p[1]
            if (op == "==" and not matched) or (op == "!=" and matched):
                return False
            continue
        cmp = _compare_pep440_fallback(installed_ver, target)
        if cmp is None:
            return False
        if op == ">=" and cmp < 0:
            return False
        if op == "<=" and cmp > 0:
            return False
        if op == ">" and cmp <= 0:
            return False
        if op == "<" and cmp >= 0:
            return False
        if op == "==" and cmp != 0:
            return False
        if op == "!=" and cmp == 0:
            return False
    return True


def _check_requirement_satisfied(
    spec_line: str,
    *,
    _seen: set[str] | None = None,
) -> bool:
    """检查单条依赖规范（含版本约束与 extras 传递依赖）是否已被当前 Python 环境满足。"""
    import importlib.metadata

    seen = _seen if _seen is not None else set()
    key = re.sub(r"\s+", "", spec_line).lower()
    if key in seen:
        return True
    seen.add(key)

    try:
        from packaging.requirements import (  # type: ignore[import-not-found]
            Requirement,
        )
    except ImportError:
        Requirement = None  # type: ignore[assignment,misc]

    if Requirement is not None:
        try:
            req = Requirement(spec_line)
        except Exception:
            return False
        if req.marker is not None:
            with contextlib.suppress(Exception):
                if not req.marker.evaluate():
                    return True
        try:
            dist = importlib.metadata.distribution(req.name)
        except importlib.metadata.PackageNotFoundError:
            return False
        except Exception:
            return False
        if req.specifier and not req.specifier.contains(dist.version, prereleases=True):
            return False
        if req.extras:
            provides = {
                e.strip().lower()
                for e in (dist.metadata.get_all("Provides-Extra") or [])
            }
            for extra in req.extras:
                extra_low = extra.strip().lower()
                if provides and extra_low not in provides:
                    return False
                for raw_sub in dist.requires or []:
                    try:
                        sub_req = Requirement(raw_sub)
                    except Exception:
                        continue
                    if sub_req.marker is None:
                        continue
                    try:
                        active = sub_req.marker.evaluate({"extra": extra})
                        active_without_extra = sub_req.marker.evaluate({"extra": ""})
                    except Exception:
                        continue
                    if active and not active_without_extra:
                        sub_clean = str(sub_req).split(";", 1)[0].strip()
                        if not _check_requirement_satisfied(sub_clean, _seen=seen):
                            return False
        return True

    # 纯标准库回退解析（无 packaging）
    base_part, _, marker_part = spec_line.partition(";")
    marker_clean = marker_part.strip()
    if marker_clean:
        m_plat = re.search(
            r"""sys_platform\s*(==|!=)\s*['"]([^'"]+)['"]""", marker_clean
        )
        if m_plat:
            op, plat = m_plat.group(1), m_plat.group(2)
            if (op == "==" and sys.platform != plat) or (
                op == "!=" and sys.platform == plat
            ):
                return True

    m_req = re.match(
        r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[([^\]]+)\])?\s*(.*)$",
        base_part.strip(),
    )
    if not m_req:
        return False
    pkg_name = m_req.group(1)
    raw_extras = m_req.group(2) or ""
    spec_str = (m_req.group(3) or "").strip()
    extras = [e.strip().lower() for e in raw_extras.split(",") if e.strip()]

    try:
        dist = importlib.metadata.distribution(pkg_name)
    except importlib.metadata.PackageNotFoundError:
        return False
    except Exception:
        return False

    if spec_str and not _match_specifier_fallback(dist.version, spec_str):
        return False

    if extras:
        provides = {
            e.strip().lower() for e in (dist.metadata.get_all("Provides-Extra") or [])
        }
        for extra in extras:
            if provides and extra not in provides:
                return False
            for raw_sub in dist.requires or []:
                sub_base, sep, sub_marker = raw_sub.partition(";")
                if not sep:
                    continue
                matched_extras = {
                    em.group(1).strip().lower()
                    for em in re.finditer(
                        r"""extra\s*==\s*['"]([^'"]+)['"]""", sub_marker
                    )
                }
                if extra in matched_extras:
                    cleaned_sub = sub_base.strip()
                    if cleaned_sub and not _check_requirement_satisfied(
                        cleaned_sub, _seen=seen
                    ):
                        return False
    return True


def _find_missing_docker_dependencies(old_req: Path, new_req: Path) -> list[str]:
    """检查 Docker 容器内本次更新的 requirements.txt 是否有当前镜像未满足的包、版本范围或 extras。"""
    new_specs = _parse_requirement_specs(new_req)
    if not new_specs:
        return []
    old_specs = _parse_requirement_specs(old_req)
    changed_pkgs = [
        (name, spec) for name, spec in new_specs.items() if old_specs.get(name) != spec
    ]
    if not changed_pkgs:
        return []

    missing: list[str] = []
    for _norm_name, spec in changed_pkgs:
        if not _check_requirement_satisfied(spec):
            missing.append(spec)
    return missing


def _ensure_unix_exec_bit(path: Path, rel_posix: str) -> None:
    """Restore +x permission bits on Unix shell scripts and native binaries after zip extraction."""
    if sys.platform == "win32" or not path.is_file():
        return
    if rel_posix.endswith(".sh") or rel_posix in (
        "main.py",
        "waa-signer/bin/waa-signer",
    ):
        with contextlib.suppress(OSError):
            mode = path.stat().st_mode
            path.chmod(mode | 0o755)


def _rmtree_force_writable(path: Path) -> None:
    """递归清理目录（先清除 Go 模块缓存等只读位，绝不跟随符号链接）。"""
    if not path.exists() or path.is_symlink():
        return

    def _on_err(func: Any, fpath: str, _exc_info: Any) -> None:
        with contextlib.suppress(OSError):
            os.chmod(fpath, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            func(fpath)

    with contextlib.suppress(OSError):
        shutil.rmtree(path, onerror=_on_err)


_OWNED_DEPS_DIR_NAMES: frozenset[str] = frozenset(
    {"tools", "spidermonkey", "_build_cache", "cache", "zig"}
)
_OWNED_DEPS_FILE_NAMES: frozenset[str] = frozenset(
    {".building.lock", ".aistudio_owned_deps", "_goproxy_probe.tmp"}
)
_OWNED_DEPS_FILE_SUFFIXES: tuple[str, ...] = (".tar.gz", ".tar.xz", ".zip", ".tmp")


def _cleanup_owned_build_deps(signer_dir: Path) -> None:
    """白名单安全清理本项目自己的 waa-signer/.deps（绝不跟随符号链接、绝不误删未知用户自放文件）。"""
    deps_dir = signer_dir / ".deps"
    if not deps_dir.exists() or deps_dir.is_symlink() or not deps_dir.is_dir():
        return
    try:
        if not deps_dir.resolve().is_relative_to(signer_dir.resolve()):
            return
    except OSError:
        return

    kept_any = False
    for entry in list(deps_dir.iterdir()):
        if entry.is_symlink():
            kept_any = True
            continue
        name_low = entry.name.lower()
        is_known_dir = entry.is_dir() and name_low in _OWNED_DEPS_DIR_NAMES
        is_known_file = entry.is_file() and (
            name_low in _OWNED_DEPS_FILE_NAMES
            or name_low.endswith(_OWNED_DEPS_FILE_SUFFIXES)
        )
        if is_known_dir:
            _rmtree_force_writable(entry)
            if entry.exists():
                kept_any = True
        elif is_known_file:
            with contextlib.suppress(OSError):
                os.chmod(entry, stat.S_IWRITE | stat.S_IREAD)
                entry.unlink()
            if entry.exists():
                kept_any = True
        else:
            kept_any = True

    if not kept_any:
        with contextlib.suppress(OSError):
            if not any(deps_dir.iterdir()):
                deps_dir.rmdir()


def _prepare_isolated_build_env(signer_dir: Path) -> tuple[dict[str, str], Path, Path]:
    """为 waa-signer 本地重编创建完全隔离于项目目录内的 Go/Zig 构建缓存环境与编译锁，绝不污染用户系统环境。"""
    deps_dir = signer_dir / ".deps"
    cache_dir = deps_dir / "_build_cache"
    lock_file = deps_dir / ".building.lock"
    owned_marker = deps_dir / ".aistudio_owned_deps"
    build_env = os.environ.copy()
    sub_dirs = {
        "GOCACHE": cache_dir / "go-build",
        "GOPATH": cache_dir / "gopath",
        "GOMODCACHE": cache_dir / "gomod",
        "GOTMPDIR": cache_dir / "gotmp",
        "ZIG_GLOBAL_CACHE_DIR": cache_dir / "zig-global",
        "ZIG_LOCAL_CACHE_DIR": cache_dir / "zig-local",
    }
    with contextlib.suppress(OSError):
        for key, folder in sub_dirs.items():
            folder.mkdir(parents=True, exist_ok=True)
            build_env[key] = str(folder)
        build_env["GOENV"] = str(cache_dir / "goenv")
        build_env["GOTELEMETRY"] = "off"
        now_ts = int(datetime.now().timestamp())
        owned_marker.write_text(
            f"project={signer_dir.parent}\nts={now_ts}\n", encoding="utf-8"
        )
        lock_file.write_text(f"pid={os.getpid()}\nts={now_ts}\n", encoding="utf-8")
    return build_env, deps_dir, lock_file


def _rebuild_unix_signer(root: Path, *, proxy_url: str | None = None) -> dict[str, Any]:
    """Rebuild native waa-signer binary on Linux / macOS / Termux via waa-signer/build.sh."""
    build_sh = root / "waa-signer" / "build.sh"
    if not build_sh.is_file():
        return {
            "attempted": False,
            "ok": False,
            "error": "未找到 waa-signer/build.sh，无法自动编译本地签名器",
        }
    bash_bin = shutil.which("bash")
    if not bash_bin:
        return {
            "attempted": False,
            "ok": False,
            "error": "未找到 bash，请手动运行 bash waa-signer/build.sh 重建本地签名器",
        }
    _ensure_unix_exec_bit(build_sh, "waa-signer/build.sh")
    cmd = [bash_bin, str(build_sh)]
    if proxy_url:
        cmd.extend(["--proxy", proxy_url])
    build_env, _deps_dir, lock_file = _prepare_isolated_build_env(build_sh.parent)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(build_sh.parent),
            env=build_env,
            capture_output=True,
            text=True,
            timeout=600,
        )
    except subprocess.TimeoutExpired:
        return {
            "attempted": True,
            "ok": False,
            "error": "重编译 waa-signer 超时（>600s），请手动执行 bash waa-signer/build.sh",
        }
    except Exception as exc:
        return {
            "attempted": True,
            "ok": False,
            "error": f"启动 waa-signer/build.sh 失败: {exc}",
        }
    finally:
        with contextlib.suppress(OSError):
            if lock_file.is_file() and not lock_file.is_symlink():
                lock_file.unlink()
    if proc.returncode != 0:
        tail = "\n".join(
            ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip().splitlines()[-8:]
        )
        return {
            "attempted": True,
            "ok": False,
            "returncode": proc.returncode,
            "error": f"重编译 waa-signer 失败 (exit={proc.returncode}): {tail}",
        }
    # 编完自检通过后立即白名单清理本项目私有 waa-signer/.deps 与无用 Windows .exe（绝不触碰用户自有文件与系统环境）
    if (os.getenv("AISTUDIO_KEEP_BUILD_DEPS") or "").strip() != "1":
        _cleanup_owned_build_deps(build_sh.parent)
        prefix = os.getenv("PREFIX") or ""
        if "/com.termux" in prefix:
            pkg_bin = shutil.which("pkg")
            if pkg_bin:
                with contextlib.suppress(Exception):
                    subprocess.run([pkg_bin, "clean"], capture_output=True, timeout=30)
    if sys.platform != "win32":
        win_exe = build_sh.parent / "bin" / "waa-signer.exe"
        if win_exe.is_file() and not win_exe.is_symlink():
            with contextlib.suppress(OSError):
                win_exe.unlink()
    return {"attempted": True, "ok": True}


def _rebuild_windows_signer(
    root: Path, *, proxy_url: str | None = None
) -> dict[str, Any]:
    """当 Windows 缺少预编译 waa-signer.exe 或纯源码分支更新需要本地重编时，隔离缓存自动编译并清理 .deps。"""
    build_ps1 = root / "waa-signer" / "build.ps1"
    if not build_ps1.is_file():
        return {
            "attempted": False,
            "ok": False,
            "error": "未找到 waa-signer/build.ps1，无法自动编译本地签名器",
        }
    ps_bin = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
    if not ps_bin:
        return {
            "attempted": False,
            "ok": False,
            "error": "未找到 PowerShell，请手动运行 scripts/install.ps1 重建本地签名器",
        }
    cmd = [
        ps_bin,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(build_ps1),
    ]
    if proxy_url:
        cmd.extend(["-Proxy", proxy_url])
    build_env, _deps_dir, lock_file = _prepare_isolated_build_env(build_ps1.parent)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(build_ps1.parent),
            env=build_env,
            capture_output=True,
            text=True,
            timeout=600,
        )
    except subprocess.TimeoutExpired:
        return {
            "attempted": True,
            "ok": False,
            "error": "重编译 waa-signer.exe 超时（>600s），请手动运行 install.bat",
        }
    except Exception as exc:
        return {
            "attempted": True,
            "ok": False,
            "error": f"启动 waa-signer/build.ps1 失败: {exc}",
        }
    finally:
        with contextlib.suppress(OSError):
            if lock_file.is_file() and not lock_file.is_symlink():
                lock_file.unlink()
    if proc.returncode != 0:
        tail = "\n".join(
            ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip().splitlines()[-8:]
        )
        return {
            "attempted": True,
            "ok": False,
            "returncode": proc.returncode,
            "error": f"重编译 waa-signer.exe 失败 (exit={proc.returncode}): {tail}",
        }
    if (os.getenv("AISTUDIO_KEEP_BUILD_DEPS") or "").strip() != "1":
        _cleanup_owned_build_deps(build_ps1.parent)
    return {"attempted": True, "ok": True}


def _verify_signer_binary(root: Path) -> dict[str, Any] | None:
    """更新完 waa-signer 后执行一次快速 -check 校验可执行性与引擎版本。"""
    exe = (
        root
        / "waa-signer"
        / "bin"
        / ("waa-signer.exe" if os.name == "nt" else "waa-signer")
    )
    if not exe.is_file():
        return None
    try:
        out = subprocess.check_output(
            [str(exe), "-check"],
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
        ).strip()
        parsed = json.loads(out)
        if isinstance(parsed, dict):
            return parsed
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return None


def _rollback_applied_files(
    tx_records: list[tuple[Path, Path | None, Path | None]],
) -> None:
    """逆序回滚本次更新已写入/创建/重命名的目标文件，避免半更新损坏。"""
    for dst_file, backup_copy, moved_old in reversed(tx_records):
        with contextlib.suppress(OSError):
            if backup_copy is not None and backup_copy.is_file():
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(backup_copy, dst_file)
            elif moved_old is not None and moved_old.is_file():
                moved_old.replace(dst_file)
            elif dst_file.is_file() and not dst_file.is_symlink():
                dst_file.unlink()


def apply_upstream_update(
    root: Path,
    *,
    repo: str | None = None,
    branch: str | None = None,
    channel: str | None = None,
    archive_bytes: bytes | None = None,
    remote_override: dict[str, Any] | None = None,
    proxy_url: str | None = None,
) -> dict[str, Any]:
    """Download and safely overlay upstream Release (or branch) files onto ``root`` while preserving user data."""
    in_docker = _is_running_in_docker()
    repo_name, branch_name = _detect_repo_and_branch(root, repo, branch)
    resolved_channel = _resolve_update_channel(root, channel)
    update_source = "release"

    if in_docker:
        local_info = read_local_version_info(root)
        local_type = _infer_local_release_type(local_info)
        target_type = "beta" if resolved_channel == "beta" else "stable"
        if local_type != target_type:
            return {
                "ok": False,
                "in_docker": True,
                "docker_rebuild_required": True,
                "error": (
                    "Docker 容器内不支持直接跨通道切换（稳定版 SpiderMonkey 152 ↔ 测试版 SpiderMonkey 159 需要重编底层签名器）。"
                    "请在宿主机切换对应代码包后执行 `docker compose build --no-cache && docker compose up -d`。"
                ),
            }

    if remote_override is not None:
        remote = dict(remote_override)
        if not remote.get("tag_name"):
            update_source = "branch"
    else:
        check = check_upstream_update(
            root,
            repo=repo_name,
            branch=branch_name,
            channel=resolved_channel,
            timeout=10.0,
            include_files=False,
            proxy_url=proxy_url,
        )
        if not check.get("ok"):
            return {"ok": False, "error": check.get("error") or "检查上游更新失败"}
        if in_docker and check.get("is_channel_switch"):
            return {
                "ok": False,
                "in_docker": True,
                "docker_rebuild_required": True,
                "error": (
                    "Docker 容器内不支持直接跨通道切换（稳定版 ↔ 测试版需要重编底层签名器）。"
                    "请在宿主机切换对应代码包后执行 `docker compose build --no-cache && docker compose up -d`。"
                ),
            }
        remote = dict(check.get("remote") or {})
        update_source = str(
            check.get("source") or ("release" if remote.get("tag_name") else "branch")
        )

    if archive_bytes is not None:
        raw_zip = archive_bytes
    elif update_source == "release" and remote.get("tag_name"):
        raw_zip = _download_release_archive(
            repo_name,
            remote,
            proxy_url=proxy_url,
        )
    else:
        raw_zip = _download_archive(
            repo_name,
            branch_name,
            commit_sha=str(remote.get("commit_sha") or ""),
            proxy_url=proxy_url,
        )

    updated_files: list[str] = []
    unchanged_count = 0
    skipped_files: list[str] = []
    failed_files: list[str] = []
    removed_files: list[str] = []
    extension_changed_files: list[str] = []
    deps_changed_files: list[str] = []
    extension_updated = False
    deps_updated = False
    signer_updated = False
    signer_source_updated = False
    signer_rebuilt = False
    signer_rebuild_info: dict[str, Any] | None = None
    signer_check: dict[str, Any] | None = None
    extra_exact, extra_prefixes = _collect_dynamic_preserved_paths(root)

    _cleanup_old_binary_backups(root)

    with tempfile.TemporaryDirectory(prefix="aistudio_update_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        extract_base = tmp_path / "extracted"
        extract_base.mkdir(parents=True, exist_ok=True)
        _safe_extract_zip(raw_zip, extract_base)

        # GitHub archives wrap everything inside a single top-level directory
        entries = list(extract_base.iterdir())
        extract_root = (
            entries[0] if len(entries) == 1 and entries[0].is_dir() else extract_base
        )

        # Docker 容器智能预检（零文件落盘前校验）：
        # 1) 签名器源码指纹必须与当前镜像一致（容器内无 Go/Zig 工具链无法重编）
        # 2) requirements.txt 的版本下限与 extras 依赖均须由当前镜像满足
        if in_docker:
            local_fp = read_local_signer_source_fingerprint(root)
            remote_fp = read_local_signer_source_fingerprint(
                extract_root
            ) or compute_signer_source_fingerprint(extract_root)
            if not local_fp:
                return {
                    "ok": False,
                    "in_docker": True,
                    "docker_rebuild_required": True,
                    "error": (
                        "当前 Docker 镜像为旧版构建，尚未写入签名器指纹与原地守护脚本。"
                        "请先在宿主机最后重建一次镜像（`git pull && docker compose build --no-cache && docker compose up -d`），"
                        "升级后日常代码/前端/扩展更新即可直接在后台一键拉取生效。"
                    ),
                }
            if remote_fp and local_fp != remote_fp:
                return {
                    "ok": False,
                    "in_docker": True,
                    "docker_rebuild_required": True,
                    "error": (
                        "本次更新涉及底层 waa-signer 签名器源码变更，而 Docker 运行时容器不含 Go/Zig 编译工具链。"
                        "请在宿主机更新代码后执行 `docker compose build --no-cache && docker compose up -d` 完成升级。"
                    ),
                }
            missing_deps = _find_missing_docker_dependencies(
                root / "requirements.txt", extract_root / "requirements.txt"
            )
            if missing_deps:
                return {
                    "ok": False,
                    "in_docker": True,
                    "docker_rebuild_required": True,
                    "missing_dependencies": missing_deps,
                    "error": (
                        f"本次更新新增或升级了容器内尚未满足的 Python 依赖（{', '.join(missing_deps[:6])}）。"
                        "请在宿主机更新代码后执行 `docker compose build --no-cache && docker compose up -d` 完成升级。"
                    ),
                }

        backup_dir = tmp_path / "_rollback_backup"
        backup_dir.mkdir(parents=True, exist_ok=True)
        tx_records: list[tuple[Path, Path | None, Path | None]] = []
        apply_error = ""

        # 先完成全部文件安全落盘（带备份记录），确认无文件锁/权限错误后再清理旧静态资源与废弃文件
        for idx, src_file in enumerate(extract_root.rglob("*")):
            if src_file.is_symlink() or not src_file.is_file():
                continue
            rel = src_file.relative_to(extract_root)
            rel_posix = rel.as_posix()
            if _should_preserve(
                rel_posix, extra_exact=extra_exact, extra_prefixes=extra_prefixes
            ):
                skipped_files.append(rel_posix)
                continue
            # Docker 容器热更新时保护镜像编译好的 Linux waa-signer 二进制与签名器指纹，不写入 Windows .exe 或多余源码
            if in_docker and (
                rel_posix.casefold() == "waa-signer"
                or rel_posix.casefold().startswith("waa-signer/")
            ):
                skipped_files.append(rel_posix)
                continue
            # 非 Windows 平台（Linux / macOS / Termux）跳过随包 Windows .exe / .dll，节省 ~50 MB 磁盘空间
            if (
                sys.platform != "win32"
                and rel_posix.casefold().startswith("waa-signer/bin/")
                and rel_posix.casefold().endswith((".exe", ".dll"))
            ):
                skipped_files.append(rel_posix)
                continue
            dst_file = root / rel
            try:
                _assert_safe_destination(root, dst_file)
            except RuntimeError as exc:
                failed_files.append(rel_posix)
                apply_error = str(exc)
                break
            if _files_have_same_content(src_file, dst_file):
                unchanged_count += 1
                continue
            # 在覆盖前精准判断 pyproject.toml 是否真的改动了依赖声明
            pyproject_dep_diff = (
                rel_posix.casefold() == "pyproject.toml"
                and _pyproject_deps_changed(src_file, dst_file)
            )
            backup_copy: Path | None = None
            if dst_file.is_file() and not dst_file.is_symlink():
                backup_copy = backup_dir / f"{idx}.bak"
                shutil.copy2(dst_file, backup_copy)
            try:
                moved_old = _copy_file_with_lock_recovery(
                    src_file, dst_file, root=root, rel_posix=rel_posix
                )
                tx_records.append((dst_file, backup_copy, moved_old))
                _ensure_unix_exec_bit(dst_file, rel_posix)
                updated_files.append(rel_posix)
                rel_low = rel_posix.casefold()
                if rel_low.startswith(("extension/", "extension-firefox/")):
                    extension_updated = True
                    extension_changed_files.append(rel_posix)
                if rel_low in ("requirements.txt", "uv.lock") or pyproject_dep_diff:
                    deps_updated = True
                    deps_changed_files.append(rel_posix)
                if rel_low.startswith("waa-signer/bin/"):
                    signer_updated = True
                elif rel_low.startswith("waa-signer/"):
                    signer_source_updated = True
            except (PermissionError, OSError, RuntimeError) as exc:
                failed_files.append(rel_posix)
                apply_error = str(exc)
                break

        if failed_files:
            _rollback_applied_files(tx_records)
            return {
                "ok": False,
                "rolled_back": True,
                "protocol_version": UPDATER_PROTOCOL_VERSION,
                "source": update_source,
                "channel": resolved_channel,
                "bootstrapped": False,
                "repo": repo_name,
                "branch": branch_name,
                "remote": remote,
                "failed_files": failed_files,
                "error": (
                    f"更新文件落盘失败，已自动回滚全部已改动文件且未更新版本状态"
                    f"（受阻文件: {', '.join(failed_files[:6])}）: {apply_error}"
                ),
            }

        # 全部新文件落盘成功后，再清理本地旧版带旧哈希/无哈希的残留静态资源
        new_static_assets_dir = (
            extract_root / "src" / "aistudio_api" / "static" / "assets"
        )
        dst_static_assets_dir = root / "src" / "aistudio_api" / "static" / "assets"
        if (
            new_static_assets_dir.is_dir()
            and dst_static_assets_dir.is_dir()
            and not dst_static_assets_dir.is_symlink()
        ):
            new_asset_names = {
                p.name.casefold()
                for p in new_static_assets_dir.iterdir()
                if p.is_file() and not p.is_symlink()
            }
            for old_asset in dst_static_assets_dir.iterdir():
                if (
                    old_asset.is_file()
                    and not old_asset.is_symlink()
                    and old_asset.name.casefold() not in new_asset_names
                ):
                    with contextlib.suppress(OSError):
                        old_asset.unlink()

        # 清理受管源码目录中上游已删除的旧文件
        removed_files = _prune_removed_managed_files(
            extract_root,
            root,
            skip_prefixes=("waa-signer/",) if in_docker else (),
            extra_exact=extra_exact,
            extra_prefixes=extra_prefixes,
        )
        if not in_docker and any(
            r.casefold().startswith("waa-signer/")
            and not r.casefold().startswith("waa-signer/bin/")
            for r in removed_files
        ):
            signer_source_updated = True

    if sys.platform != "win32" and not in_docker:
        unix_signer_bin = root / "waa-signer" / "bin" / "waa-signer"
        build_sh = root / "waa-signer" / "build.sh"
        need_unix_rebuild = build_sh.is_file() and (
            signer_source_updated or not unix_signer_bin.is_file()
        )
        if need_unix_rebuild and (archive_bytes is None or signer_source_updated):
            signer_rebuild_info = _rebuild_unix_signer(root, proxy_url=proxy_url)
            if signer_rebuild_info.get("ok"):
                signer_rebuilt = True
                signer_updated = True
            else:
                return {
                    "ok": False,
                    "protocol_version": UPDATER_PROTOCOL_VERSION,
                    "source": update_source,
                    "channel": resolved_channel,
                    "updated_count": len(updated_files),
                    "signer_source_updated": signer_source_updated,
                    "signer_rebuild": signer_rebuild_info,
                    "error": (
                        f"源码已同步，但自动重编译本地 waa-signer 失败，请手动执行 "
                        f"`bash waa-signer/build.sh` 后再重启服务。"
                        f"详情: {signer_rebuild_info.get('error') or 'unknown error'}"
                    ),
                }
    elif sys.platform == "win32" and not in_docker:
        win_signer_bin = root / "waa-signer" / "bin" / "waa-signer.exe"
        build_ps1 = root / "waa-signer" / "build.ps1"
        # 常规 Release 更新包已自带预编译 waa-signer.exe（signer_updated=True），无需重编；
        # 仅当缺失 waa-signer.exe 或纯源码更新改动了签名器源码且包内未携带新版 .exe 时才自动隔离编译并清理 .deps。
        need_win_rebuild = build_ps1.is_file() and (
            not win_signer_bin.is_file()
            or (signer_source_updated and not signer_updated)
        )
        if need_win_rebuild and (
            archive_bytes is None or (signer_source_updated and not signer_updated)
        ):
            signer_rebuild_info = _rebuild_windows_signer(root, proxy_url=proxy_url)
            if signer_rebuild_info.get("ok"):
                signer_rebuilt = True
                signer_updated = True
            else:
                return {
                    "ok": False,
                    "protocol_version": UPDATER_PROTOCOL_VERSION,
                    "source": update_source,
                    "channel": resolved_channel,
                    "updated_count": len(updated_files),
                    "signer_source_updated": signer_source_updated,
                    "signer_rebuild": signer_rebuild_info,
                    "error": (
                        f"源码已同步，但自动重编译本地 waa-signer.exe 失败，请手动执行 "
                        f"`install.bat` 后再重启服务。"
                        f"详情: {signer_rebuild_info.get('error') or 'unknown error'}"
                    ),
                }

    if signer_updated:
        signer_check = _verify_signer_binary(root)

    _save_update_state(
        root,
        repo=repo_name,
        branch=branch_name,
        channel=resolved_channel,
        remote=remote,
    )
    return {
        "ok": True,
        "protocol_version": UPDATER_PROTOCOL_VERSION,
        "source": update_source,
        "channel": resolved_channel,
        "bootstrapped": False,
        "repo": repo_name,
        "branch": branch_name,
        "remote": remote,
        "updated_count": len(updated_files),
        "unchanged_count": unchanged_count,
        "skipped_count": len(skipped_files),
        "removed_count": len(removed_files),
        "updated_files": updated_files[:30],
        "removed_files": removed_files[:30],
        "failed_files": failed_files,
        "extension_updated": extension_updated,
        "extension_changed_files": extension_changed_files,
        "deps_updated": deps_updated,
        "deps_changed_files": deps_changed_files,
        "signer_updated": signer_updated,
        "signer_source_updated": signer_source_updated,
        "signer_rebuilt": signer_rebuilt,
        "signer_check": signer_check,
        "in_docker": in_docker,
        "docker_hot_updated": in_docker,
        "docker_supervised": os.getenv("AISTUDIO_DOCKER_SUPERVISED") == "1",
    }


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = argparse.ArgumentParser(description="aistudio-api upstream updater")
    parser.add_argument("action", choices=("check", "apply"))
    parser.add_argument("--root", default="", help="Project root directory")
    parser.add_argument("--repo", default="", help="GitHub owner/repo")
    parser.add_argument("--branch", default="", help="GitHub branch")
    parser.add_argument(
        "--channel",
        default="",
        choices=("", "stable", "beta"),
        help="Release channel: stable or beta",
    )
    parser.add_argument(
        "--timeout", type=float, default=5.0, help="HTTP timeout in seconds"
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Skip extra compare/file-list API call (fast menu badge check)",
    )
    args = parser.parse_args(argv)

    root = Path(args.root).resolve() if args.root else _project_root()
    if args.action == "check":
        res = check_upstream_update(
            root,
            repo=args.repo or None,
            branch=args.branch or None,
            channel=args.channel or None,
            timeout=args.timeout,
            include_files=not args.fast,
        )
    else:
        res = apply_upstream_update(
            root,
            repo=args.repo or None,
            branch=args.branch or None,
            channel=args.channel or None,
        )
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
