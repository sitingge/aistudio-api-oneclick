"""从本机浏览器 profile 直接读 Google Cookie（Chrome / Edge DPAPI 及 Firefox cookies.sqlite）。"""

from __future__ import annotations

import base64
import configparser
import contextlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("browser.cookies")

GOOGLE_COOKIE_NAMES = {
    "SID",
    "HSID",
    "SSID",
    "APISID",
    "SAPISID",
    "SIDCC",
    "__Secure-1PSID",
    "__Secure-3PSID",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "__Secure-1PSIDTS",
    "__Secure-3PSIDTS",
    "__Secure-1PSIDCC",
    "__Secure-3PSIDCC",
    "__Secure-1PSIDRTS",
    "__Secure-3PSIDRTS",
    "LSID",
    "__Host-1PLSID",
    "__Host-3PLSID",
}


def _profile_roots() -> list[Path]:
    roots: list[Path] = []
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            roots.append(Path(local) / "Google" / "Chrome" / "User Data")
            roots.append(Path(local) / "Microsoft" / "Edge" / "User Data")
    elif sys.platform == "darwin":
        app_support = Path.home() / "Library" / "Application Support"
        roots.extend(
            [
                app_support / "Google" / "Chrome",
                app_support / "Microsoft Edge",
                app_support / "Chromium",
            ]
        )
    else:
        cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
        roots.extend(
            [
                cfg / "google-chrome",
                cfg / "microsoft-edge",
                cfg / "chromium",
            ]
        )
    return [r for r in roots if r.is_dir()]


def _firefox_app_roots() -> list[Path]:
    roots: list[Path] = []
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            roots.append(Path(appdata) / "Mozilla" / "Firefox")
    elif sys.platform == "darwin":
        roots.append(Path.home() / "Library" / "Application Support" / "Firefox")
    else:
        home = Path.home()
        roots.extend(
            [
                home / ".mozilla" / "firefox",
                home / "snap" / "firefox" / "common" / ".mozilla" / "firefox",
                home / ".var" / "app" / "org.mozilla.firefox" / ".mozilla" / "firefox",
            ]
        )
    return [r for r in roots if r.is_dir()]


def _firefox_profiles() -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for ff_root in _firefox_app_roots():
        ini_path = ff_root / "profiles.ini"
        if ini_path.is_file():
            parser = configparser.RawConfigParser()
            with contextlib.suppress(Exception):
                parser.read(ini_path, encoding="utf-8")
                for section in parser.sections():
                    if not section.lower().startswith("profile"):
                        continue
                    raw_path = (parser.get(section, "Path", fallback="") or "").strip()
                    if not raw_path:
                        continue
                    is_rel = (
                        parser.get(section, "IsRelative", fallback="1") or "1"
                    ).strip()
                    prof_path = (
                        (ff_root / raw_path) if is_rel == "1" else Path(raw_path)
                    )
                    if not prof_path.is_dir():
                        continue
                    prof_name = (
                        parser.get(section, "Name", fallback=prof_path.name)
                        or prof_path.name
                    ).strip()
                    key = str(prof_path.resolve()).lower()
                    if key not in seen:
                        seen.add(key)
                        out.append((prof_name, prof_path))
        profiles_dir = ff_root / "Profiles"
        if profiles_dir.is_dir():
            for entry in sorted(profiles_dir.iterdir()):
                if not entry.is_dir():
                    continue
                key = str(entry.resolve()).lower()
                if key not in seen:
                    seen.add(key)
                    out.append((entry.name, entry))
    return out


def list_browser_profiles() -> list[dict[str, object]]:
    """列出本机可用浏览器 profile（含 Chrome/Edge Cookies 与 Firefox cookies.sqlite 路径）。"""
    rows: list[dict[str, object]] = []
    for root in _profile_roots():
        browser = "edge" if "edge" in str(root).lower() else "chrome"
        for entry in sorted(root.iterdir()):
            if not entry.is_dir():
                continue
            if entry.name != "Default" and not entry.name.startswith("Profile "):
                continue
            for rel in ("Network/Cookies", "Cookies"):
                candidate = entry / rel
                if candidate.is_file():
                    rows.append(
                        {
                            "browser": browser,
                            "profile": entry.name,
                            "path": str(candidate),
                            "size_kb": round(candidate.stat().st_size / 1024, 1),
                        }
                    )
                    break
    for prof_name, prof_path in _firefox_profiles():
        candidate = prof_path / "cookies.sqlite"
        if candidate.is_file():
            rows.append(
                {
                    "browser": "firefox",
                    "profile": prof_name,
                    "path": str(candidate),
                    "size_kb": round(candidate.stat().st_size / 1024, 1),
                }
            )
    return rows


def _dpapi_unprotect(blob: bytes) -> bytes:
    """用 Windows DPAPI 解出 Chrome/Edge 的 AES 主密钥。"""
    if os.name != "nt":
        raise OSError("非 Windows 平台不支持 DPAPI 解密")
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(blob, len(blob))
    blob_in = DATA_BLOB(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise OSError("DPAPI 解密失败")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _load_master_key(profile_root: Path) -> bytes | None:
    local_state = profile_root / "Local State"
    if not local_state.is_file():
        return None
    try:
        data = json.loads(local_state.read_text(encoding="utf-8"))
    except Exception:
        return None
    encrypted_key = data.get("os_crypt", {}).get("encrypted_key")
    if not encrypted_key:
        return None
    raw = base64.b64decode(encrypted_key)
    if raw.startswith(b"DPAPI"):
        raw = raw[5:]
    try:
        return _dpapi_unprotect(raw)
    except Exception as exc:
        logger.debug("读取浏览器主密钥失败: %s", exc)
        return None


def _decrypt_value(encrypted: bytes, master_key: bytes | None) -> str:
    """解密 Chrome v10/v11(AES-GCM) 或旧版 DPAPI 值。"""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except Exception:
        AESGCM = None  # type: ignore[assignment]

    if encrypted[:3] in (b"v10", b"v11") and master_key and AESGCM is not None:
        nonce = encrypted[3:15]
        payload = encrypted[15:]
        try:
            return AESGCM(master_key).decrypt(nonce, payload, None).decode("utf-8")
        except Exception:
            return ""
    if not encrypted[:3].startswith(b"v"):
        try:
            return _dpapi_unprotect(encrypted).decode("utf-8")
        except Exception:
            return ""
    return ""


def _copy_shared(src: Path, dst: Path) -> bool:
    """按共享读方式复制文件（浏览器会独占 Cookies 数据库）。"""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    GENERIC_READ = 0x80000000
    FILE_SHARE_ALL = 0x00000007
    OPEN_EXISTING = 3
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = wintypes.HANDLE
    handle = kernel32.CreateFileW(
        ctypes.c_wchar_p(str(src)),
        GENERIC_READ,
        FILE_SHARE_ALL,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if handle == wintypes.HANDLE(-1).value or handle is None:
        return False
    try:
        chunks = []
        buf = ctypes.create_string_buffer(1024 * 256)
        read = wintypes.DWORD(0)
        while kernel32.ReadFile(handle, buf, len(buf), ctypes.byref(read), None):
            if read.value == 0:
                break
            chunks.append(buf.raw[: read.value])
        dst.write_bytes(b"".join(chunks))
        return True
    finally:
        kernel32.CloseHandle(handle)


def _is_allowed_google_host(host: str | None) -> bool:
    """严格校验 Google Cookie 域名边界，防止 evilgoogle.com 等后缀伪造匹配。"""
    cleaned = str(host or "").strip().lower()
    if not cleaned:
        return False
    bare = cleaned.lstrip(".")
    return bare == "google.com" or bare.endswith(".google.com")


def _is_preferred_google_subhost(host: str | None) -> bool:
    bare = str(host or "").strip().lower().lstrip(".")
    return bare in ("aistudio.google.com", "accounts.google.com")


def _sqlite_readonly_uri(db_path: Path) -> str:
    """使用 RFC 3986 百分比转义构造 SQLite 只读 URI，防止路径含 #/?/% 时打开失败。"""
    return f"{db_path.resolve().as_uri()}?mode=ro"


def _read_firefox_google_cookies(db_path: Path) -> dict[str, str]:
    """从 Firefox cookies.sqlite 读取 Google 登录 Cookie（Firefox Cookie 明文存储，无需 DPAPI 解密）。"""
    tmpdir = tempfile.mkdtemp(prefix="ff-cookies-")
    tmp_db = Path(tmpdir) / "cookies.sqlite"
    try:
        copied = False
        if os.name == "nt":
            copied = _copy_shared(db_path, tmp_db)
        if not copied:
            shutil.copy2(db_path, tmp_db)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(db_path) + suffix)
            if sidecar.is_file():
                if os.name == "nt":
                    if not _copy_shared(sidecar, Path(str(tmp_db) + suffix)):
                        with contextlib.suppress(Exception):
                            shutil.copy2(sidecar, Path(str(tmp_db) + suffix))
                else:
                    with contextlib.suppress(Exception):
                        shutil.copy2(sidecar, Path(str(tmp_db) + suffix))
        conn = sqlite3.connect(_sqlite_readonly_uri(tmp_db), uri=True)
        try:
            rows = conn.execute(
                "SELECT host, name, value FROM moz_cookies "
                "WHERE lower(host) = 'google.com' OR lower(host) LIKE '%.google.com'"
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("读取 Firefox cookies.sqlite 失败: %s", exc)
        return {}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    result: dict[str, str] = {}
    for host, name, value in rows:
        if name not in GOOGLE_COOKIE_NAMES or not value:
            continue
        host_str = str(host or "")
        if not _is_allowed_google_host(host_str):
            continue
        if name in result and _is_preferred_google_subhost(host_str):
            result[name] = str(value)
        else:
            result.setdefault(name, str(value))
    return result


def read_google_cookies_from_profile(cookies_db: str | Path) -> dict[str, str]:
    """从浏览器 Cookies 数据库读取指定域名的 Google 登录 Cookie（兼容 Chrome / Edge / Firefox）。

    直接读会被浏览器占用锁住，所以先复制到临时文件再读。
    """
    db_path = Path(cookies_db)
    if not db_path.is_file():
        return {}
    if db_path.name.lower() == "cookies.sqlite":
        return _read_firefox_google_cookies(db_path)
    profile_root = (
        db_path.parent.parent.parent
        if db_path.parent.name.lower() == "network"
        else db_path.parent.parent
    )
    master_key = _load_master_key(profile_root)
    tmpdir = tempfile.mkdtemp(prefix="cookies-")
    tmp_db = Path(tmpdir) / "Cookies"
    try:
        copied = False
        if os.name == "nt":
            copied = _copy_shared(db_path, tmp_db)
        if not copied:
            if os.name == "nt":
                logger.debug("共享读打开失败: %s", db_path)
                return {}
            shutil.copy2(db_path, tmp_db)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(db_path) + suffix)
            if sidecar.is_file():
                if os.name == "nt":
                    _copy_shared(sidecar, Path(str(tmp_db) + suffix))
                else:
                    with contextlib.suppress(Exception):
                        shutil.copy2(sidecar, Path(str(tmp_db) + suffix))
        conn = sqlite3.connect(_sqlite_readonly_uri(tmp_db), uri=True)
        try:
            rows = conn.execute(
                "SELECT host_key, name, encrypted_value, value FROM cookies "
                "WHERE lower(host_key) = 'google.com' OR lower(host_key) LIKE '%.google.com'"
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("读取浏览器 Cookie 数据库失败: %s", exc)
        return {}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    result: dict[str, str] = {}
    for host_key, name, encrypted_value, plain in rows:
        if name not in GOOGLE_COOKIE_NAMES:
            continue
        host_str = str(host_key or "")
        if not _is_allowed_google_host(host_str):
            continue
        value = plain or _decrypt_value(bytes(encrypted_value or b""), master_key)
        if not value:
            continue
        # 仅允许受信任的 aistudio/accounts 子域覆盖 .google.com
        if name in result and _is_preferred_google_subhost(host_str):
            result[name] = value
        else:
            result.setdefault(name, value)
    return result


def pick_profile_with_login() -> tuple[dict[str, str], dict[str, object] | None]:
    """在所有浏览器 profile 里找一份带 SAPISID 的 Google 登录 Cookie。"""
    for profile in list_browser_profiles():
        cookies = read_google_cookies_from_profile(str(profile["path"]))
        if cookies.get("SAPISID") and cookies.get("SID"):
            logger.info(
                "从 %s/%s 读到 Google Cookie: %d 项",
                profile["browser"],
                profile["profile"],
                len(cookies),
            )
            return cookies, profile
    return {}, None


__all__ = [
    "GOOGLE_COOKIE_NAMES",
    "list_browser_profiles",
    "pick_profile_with_login",
    "read_google_cookies_from_profile",
]
