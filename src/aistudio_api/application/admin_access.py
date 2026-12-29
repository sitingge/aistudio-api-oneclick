"""后台登录与密钥管理 IP 黑白名单 + 审批申请流（仅限制后台管理，不影响对外 API 对话）。

核心特性：
1. 独立持久化至 ``data/admin_access.json``（原子写入），不污染 ``config.yaml``，避免审批访问触发配置冲突。
2. 支持三种模式：
   - ``off``：关闭名单限制（默认，保持老用户开箱体验）；
   - ``whitelist``：仅白名单放行（未授权 IP 被 403 拦截并可提交访问申请进入待审批列表，管理员一键同意或拉黑）；
   - ``blacklist``：仅拦截黑名单 IP/网段，其余放行。
3. 支持精确 IP（IPv4/IPv6）与 CIDR 网段（如 ``192.168.1.0/24``、``10.0.0.0/8``），黑名单优先级始终高于白名单。
4. 防锁死机制：
   - 默认开启 ``always_allow_localhost=True``，本机 ``127.0.0.1`` 始终放行且禁止加入黑名单；
   - 从非本机 IP 开启白名单模式时，自动把当前管理员 IP 写入白名单，避免把自己锁在后台外。
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import threading
import time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from aistudio_api.config import resolve_data_dir
from aistudio_api.infrastructure.utils.activity_log import (
    UNKNOWN_CLIENT_IP,
    normalize_client_ip,
)
from aistudio_api.infrastructure.utils.common import (
    atomic_write_json,
    atomic_write_text,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("admin.access")

AccessMode = Literal["off", "whitelist", "blacklist"]
ListType = Literal["whitelist", "blacklist"]
PendingAction = Literal["approve", "blacklist", "dismiss"]

_VALID_MODES: frozenset[str] = frozenset({"off", "whitelist", "blacklist"})
_MAX_PENDING_ENTRIES = 100
_MAX_RULES_PER_LIST = 500
_PBKDF2_ITERATIONS = 200_000
_VERIFY_CACHE_KEY = secrets.token_bytes(32)
MIN_PASSWORD_LENGTH = 8
_COMMON_PASSWORDS: frozenset[str] = frozenset(
    {
        "12345678",
        "123456789",
        "1234567890",
        "0123456789",
        "87654321",
        "11223344",
        "123123123",
        "password",
        "password1",
        "password123",
        "qwertyuiop",
        "qwerty123",
        "qwer1234",
        "1qaz2wsx",
        "asdfghjkl",
        "abc12345",
        "abcd1234",
        "a1234567",
        "a12345678",
        "admin123",
        "admin888",
        "admin1234",
        "admin123456",
        "aistudio",
        "aistudio123",
        "iloveyou",
        "woaini1314",
    }
)


def validate_new_password(password: str) -> None:
    """校验新设置的后台密码强度（只约束新密码，不影响已在使用的旧密码）。"""
    if len(password) > 128:
        raise ValueError("后台登录密码长度不能超过 128 个字符")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"后台登录密码至少需要 {MIN_PASSWORD_LENGTH} 位")
    if password.lower() in _COMMON_PASSWORDS or len(set(password)) <= 2:
        raise ValueError("这个密码太常见，很容易被猜中，请换一个")
    try:
        password.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("密码包含无法识别的字符，请重新输入") from exc


def _compare_secret_str(candidate: str, expected: str) -> bool:
    """支持中文及任意 Unicode 字符的常量时间比较（兼容 latin-1 解码的 UTF-8 请求头）。"""
    expected_bytes = expected.encode("utf-8")
    if secrets.compare_digest(candidate.encode("utf-8"), expected_bytes):
        return True
    try:
        if secrets.compare_digest(candidate.encode("latin-1"), expected_bytes):
            return True
    except UnicodeEncodeError:
        pass
    return False


def _candidate_password_bytes(token: str) -> list[bytes]:
    out = [token.encode("utf-8")]
    try:
        latin = token.encode("latin-1")
        if latin != out[0]:
            out.append(latin)
    except UnicodeEncodeError:
        pass
    return out


def _hash_password_pbkdf2(
    password: str, salt_hex: str, iterations: int = _PBKDF2_ITERATIONS
) -> str:
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt_hex),
        max(10_000, int(iterations)),
    )
    return dk.hex()


def _to_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _utc_now_str() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


def normalize_ip_or_cidr(raw: str) -> str:
    """校验并规范化单个 IP 或 CIDR 网段，无效时抛出 ValueError。"""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("IP 或网段不能为空")
    if "/" in text:
        try:
            net = ipaddress.ip_network(text, strict=False)
        except ValueError as exc:
            raise ValueError(f"无效的 CIDR 网段格式: {text}") from exc
        if isinstance(net, ipaddress.IPv6Network) and net.prefixlen == 128:
            mapped = net.network_address.ipv4_mapped
            if mapped is not None:
                return str(mapped)
            if net.network_address.is_loopback:
                return "127.0.0.1"
        return str(net)
    norm = normalize_client_ip(text)
    if not norm:
        raise ValueError(f"无效的 IP 地址: {text}")
    try:
        ipaddress.ip_address(norm)
    except ValueError as exc:
        raise ValueError(f"无效的 IP 地址格式: {text}") from exc
    return norm


def _ip_matches_rule(client_ip: str, rule_ip: str) -> bool:
    """判断规范化后的 client_ip 是否命中精确 IP 或 CIDR 网段规则。"""
    if not client_ip or not rule_ip:
        return False
    if client_ip == rule_ip:
        return True
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    try:
        if "/" in rule_ip:
            net = ipaddress.ip_network(rule_ip, strict=False)
            return addr.version == net.version and addr in net
        target = ipaddress.ip_address(rule_ip)
        return addr == target
    except ValueError:
        return False


def _is_localhost_ip(ip: str | None) -> bool:
    if not ip:
        return False
    norm = normalize_client_ip(ip)
    if not norm:
        return False
    if norm == "127.0.0.1":
        return True
    try:
        return ipaddress.ip_address(norm).is_loopback
    except ValueError:
        return False


class AdminAccessStore:
    """线程安全的后台 IP 黑白名单与待审批队列存储。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._loaded_path: str | None = None
        self._loaded_mtime: float = -1.0
        self._state: dict[str, Any] = self._default_state()
        self._disk_broken = False
        self._corrupted: str | None = None
        self._verify_cache: dict[bytes, bool] = {}

    @staticmethod
    def _default_state() -> dict[str, Any]:
        return {
            "mode": "off",
            "always_allow_localhost": True,
            "whitelist": [],
            "blacklist": [],
            "pending": [],
            "web_password": None,
        }

    @staticmethod
    def _file_path() -> Path:
        return resolve_data_dir() / "admin_access.json"

    @classmethod
    def _sanitize_state(cls, raw: Any) -> dict[str, Any]:
        base = cls._default_state()
        if not isinstance(raw, dict):
            return base
        mode = str(raw.get("mode") or "off").strip().lower()
        base["mode"] = mode if mode in _VALID_MODES else "off"
        base["always_allow_localhost"] = (
            True
            if raw.get("always_allow_localhost") is None
            else bool(raw.get("always_allow_localhost"))
        )

        for key in ("whitelist", "blacklist"):
            seen: set[str] = set()
            items: list[dict[str, Any]] = []
            raw_list = raw.get(key)
            if isinstance(raw_list, list):
                for entry in raw_list:
                    if isinstance(entry, str):
                        raw_ip, note, added_at, added_by = entry, "", "", ""
                    elif isinstance(entry, dict):
                        raw_ip = str(entry.get("ip") or "")
                        note = str(entry.get("note") or "").strip()[:120]
                        added_at = str(entry.get("added_at") or "").strip()
                        added_by = str(entry.get("added_by_ip") or "").strip()[:64]
                    else:
                        continue
                    try:
                        norm_ip = normalize_ip_or_cidr(raw_ip)
                    except ValueError:
                        continue
                    if norm_ip in seen:
                        continue
                    seen.add(norm_ip)
                    items.append(
                        {
                            "ip": norm_ip,
                            "note": note,
                            "added_at": added_at,
                            "added_by_ip": added_by,
                        }
                    )
            base[key] = items[:_MAX_RULES_PER_LIST]

        seen_pending: set[str] = set()
        pending_items: list[dict[str, Any]] = []
        raw_pending = raw.get("pending")
        if isinstance(raw_pending, list):
            for entry in raw_pending:
                if not isinstance(entry, dict):
                    continue
                norm_ip = normalize_client_ip(str(entry.get("ip") or ""))
                if not norm_ip or norm_ip in seen_pending:
                    continue
                seen_pending.add(norm_ip)
                pending_items.append(
                    {
                        "ip": norm_ip,
                        "note": str(entry.get("note") or "").strip()[:120],
                        "user_agent": str(entry.get("user_agent") or "").strip()[:200],
                        "first_seen_at": str(entry.get("first_seen_at") or "").strip(),
                        "last_seen_at": str(entry.get("last_seen_at") or "").strip(),
                        "attempts": max(1, _to_int(entry.get("attempts"), 1)),
                        "last_path": str(entry.get("last_path") or "").strip()[:120],
                    }
                )
        base["pending"] = pending_items[:_MAX_PENDING_ENTRIES]
        raw_pwd = raw.get("web_password")
        if isinstance(raw_pwd, dict):
            h = str(raw_pwd.get("hash") or "").strip()
            s = str(raw_pwd.get("salt") or "").strip()
            try:
                iters = int(raw_pwd.get("iterations") or _PBKDF2_ITERATIONS)
            except (TypeError, ValueError):
                iters = _PBKDF2_ITERATIONS
            if h and s:
                try:
                    bytes.fromhex(h)
                    bytes.fromhex(s)
                    base["web_password"] = {
                        "hash": h,
                        "salt": s,
                        "iterations": max(10_000, min(1_000_000, iters)),
                        "updated_at": str(raw_pwd.get("updated_at") or "").strip(),
                        "updated_by_ip": str(
                            raw_pwd.get("updated_by_ip") or ""
                        ).strip()[:64],
                    }
                except ValueError:
                    base["web_password"] = None
        return base

    def _ensure_loaded_locked(self) -> None:
        path = self._file_path()
        path_key = str(path.resolve())
        try:
            mtime = path.stat().st_mtime if path.is_file() else -1.0
        except OSError:
            mtime = -1.0
        if self._loaded_path == path_key and self._loaded_mtime == mtime:
            return
        same_path = self._loaded_path == path_key
        self._loaded_path = path_key
        self._loaded_mtime = mtime
        if not path.is_file():
            self._state = self._default_state()
            self._disk_broken = False
            self._corrupted = None
            return
        try:
            # utf-8-sig：兼容用记事本手改后带 BOM 的文件
            parsed = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(parsed, dict):
                raise ValueError("顶层必须是对象")
            state = self._sanitize_state(parsed)
            if parsed.get("web_password") and state["web_password"] is None:
                raise ValueError("web_password 字段不完整")
            self._state = state
            self._disk_broken = False
            self._corrupted = None
        except Exception as exc:
            # 文件损坏时绝不能退回“没有密码、没有名单”的默认状态，否则等于把后台敞开
            self._disk_broken = True
            if same_path and self._corrupted is None:
                logger.error(
                    "admin_access.json 已损坏，继续使用内存中的上一份有效配置: %s", exc
                )
                return
            logger.error(
                "admin_access.json 已损坏且没有可用的上一份配置，后台已锁定: %s", exc
            )
            self._state = self._default_state()
            self._corrupted = str(exc)

    def is_corrupted(self) -> bool:
        """配置文件损坏且无法恢复：此时不知道是否设过密码，必须按“已设密码”处理。"""
        with self._lock:
            self._ensure_loaded_locked()
            return self._corrupted is not None

    def _save_locked(self) -> None:
        path = self._file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if self._disk_broken and path.is_file():
            backup = path.with_name(f"{path.name}.broken-{int(time.time())}")
            with contextlib.suppress(OSError):
                path.replace(backup)
                logger.warning("已把损坏的 admin_access.json 备份为 %s", backup.name)
        atomic_write_json(path, self._state, mode=0o600)
        self._disk_broken = False
        self._corrupted = None
        self._loaded_path = str(path.resolve())
        try:
            self._loaded_mtime = path.stat().st_mtime
        except OSError:
            self._loaded_mtime = -1.0

    def get_snapshot(self, current_ip: str | None = None) -> dict[str, Any]:
        with self._lock:
            self._ensure_loaded_locked()
            return {
                "mode": self._state["mode"],
                "always_allow_localhost": bool(self._state["always_allow_localhost"]),
                "current_ip": normalize_client_ip(current_ip) or "",
                "whitelist": [dict(x) for x in self._state["whitelist"]],
                "blacklist": [dict(x) for x in self._state["blacklist"]],
                "pending": [dict(x) for x in self._state["pending"]],
                "password_status": self.get_password_status(),
            }

    def has_ui_password(self) -> bool:
        with self._lock:
            self._ensure_loaded_locked()
            pwd = self._state.get("web_password")
            return bool(isinstance(pwd, dict) and pwd.get("hash") and pwd.get("salt"))

    def verify_ui_password(self, token: str | None) -> bool:
        if not token or len(token) > 128:
            return False
        with self._lock:
            self._ensure_loaded_locked()
            pwd = self._state.get("web_password")
            if not isinstance(pwd, dict):
                return False
            expected_hex = str(pwd.get("hash") or "")
            salt_hex = str(pwd.get("salt") or "")
            iterations = int(pwd.get("iterations") or _PBKDF2_ITERATIONS)
            if not expected_hex or not salt_hex:
                return False
            # 控制台每隔几秒轮询多个接口，逐次跑 20 万轮 PBKDF2 会白白占满 CPU，因此按“密码 + 当前哈希”缓存结果；
            # 键用进程内随机密钥做 HMAC，不在内存里留明文；换密码后哈希变化，旧缓存自动失效
            fingerprint = hmac.new(
                _VERIFY_CACHE_KEY,
                f"{salt_hex}|{expected_hex}|{token}".encode("utf-8", "surrogatepass"),
                "sha256",
            ).digest()
            cached = self._verify_cache.get(fingerprint)
        if cached is not None:
            return cached
        try:
            salt_bytes = bytes.fromhex(salt_hex)
            expected_bytes = bytes.fromhex(expected_hex)
        except ValueError:
            return False
        ok = any(
            secrets.compare_digest(
                hashlib.pbkdf2_hmac(
                    "sha256", cand, salt_bytes, max(10_000, iterations)
                ),
                expected_bytes,
            )
            for cand in _candidate_password_bytes(token)
        )
        with self._lock:
            while len(self._verify_cache) >= 256:
                self._verify_cache.pop(next(iter(self._verify_cache)))
            self._verify_cache[fingerprint] = ok
        return ok

    def get_password_status(self) -> dict[str, Any]:
        from aistudio_api.config import settings

        env_pwd = (settings.web_password or "").strip()
        if env_pwd:
            return {
                "auth_enabled": True,
                "source": "env",
                "can_edit_in_ui": False,
                "updated_at": "",
                "updated_by_ip": "",
            }
        with self._lock:
            self._ensure_loaded_locked()
            pwd = self._state.get("web_password")
            if isinstance(pwd, dict) and pwd.get("hash") and pwd.get("salt"):
                return {
                    "auth_enabled": True,
                    "source": "ui",
                    "can_edit_in_ui": True,
                    "updated_at": str(pwd.get("updated_at") or ""),
                    "updated_by_ip": str(pwd.get("updated_by_ip") or ""),
                }
        return {
            "auth_enabled": False,
            "source": "none",
            "can_edit_in_ui": True,
            "updated_at": "",
            "updated_by_ip": "",
        }

    def set_ui_password(
        self,
        *,
        new_password: str,
        current_password: str | None = None,
        operator_ip: str | None = None,
    ) -> dict[str, Any]:
        from aistudio_api.config import settings

        if (settings.web_password or "").strip():
            raise ValueError(
                "当前登录密码由环境变量 AISTUDIO_WEB_PASSWORD 托管，如需在网页端修改请先取消该环境变量"
            )
        clean_new = str(new_password or "").strip()
        if clean_new:
            validate_new_password(clean_new)
        norm_op = normalize_client_ip(operator_ip) or ""

        with self._lock:
            self._ensure_loaded_locked()
            if self.has_ui_password() and (
                not current_password or not self.verify_ui_password(current_password)
            ):
                raise PermissionError("当前后台登录密码不正确")
            if not clean_new:
                self._state["web_password"] = None
                self._save_locked()
                logger.info(
                    "已清除网页端自定义后台登录密码（恢复免密进入）, operator_ip=%s",
                    norm_op or "-",
                )
            else:
                salt_hex = secrets.token_hex(16)
                hash_hex = _hash_password_pbkdf2(
                    clean_new, salt_hex, _PBKDF2_ITERATIONS
                )
                self._state["web_password"] = {
                    "hash": hash_hex,
                    "salt": salt_hex,
                    "iterations": _PBKDF2_ITERATIONS,
                    "updated_at": _utc_now_str(),
                    "updated_by_ip": norm_op,
                }
                self._save_locked()
                logger.info(
                    "已更新网页端自定义后台登录密码, operator_ip=%s", norm_op or "-"
                )
            # 密码已由管理员改过，自动生成的初始密码文件不再有用
            with contextlib.suppress(OSError):
                (resolve_data_dir() / INITIAL_PASSWORD_FILENAME).unlink(missing_ok=True)
            return self.get_password_status()

    def evaluate(self, raw_ip: str | None) -> dict[str, Any]:
        """判定指定 IP 是否允许访问后台管理与创建密钥。"""
        client_ip = normalize_client_ip(raw_ip) or ""
        with self._lock:
            self._ensure_loaded_locked()
            mode: str = self._state["mode"]
            allow_local = bool(self._state["always_allow_localhost"])
            is_pending = any(p["ip"] == client_ip for p in self._state["pending"])

            if allow_local and _is_localhost_ip(client_ip):
                return {
                    "allowed": True,
                    "mode": mode,
                    "code": "ok",
                    "reason": "localhost",
                    "message": "本机访问已自动放行",
                    "client_ip": client_ip or "127.0.0.1",
                    "can_request_approval": False,
                    "is_pending": False,
                }

            if mode == "off":
                return {
                    "allowed": True,
                    "mode": mode,
                    "code": "ok",
                    "reason": "off",
                    "message": "后台 IP 黑白名单未开启",
                    "client_ip": client_ip,
                    "can_request_approval": False,
                    "is_pending": False,
                }

            # 黑名单优先级始终高于白名单（纵深防御）
            if any(
                _ip_matches_rule(client_ip, r["ip"]) for r in self._state["blacklist"]
            ):
                return {
                    "allowed": False,
                    "mode": mode,
                    "code": "admin_ip_blacklisted",
                    "reason": "blacklisted",
                    "message": f"当前 IP ({client_ip or 'unknown'}) 已被管理员加入黑名单，禁止访问后台与创建密钥",
                    "client_ip": client_ip,
                    "can_request_approval": False,
                    "is_pending": False,
                }

            if mode == "blacklist":
                return {
                    "allowed": True,
                    "mode": mode,
                    "code": "ok",
                    "reason": "not_blacklisted",
                    "message": "当前 IP 未命中黑名单",
                    "client_ip": client_ip,
                    "can_request_approval": False,
                    "is_pending": False,
                }

            # mode == "whitelist"
            if any(
                _ip_matches_rule(client_ip, r["ip"]) for r in self._state["whitelist"]
            ):
                return {
                    "allowed": True,
                    "mode": mode,
                    "code": "ok",
                    "reason": "whitelisted",
                    "message": "当前 IP 已在管理员白名单中",
                    "client_ip": client_ip,
                    "can_request_approval": False,
                    "is_pending": False,
                }

            identified = bool(client_ip) and client_ip != UNKNOWN_CLIENT_IP
            return {
                "allowed": False,
                "mode": mode,
                "code": "admin_ip_not_whitelisted",
                "reason": "not_whitelisted",
                "message": (
                    f"后台已开启白名单保护，当前 IP ({client_ip}) 尚未获得管理员同意，"
                    "可提交访问申请等待管理员放行"
                    if identified
                    else "后台已开启白名单保护，但反向代理没有传来访客的真实 IP（X-Forwarded-For），"
                    "无法判断是否在白名单中。请在服务器本机用 http://127.0.0.1 打开后台，或修正反向代理配置。"
                ),
                "client_ip": client_ip,
                "can_request_approval": identified,
                "is_pending": is_pending,
            }

    def record_pending_request(
        self,
        raw_ip: str | None,
        *,
        note: str = "",
        user_agent: str = "",
        path: str = "",
    ) -> dict[str, Any] | None:
        """将未授权访问的陌生 IP 记录或更新至待审批列表（黑名单/已白名单/本机不入队）。"""
        client_ip = normalize_client_ip(raw_ip)
        # 来源不明的请求无法按 IP 放行，记进待审批列表也没有意义
        if not client_ip or client_ip == UNKNOWN_CLIENT_IP:
            return None
        clean_note = str(note or "").strip()[:120]
        clean_ua = str(user_agent or "").strip()[:200]
        clean_path = str(path or "").strip()[:120]

        with self._lock:
            self._ensure_loaded_locked()
            if self._state["mode"] != "whitelist":
                return None
            if self._state["always_allow_localhost"] and _is_localhost_ip(client_ip):
                return None
            if any(
                _ip_matches_rule(client_ip, r["ip"]) for r in self._state["blacklist"]
            ):
                return None
            if any(
                _ip_matches_rule(client_ip, r["ip"]) for r in self._state["whitelist"]
            ):
                return None

            now_str = _utc_now_str()
            pending: list[dict[str, Any]] = self._state["pending"]
            for entry in pending:
                if entry["ip"] == client_ip:
                    prev_last = str(entry.get("last_seen_at") or "")
                    prev_note = str(entry.get("note") or "")
                    entry["last_seen_at"] = now_str
                    entry["attempts"] = int(entry.get("attempts") or 1) + 1
                    note_changed = bool(clean_note and clean_note != prev_note)
                    if clean_note:
                        entry["note"] = clean_note
                    if clean_ua:
                        entry["user_agent"] = clean_ua
                    if clean_path:
                        entry["last_path"] = clean_path
                    # 写盘节流：同一待审批 IP 在 60 秒内重复触发且未更新备注时，仅更新内存计数，避免 /auth/check 刷盘放大
                    should_flush = note_changed or not prev_last
                    if not should_flush and prev_last:
                        try:
                            prev_dt = datetime.fromisoformat(
                                prev_last.replace("Z", "+00:00")
                            )
                            if (datetime.now(UTC) - prev_dt).total_seconds() >= 60.0:
                                should_flush = True
                        except Exception:
                            should_flush = True
                    if should_flush:
                        self._save_locked()
                    return dict(entry)

            new_entry = {
                "ip": client_ip,
                "note": clean_note,
                "user_agent": clean_ua,
                "first_seen_at": now_str,
                "last_seen_at": now_str,
                "attempts": 1,
                "last_path": clean_path,
            }
            pending.insert(0, new_entry)
            if len(pending) > _MAX_PENDING_ENTRIES:
                del pending[_MAX_PENDING_ENTRIES:]
            self._save_locked()
            logger.info(
                "收到新的后台访问待审批 IP: ip=%s, note=%s, path=%s",
                client_ip,
                clean_note or "-",
                clean_path or "-",
            )
            return dict(new_entry)

    def update_settings(
        self,
        *,
        mode: str | None = None,
        always_allow_localhost: bool | None = None,
        operator_ip: str | None = None,
    ) -> dict[str, Any]:
        norm_op = normalize_client_ip(operator_ip)
        with self._lock:
            self._ensure_loaded_locked()
            target_mode = (
                self._state["mode"] if mode is None else str(mode).strip().lower()
            )
            if target_mode == "whitelist" and norm_op == UNKNOWN_CLIENT_IP:
                # 反代没有传来源 IP 时所有人看起来都一样：既认不出管理员自己，也认不出别人
                raise ValueError(
                    "无法识别您的来源 IP（反向代理没有传 X-Forwarded-For），"
                    "现在开启白名单会把您自己锁在外面。请先按文档配置反向代理，再开启白名单。"
                )
            if mode is not None:
                m = str(mode).strip().lower()
                if m not in _VALID_MODES:
                    raise ValueError("模式必须是 off、whitelist 或 blacklist")
                self._state["mode"] = m
            if always_allow_localhost is not None:
                self._state["always_allow_localhost"] = bool(always_allow_localhost)

            # 防锁死保护：从非本机 IP 切换为白名单模式（或关闭本机免检）时，自动把当前操作者 IP 加入白名单
            if self._state["mode"] == "whitelist" and norm_op:
                need_auto_add = not (
                    self._state["always_allow_localhost"] and _is_localhost_ip(norm_op)
                )
                if need_auto_add:
                    already_wl = any(
                        _ip_matches_rule(norm_op, r["ip"])
                        for r in self._state["whitelist"]
                    )
                    if not already_wl:
                        try:
                            valid_op = normalize_ip_or_cidr(norm_op)
                            # 若误在黑名单中先移出，防止立刻把自己锁死
                            self._state["blacklist"] = [
                                r
                                for r in self._state["blacklist"]
                                if r["ip"] != valid_op
                            ]
                            self._state["pending"] = [
                                p for p in self._state["pending"] if p["ip"] != valid_op
                            ]
                            self._state["whitelist"].insert(
                                0,
                                {
                                    "ip": valid_op,
                                    "note": "开启白名单时自动放行当前管理员 IP",
                                    "added_at": _utc_now_str(),
                                    "added_by_ip": valid_op,
                                },
                            )
                        except ValueError:
                            pass

            self._save_locked()
            logger.info(
                "更新后台访问黑白名单设置: mode=%s, always_allow_localhost=%s, operator_ip=%s",
                self._state["mode"],
                self._state["always_allow_localhost"],
                norm_op or "-",
            )
            return self.get_snapshot(current_ip=norm_op)

    def add_rule(
        self,
        *,
        list_type: ListType,
        ip_or_cidr: str,
        note: str = "",
        operator_ip: str | None = None,
    ) -> dict[str, Any]:
        if list_type not in ("whitelist", "blacklist"):
            raise ValueError("list_type 必须是 whitelist 或 blacklist")
        norm_rule = normalize_ip_or_cidr(ip_or_cidr)
        clean_note = str(note or "").strip()[:120]
        norm_op = normalize_client_ip(operator_ip) or ""

        with self._lock:
            self._ensure_loaded_locked()
            if (
                list_type == "blacklist"
                and self._state["always_allow_localhost"]
                and _ip_matches_rule("127.0.0.1", norm_rule)
            ):
                raise ValueError(
                    "已开启「本机 127.0.0.1 始终放行」防锁死保护，不能将本机加入黑名单"
                )
            if (
                list_type == "blacklist"
                and norm_op
                and _ip_matches_rule(norm_op, norm_rule)
            ):
                raise ValueError(f"不能将您当前正在使用的 IP ({norm_op}) 加入黑名单")

            opposite: ListType = (
                "blacklist" if list_type == "whitelist" else "whitelist"
            )
            # 从对立名单和待审批队列移除同项，防止冲突
            self._state[opposite] = [
                r for r in self._state[opposite] if r["ip"] != norm_rule
            ]
            self._state["pending"] = [
                p
                for p in self._state["pending"]
                if not _ip_matches_rule(p["ip"], norm_rule)
            ]

            target_list: list[dict[str, Any]] = self._state[list_type]
            now_str = _utc_now_str()
            updated = False
            for item in target_list:
                if item["ip"] == norm_rule:
                    if clean_note:
                        item["note"] = clean_note
                    item["added_at"] = now_str
                    item["added_by_ip"] = norm_op
                    updated = True
                    break
            if not updated:
                if len(target_list) >= _MAX_RULES_PER_LIST:
                    raise ValueError(f"单列表最多支持 {_MAX_RULES_PER_LIST} 条规则")
                target_list.insert(
                    0,
                    {
                        "ip": norm_rule,
                        "note": clean_note,
                        "added_at": now_str,
                        "added_by_ip": norm_op,
                    },
                )

            self._save_locked()
            logger.info(
                "添加后台访问规则: list=%s, rule=%s, note=%s, operator_ip=%s",
                list_type,
                norm_rule,
                clean_note or "-",
                norm_op or "-",
            )
            return self.get_snapshot(current_ip=norm_op)

    def remove_rule(
        self,
        *,
        list_type: ListType,
        ip_or_cidr: str,
        operator_ip: str | None = None,
    ) -> dict[str, Any]:
        if list_type not in ("whitelist", "blacklist"):
            raise ValueError("list_type 必须是 whitelist 或 blacklist")
        raw_clean = str(ip_or_cidr or "").strip()
        try:
            norm_rule = normalize_ip_or_cidr(raw_clean)
        except ValueError:
            norm_rule = raw_clean
        norm_op = normalize_client_ip(operator_ip) or ""

        with self._lock:
            self._ensure_loaded_locked()
            target_list: list[dict[str, Any]] = self._state[list_type]
            remaining = [
                r for r in target_list if r["ip"] != norm_rule and r["ip"] != raw_clean
            ]
            # 防锁死保护：在白名单模式下移除自己当前非本机 IP 时拒绝
            if (
                list_type == "whitelist"
                and self._state["mode"] == "whitelist"
                and norm_op
                and not (
                    self._state["always_allow_localhost"] and _is_localhost_ip(norm_op)
                )
                and not any(_ip_matches_rule(norm_op, r["ip"]) for r in remaining)
            ):
                raise ValueError(
                    f"当前处于白名单模式，不能移除您正在使用的 IP ({norm_op})，否则会把自己锁在后台外"
                )
            self._state[list_type] = remaining
            self._save_locked()
            logger.info(
                "移除后台访问规则: list=%s, rule=%s, operator_ip=%s",
                list_type,
                norm_rule,
                norm_op or "-",
            )
            return self.get_snapshot(current_ip=norm_op)

    def decide_pending(
        self,
        *,
        ip: str,
        action: PendingAction,
        note: str | None = None,
        operator_ip: str | None = None,
    ) -> dict[str, Any]:
        if action not in ("approve", "blacklist", "dismiss"):
            raise ValueError("action 必须是 approve、blacklist 或 dismiss")
        norm_ip = normalize_ip_or_cidr(ip)
        norm_op = normalize_client_ip(operator_ip) or ""

        with self._lock:
            self._ensure_loaded_locked()
            existing_pending = next(
                (p for p in self._state["pending"] if p["ip"] == norm_ip), None
            )
            effective_note = (
                note.strip()[:120]
                if note is not None and note.strip()
                else (
                    str(existing_pending.get("note") or "") if existing_pending else ""
                )
            )
            self._state["pending"] = [
                p for p in self._state["pending"] if p["ip"] != norm_ip
            ]
            if action == "dismiss":
                self._save_locked()
                logger.info(
                    "忽略后台待审批 IP: ip=%s, operator_ip=%s",
                    norm_ip,
                    norm_op or "-",
                )
                return self.get_snapshot(current_ip=norm_op)

            target_list: ListType = "whitelist" if action == "approve" else "blacklist"
            return self.add_rule(
                list_type=target_list,
                ip_or_cidr=norm_ip,
                note=effective_note
                or ("审批通过" if action == "approve" else "审批拒绝并拉黑"),
                operator_ip=norm_op,
            )


class AuthRateLimiter:
    """后台密码防爆破与申请接口限速器。

    只统计“不同的错误密码”：同一个错误密码反复出现（浏览器扩展、旧标签页、旧脚本拿着过期密码轮询）只算一次，
    没带密码的请求不算，因此不会把密码正确的管理员一起锁在外面；真正的猜密码每次都不同，照样会被锁。
    """

    _WINDOW_SECONDS = 600.0
    _MAX_DISTINCT = 10
    # 攻击者可以不断更换来源 IP，因此再加一道全局上限；最近登录成功过的来源不受影响
    _GLOBAL_MAX_DISTINCT = 300
    _MAX_GLOBAL_FAILURES = 4096
    _TRUSTED_SOURCE_SECONDS = 86400.0
    _LOCK_STEPS = (60, 120, 300, 900)
    _MAX_SOURCES = 5000

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._digest_key = secrets.token_bytes(32)
        self._failures: dict[str, dict[bytes, float]] = {}
        self._locked_until: dict[str, float] = {}
        self._lock_strikes: dict[str, int] = {}
        self._recent_success: dict[str, float] = {}
        self._global_failures: deque[float] = deque(maxlen=self._MAX_GLOBAL_FAILURES)
        self._req_access_hits: dict[str, list[float]] = {}

    @staticmethod
    def _source_key(ip: str | None) -> str:
        key = normalize_client_ip(ip) or UNKNOWN_CLIENT_IP
        try:
            addr = ipaddress.ip_address(key)
        except ValueError:
            return key
        # 一条宽带就能拿到整个 IPv6 /64，逐个地址计数等于不设防
        if addr.version == 6:
            return str(ipaddress.ip_network(f"{addr}/64", strict=False))
        return key

    def _trim_locked(self, now: float) -> None:
        while (
            self._global_failures
            and now - self._global_failures[0] > self._WINDOW_SECONDS
        ):
            self._global_failures.popleft()
        # 清理已过期且不再活跃的锁定条目
        expired_locks = [
            k
            for k, until in self._locked_until.items()
            if until <= now and not self._failures.get(k)
        ]
        for k in expired_locks:
            self._locked_until.pop(k, None)
            self._lock_strikes.pop(k, None)
            self._failures.pop(k, None)

        if len(self._failures) > self._MAX_SOURCES:
            # 表满时优先淘汰最旧的未锁定来源，保留当前仍处于锁定态的攻击源
            for key in list(self._failures):
                if self._locked_until.get(key, 0.0) <= now:
                    self._failures.pop(key, None)
                    self._locked_until.pop(key, None)
                    self._lock_strikes.pop(key, None)
                if len(self._failures) <= self._MAX_SOURCES // 2:
                    break
            # 若仍超上限（全部来源均处于锁定态），按最早解锁时间淘汰，杜绝内存无界增长
            if len(self._failures) > self._MAX_SOURCES:
                overflow = len(self._failures) - self._MAX_SOURCES
                evict_order = sorted(
                    self._failures.keys(),
                    key=lambda k: self._locked_until.get(k, 0.0),
                )
                for key in evict_order[:overflow]:
                    self._failures.pop(key, None)
                    self._locked_until.pop(key, None)
                    self._lock_strikes.pop(key, None)

        if len(self._locked_until) > self._MAX_SOURCES:
            overflow = len(self._locked_until) - self._MAX_SOURCES
            evict_order = sorted(
                self._locked_until.keys(),
                key=lambda k: self._locked_until.get(k, 0.0),
            )
            for key in evict_order[:overflow]:
                self._locked_until.pop(key, None)
                self._lock_strikes.pop(key, None)
                self._failures.pop(key, None)

    def check_auth_allowed(self, ip: str | None) -> tuple[bool, int]:
        key = self._source_key(ip)
        now = time.monotonic()
        with self._lock:
            until = self._locked_until.get(key, 0.0)
            if until > now:
                return False, max(1, int(until - now))
            self._trim_locked(now)
            if (
                len(self._global_failures) >= self._GLOBAL_MAX_DISTINCT
                and not _is_localhost_ip(key)
                and now - self._recent_success.get(key, float("-inf"))
                > self._TRUSTED_SOURCE_SECONDS
            ):
                return False, 60
            return True, 0

    def record_auth_failure(
        self, ip: str | None, token: str | None
    ) -> tuple[bool, int]:
        """登记一次密码错误，返回 (是否因此锁定, 锁定秒数)。没带密码不算猜密码。"""
        if not token:
            return False, 0
        key = self._source_key(ip)
        digest = hmac.new(
            self._digest_key, token.encode("utf-8", "surrogatepass"), "sha256"
        ).digest()[:16]
        now = time.monotonic()
        with self._lock:
            self._trim_locked(now)
            seen = {
                d: t
                for d, t in self._failures.get(key, {}).items()
                if now - t < self._WINDOW_SECONDS
            }
            is_new = digest not in seen
            seen[digest] = now
            self._failures[key] = seen
            if not is_new:
                return False, 0
            self._global_failures.append(now)
            if len(seen) < self._MAX_DISTINCT:
                return False, 0
            strikes = self._lock_strikes.get(key, 0)
            self._lock_strikes[key] = strikes + 1
            lock_sec = self._LOCK_STEPS[min(strikes, len(self._LOCK_STEPS) - 1)]
            self._locked_until[key] = now + lock_sec
            self._failures[key] = {}
            return True, lock_sec

    def record_auth_success(self, ip: str | None) -> None:
        key = self._source_key(ip)
        now = time.monotonic()
        with self._lock:
            if len(self._recent_success) > 1000:
                self._recent_success.clear()
            self._recent_success[key] = now
            # 来源不明时所有人共用一个计数，管理员登录成功不能顺带清掉攻击者的失败记录
            if key == UNKNOWN_CLIENT_IP:
                return
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)
            self._lock_strikes.pop(key, None)

    def allow_request_access(self, ip: str | None) -> tuple[bool, int]:
        key = self._source_key(ip)
        now = time.monotonic()
        with self._lock:
            if len(self._req_access_hits) > 2000:
                self._req_access_hits.clear()
            hits = [t for t in self._req_access_hits.get(key, []) if now - t < 60.0]
            if len(hits) >= 6:
                retry_after = max(1, int(60.0 - (now - hits[0])))
                self._req_access_hits[key] = hits
                return False, retry_after
            hits.append(now)
            self._req_access_hits[key] = hits
            return True, 0


auth_rate_limiter = AuthRateLimiter()
admin_access_store = AdminAccessStore()


def get_web_auth_source() -> Literal["env", "ui", "none"]:
    from aistudio_api.config import settings

    if (settings.web_password or "").strip():
        return "env"
    if admin_access_store.has_ui_password():
        return "ui"
    return "none"


def is_web_auth_enabled() -> bool:
    # 配置文件损坏时无从得知是否设过密码，按“已设密码”处理，绝不退化为免密
    return get_web_auth_source() != "none" or admin_access_store.is_corrupted()


def is_admin_config_locked() -> bool:
    """admin_access.json 已损坏，且没有环境变量密码可用：后台暂时无法登录。"""
    return get_web_auth_source() == "none" and admin_access_store.is_corrupted()


ADMIN_CONFIG_LOCKED_MESSAGE = (
    "后台访问配置文件 data/admin_access.json 已损坏，为安全起见后台已锁定。"
    "请在服务器上修复或删除该文件（删除后需要重新设置密码），"
    "或设置环境变量 AISTUDIO_WEB_PASSWORD 后重启。"
)
INITIAL_PASSWORD_FILENAME = "initial_admin_password.txt"


def _is_unattended_server() -> bool:
    """是否运行在容器或无桌面的 Linux 服务器上（这类环境没人能“从本机打开后台”去设置密码）。"""
    import os
    import sys

    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return True
    if not sys.platform.startswith("linux"):
        return False
    if "com.termux" in os.getenv("PREFIX", ""):
        return False
    if os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"):
        return False
    try:
        # WSL 是在自己的电脑上用，不是服务器
        return (
            "microsoft" not in Path("/proc/version").read_text(encoding="utf-8").lower()
        )
    except OSError:
        return True


def ensure_initial_password() -> str | None:
    """服务器首次启动且从未设置密码时，自动生成一个随机初始密码；返回明文供启动日志显示一次。"""
    import os

    if os.getenv("AISTUDIO_AUTO_PASSWORD", "").strip().lower() in (
        "0",
        "false",
        "no",
        "off",
    ):
        return None
    if is_web_auth_enabled() or not _is_unattended_server():
        return None
    # 管理员已经用 IP 白名单放行了自己，说明已有可用的进入方式，不强加密码
    snapshot = admin_access_store.get_snapshot()
    if snapshot["mode"] == "whitelist" and snapshot["whitelist"]:
        return None
    password = secrets.token_urlsafe(12)
    admin_access_store.set_ui_password(new_password=password)
    path = resolve_data_dir() / INITIAL_PASSWORD_FILENAME
    with contextlib.suppress(OSError):
        atomic_write_text(path, password + "\n", mode=0o600)
    return password


def verify_web_password(token: str | None) -> bool:
    if not token:
        return False
    from aistudio_api.config import settings

    env_pwd = (settings.web_password or "").strip()
    if env_pwd:
        return _compare_secret_str(str(token), env_pwd)
    return admin_access_store.verify_ui_password(str(token))


# ========== 本机浏览器扩展配对令牌与 Firefox Origin / 实例绑定存储 (AUTH-02) ==========

_MOZ_EXTENSION_ORIGIN_RE = re.compile(
    r"^moz-extension://[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_MAX_ALLOWED_MOZ_ORIGINS = 64
_MAX_BOUND_INSTANCES = 128


def is_valid_moz_extension_origin(origin: str | None) -> bool:
    """校验 Origin 是否为严格 UUID 格式的 moz-extension://<uuid>。"""
    if not origin:
        return False
    cleaned = str(origin).strip().rstrip("/")
    return bool(_MOZ_EXTENSION_ORIGIN_RE.fullmatch(cleaned))


class ExtensionPairingStore:
    """持久化于 data/extension_token.json（0o600）的本机扩展配对令牌与 Origin/实例绑定存储。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._loaded_path: str | None = None
        self._loaded_mtime: float = -1.0
        self._state: dict[str, Any] = self._new_state()

    @staticmethod
    def _new_state(token: str | None = None) -> dict[str, Any]:
        return {
            "token": token or secrets.token_hex(32),
            "allowed_moz_origins": [],
            "bound_instances": {},
            "updated_at": _utc_now_str(),
        }

    @staticmethod
    def _file_path() -> Path:
        from aistudio_api.config import settings

        raw_dir = (os.getenv("AISTUDIO_DATA_DIR") or settings.data_dir or "").strip()
        base = Path(raw_dir).resolve() if raw_dir else resolve_data_dir()
        base.mkdir(parents=True, exist_ok=True)
        return base / "extension_token.json"

    def _save_locked(self, path: Path) -> None:
        self._state["updated_at"] = _utc_now_str()
        atomic_write_json(path, self._state, mode=0o600)
        self._loaded_path = str(path.resolve())
        try:
            self._loaded_mtime = path.stat().st_mtime
        except OSError:
            self._loaded_mtime = -1.0

    def _ensure_loaded_locked(self) -> Path:
        path = self._file_path()
        path_key = str(path.resolve())
        try:
            mtime = path.stat().st_mtime if path.is_file() else -1.0
        except OSError:
            mtime = -1.0

        if (
            self._loaded_path == path_key
            and self._loaded_mtime == mtime
            and mtime >= 0.0
            and isinstance(self._state.get("token"), str)
            and len(self._state["token"]) >= 32
        ):
            return path

        if path.is_file():
            try:
                parsed = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(parsed, dict):
                    tok = str(parsed.get("token") or "").strip()
                    if len(tok) >= 32:
                        raw_origins = parsed.get("allowed_moz_origins")
                        origins: list[str] = []
                        if isinstance(raw_origins, list):
                            for item in raw_origins:
                                clean_o = str(item or "").strip().rstrip("/").lower()
                                if (
                                    is_valid_moz_extension_origin(clean_o)
                                    and clean_o not in origins
                                ):
                                    origins.append(clean_o)
                        raw_bound = parsed.get("bound_instances")
                        bound: dict[str, str] = {}
                        if isinstance(raw_bound, dict):
                            for k, v in list(raw_bound.items())[:_MAX_BOUND_INSTANCES]:
                                ck = str(k or "").strip()[:128]
                                cv = str(v or "").strip()[:256]
                                if ck and cv:
                                    bound[ck] = cv
                        self._state = {
                            "token": tok,
                            "allowed_moz_origins": origins[:_MAX_ALLOWED_MOZ_ORIGINS],
                            "bound_instances": bound,
                            "updated_at": str(
                                parsed.get("updated_at") or _utc_now_str()
                            ),
                        }
                        self._loaded_path = path_key
                        self._loaded_mtime = mtime
                        return path
            except Exception as exc:
                logger.warning(
                    "读取 extension_token.json 失败，将重新生成配对令牌: %s", exc
                )

        self._state = self._new_state()
        self._save_locked(path)
        return path

    def get_or_create_token(self) -> str:
        with self._lock:
            self._ensure_loaded_locked()
            return str(self._state["token"])

    def rotate_token(self) -> str:
        with self._lock:
            path = self._file_path()
            self._state = self._new_state()
            self._save_locked(path)
            return str(self._state["token"])

    def verify_token(self, token: str | None) -> bool:
        if not token or not isinstance(token, str):
            return False
        candidate = token.strip()
        if not candidate or len(candidate) > 256:
            return False
        expected = self.get_or_create_token()
        return secrets.compare_digest(
            candidate.encode("utf-8", "surrogatepass"),
            expected.encode("utf-8"),
        )

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._ensure_loaded_locked()
            return {
                "token": str(self._state["token"]),
                "allowed_moz_origins": list(self._state["allowed_moz_origins"]),
            }

    def get_allowed_moz_origins(self) -> list[str]:
        with self._lock:
            self._ensure_loaded_locked()
            return list(self._state["allowed_moz_origins"])

    def register_moz_origin(self, origin: str) -> bool:
        clean_o = str(origin or "").strip().rstrip("/").lower()
        if not is_valid_moz_extension_origin(clean_o):
            return False
        with self._lock:
            path = self._ensure_loaded_locked()
            origins: list[str] = self._state["allowed_moz_origins"]
            if clean_o in origins:
                return True
            origins.append(clean_o)
            if len(origins) > _MAX_ALLOWED_MOZ_ORIGINS:
                del origins[: len(origins) - _MAX_ALLOWED_MOZ_ORIGINS]
            self._save_locked(path)
            return True

    def bind_or_verify_instance(self, instance_id: str, caller_id: str) -> bool:
        clean_id = str(instance_id or "").strip()[:128]
        clean_caller = str(caller_id or "").strip()[:256]
        if not clean_id or not clean_caller:
            return True
        with self._lock:
            path = self._ensure_loaded_locked()
            bound: dict[str, str] = self._state["bound_instances"]
            existing = bound.get(clean_id)
            if existing is not None:
                return secrets.compare_digest(
                    existing.encode("utf-8"),
                    clean_caller.encode("utf-8"),
                )
            if len(bound) >= _MAX_BOUND_INSTANCES:
                oldest_key = next(iter(bound))
                bound.pop(oldest_key, None)
            bound[clean_id] = clean_caller
            self._save_locked(path)
            return True


extension_pairing_store = ExtensionPairingStore()


def get_or_create_extension_pairing_token() -> str:
    return extension_pairing_store.get_or_create_token()


def rotate_extension_pairing_token() -> str:
    return extension_pairing_store.rotate_token()


def verify_extension_pairing_token(token: str | None) -> bool:
    return extension_pairing_store.verify_token(token)


def get_extension_pairing_snapshot() -> dict[str, Any]:
    return extension_pairing_store.get_snapshot()


def get_allowed_moz_origins() -> list[str]:
    return extension_pairing_store.get_allowed_moz_origins()


def register_allowed_moz_origin(origin: str) -> bool:
    return extension_pairing_store.register_moz_origin(origin)


def bind_or_verify_extension_instance(instance_id: str, caller_id: str) -> bool:
    return extension_pairing_store.bind_or_verify_instance(instance_id, caller_id)
