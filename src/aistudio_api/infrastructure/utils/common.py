"""Shared utility helpers."""

from __future__ import annotations

import base64
import contextlib
import errno
import json
import os
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

# 仅容器单文件 bind mount 无法 rename 替换时回退原位写入；绝不对 EACCES/EPERM（Windows 文件占用）原位截断 0 字节！
_ATOMIC_REPLACE_FALLBACK_ERRNOS = frozenset(
    {
        errno.EBUSY,
        errno.EXDEV,
    }
)
_RETRYABLE_REPLACE_ERRNOS = frozenset({errno.EACCES, errno.EPERM})
_RETRYABLE_REPLACE_WINERRORS = frozenset({5, 32, 33})
# 6 次指数退避重试，总计 190ms <= 200ms
_REPLACE_RETRY_DELAYS: tuple[float, ...] = (0.005, 0.01, 0.02, 0.035, 0.05, 0.07)


def _is_retryable_replace_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if exc.errno in _RETRYABLE_REPLACE_ERRNOS:
        return True
    return getattr(exc, "winerror", None) in _RETRYABLE_REPLACE_WINERRORS


def _apply_posix_mode(path: Path, mode: int | None) -> None:
    if mode is not None and os.name != "nt":
        with contextlib.suppress(OSError):
            path.chmod(mode)


def _write_file_in_place(
    path: Path,
    content: str,
    *,
    encoding: str = "utf-8",
    mode: int | None = None,
) -> None:
    """容器单文件 bind mount（EBUSY/EXDEV）无法 rename 替换时的原位覆写兜底。"""
    with path.open("w", encoding=encoding) as fh:
        fh.write(content)
        fh.flush()
        with contextlib.suppress(OSError):
            os.fsync(fh.fileno())
    _apply_posix_mode(path, mode)


def atomic_write_text(
    path: Path | str,
    content: str,
    *,
    encoding: str = "utf-8",
    mode: int | None = None,
) -> None:
    """原子写入文本/YAML 文件（同目录唯一临时文件 + fsync + 退避重试 replace；仅 EBUSY/EXDEV 回退原位写入）。"""
    target_path = Path(path).resolve()
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.parent / (
        f".{target_path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
    )
    try:
        if mode is not None and os.name != "nt":
            fd = os.open(
                str(tmp_path),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                mode,
            )
            with os.fdopen(fd, "w", encoding=encoding) as fh:
                fh.write(content)
                fh.flush()
                with contextlib.suppress(OSError):
                    os.fsync(fh.fileno())
            _apply_posix_mode(tmp_path, mode)
        else:
            with tmp_path.open("w", encoding=encoding) as fh:
                fh.write(content)
                fh.flush()
                with contextlib.suppress(OSError):
                    os.fsync(fh.fileno())
            _apply_posix_mode(tmp_path, mode)

        attempt = 0
        while True:
            try:
                tmp_path.replace(target_path)
                break
            except OSError as exc:
                if exc.errno in _ATOMIC_REPLACE_FALLBACK_ERRNOS:
                    with contextlib.suppress(OSError):
                        tmp_path.unlink()
                    _write_file_in_place(
                        target_path, content, encoding=encoding, mode=mode
                    )
                    return
                if _is_retryable_replace_error(exc) and attempt < len(
                    _REPLACE_RETRY_DELAYS
                ):
                    time.sleep(_REPLACE_RETRY_DELAYS[attempt])
                    attempt += 1
                    continue
                raise
        _apply_posix_mode(target_path, mode)
    except Exception:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise


def atomic_write_json(
    path: Path | str,
    data: object,
    *,
    compact: bool = False,
    mode: int | None = None,
) -> None:
    """原子写入 JSON 文件（同目录唯一临时文件 + fsync + 原子替换）。"""
    serialized = (
        json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if compact
        else json.dumps(data, ensure_ascii=False, indent=2)
    )
    atomic_write_text(path, serialized, encoding="utf-8", mode=mode)


def redact_proxy_url(url: str | None) -> str | None:
    """将带鉴权信息的代理 URL（scheme://user:pass@host:port）脱敏为 scheme://***@host:port。"""
    if url is None:
        return None
    text = str(url)
    if not text.strip():
        return text
    if "://" in text:
        try:
            parsed = urlsplit(text)
            if "@" in parsed.netloc:
                _, _, hostport = parsed.netloc.rpartition("@")
                return urlunsplit(
                    (
                        parsed.scheme,
                        f"***@{hostport}",
                        parsed.path,
                        parsed.query,
                        parsed.fragment,
                    )
                )
        except ValueError:
            pass
    if "@" in text:
        _, _, hostport = text.rpartition("@")
        return f"***@{hostport}"
    return text


def extract_outer_json(raw: str) -> list[object]:
    stripped = raw.strip()
    if not stripped:
        return []

    if stripped.startswith(")]}'"):
        stripped = stripped[4:].lstrip()

    try:
        return [json.loads(stripped)]
    except json.JSONDecodeError:
        pass

    results = []
    for line in stripped.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            results.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return results


def decode_base64_images(images: list[dict[str, object]]) -> list[dict[str, object]]:
    decoded = []
    for img in images:
        try:
            data = base64.b64decode(str(img["data"]))
            decoded.append(
                {
                    "mime": str(img.get("mime", "image/jpeg")),
                    "bytes": data,
                    "size": len(data),
                }
            )
        except Exception:
            pass
    return decoded


def mask_email(email: str | None) -> str:
    """对邮箱进行脱敏（如 user123@gmail.com -> u***3@gmail.com）。"""
    if not email or "@" not in email:
        return str(email or "")
    name, _, domain = email.partition("@")
    masked_name = name[0] + "***" if len(name) <= 2 else name[0] + "***" + name[-1]
    return f"{masked_name}@{domain}"
