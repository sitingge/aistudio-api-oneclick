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

import hashlib
import ipaddress
import json
import secrets
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from aistudio_api.config import resolve_data_dir
from aistudio_api.infrastructure.utils.activity_log import normalize_client_ip
from aistudio_api.infrastructure.utils.common import atomic_write_json
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("admin.access")

AccessMode = Literal["off", "whitelist", "blacklist"]
ListType = Literal["whitelist", "blacklist"]
PendingAction = Literal["approve", "blacklist", "dismiss"]

_VALID_MODES: frozenset[str] = frozenset({"off", "whitelist", "blacklist"})
_MAX_PENDING_ENTRIES = 100
_MAX_RULES_PER_LIST = 500
_PBKDF2_ITERATIONS = 200_000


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


def _hash_password_pbkdf2(password: str, salt_hex: str, iterations: int = _PBKDF2_ITERATIONS) -> str:
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt_hex),
        max(10_000, int(iterations)),
    )
    return dk.hex()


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
                        "attempts": max(1, int(entry.get("attempts") or 1)),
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
                        "updated_by_ip": str(raw_pwd.get("updated_by_ip") or "").strip()[:64],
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
        self._loaded_path = path_key
        self._loaded_mtime = mtime
        if not path.is_file():
            self._state = self._default_state()
            return
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
            self._state = self._sanitize_state(parsed)
        except Exception as exc:
            logger.warning("读取 admin_access.json 失败，已使用默认安全配置: %s", exc)
            self._state = self._default_state()

    def _save_locked(self) -> None:
        path = self._file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, self._state)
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
        if not token:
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
        try:
            salt_bytes = bytes.fromhex(salt_hex)
            expected_bytes = bytes.fromhex(expected_hex)
        except ValueError:
            return False
        for cand in _candidate_password_bytes(token):
            dk = hashlib.pbkdf2_hmac("sha256", cand, salt_bytes, max(10_000, iterations))
            if secrets.compare_digest(dk, expected_bytes):
                return True
        return False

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
        if len(clean_new) > 128:
            raise ValueError("后台登录密码长度不能超过 128 个字符")
        norm_op = normalize_client_ip(operator_ip) or ""

        with self._lock:
            self._ensure_loaded_locked()
            if self.has_ui_password():
                if not current_password or not self.verify_ui_password(current_password):
                    raise PermissionError("当前后台登录密码不正确")
            if not clean_new:
                self._state["web_password"] = None
                self._save_locked()
                logger.info("已清除网页端自定义后台登录密码（恢复免密进入）, operator_ip=%s", norm_op or "-")
            else:
                salt_hex = secrets.token_hex(16)
                hash_hex = _hash_password_pbkdf2(clean_new, salt_hex, _PBKDF2_ITERATIONS)
                self._state["web_password"] = {
                    "hash": hash_hex,
                    "salt": salt_hex,
                    "iterations": _PBKDF2_ITERATIONS,
                    "updated_at": _utc_now_str(),
                    "updated_by_ip": norm_op,
                }
                self._save_locked()
                logger.info("已更新网页端自定义后台登录密码, operator_ip=%s", norm_op or "-")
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
            if any(_ip_matches_rule(client_ip, r["ip"]) for r in self._state["blacklist"]):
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
            if any(_ip_matches_rule(client_ip, r["ip"]) for r in self._state["whitelist"]):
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

            return {
                "allowed": False,
                "mode": mode,
                "code": "admin_ip_not_whitelisted",
                "reason": "not_whitelisted",
                "message": (
                    f"后台已开启白名单保护，当前 IP ({client_ip or 'unknown'}) 尚未获得管理员同意，"
                    "可提交访问申请等待管理员放行"
                ),
                "client_ip": client_ip,
                "can_request_approval": True,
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
        if not client_ip:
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
            if any(_ip_matches_rule(client_ip, r["ip"]) for r in self._state["blacklist"]):
                return None
            if any(_ip_matches_rule(client_ip, r["ip"]) for r in self._state["whitelist"]):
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
                            prev_dt = datetime.fromisoformat(prev_last.replace("Z", "+00:00"))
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
                                r for r in self._state["blacklist"] if r["ip"] != valid_op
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

            opposite: ListType = "blacklist" if list_type == "whitelist" else "whitelist"
            # 从对立名单和待审批队列移除同项，防止冲突
            self._state[opposite] = [
                r for r in self._state[opposite] if r["ip"] != norm_rule
            ]
            self._state["pending"] = [
                p for p in self._state["pending"] if not _ip_matches_rule(p["ip"], norm_rule)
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
                r
                for r in target_list
                if r["ip"] != norm_rule and r["ip"] != raw_clean
            ]
            # 防锁死保护：在白名单模式下移除自己当前非本机 IP 时拒绝
            if (
                list_type == "whitelist"
                and self._state["mode"] == "whitelist"
                and norm_op
                and not (self._state["always_allow_localhost"] and _is_localhost_ip(norm_op))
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
                else (str(existing_pending.get("note") or "") if existing_pending else "")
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
                note=effective_note or ("审批通过" if action == "approve" else "审批拒绝并拉黑"),
                operator_ip=norm_op,
            )


def is_localhost_ip(ip: str | None) -> bool:
    return _is_localhost_ip(ip)


class AuthRateLimiter:
    """基于真实客户端 IP 的认证防爆破与申请接口限速器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}
        self._lock_strikes: dict[str, int] = {}
        self._req_access_hits: dict[str, list[float]] = {}

    def check_auth_allowed(self, ip: str | None) -> tuple[bool, int]:
        import time

        key = normalize_client_ip(ip) or "unknown"
        now = time.monotonic()
        with self._lock:
            until = self._locked_until.get(key, 0.0)
            if until > now:
                return False, max(1, int(until - now))
            return True, 0

    def record_auth_failure(self, ip: str | None) -> tuple[bool, int]:
        import time

        key = normalize_client_ip(ip) or "unknown"
        now = time.monotonic()
        with self._lock:
            if len(self._failures) > 2000:
                self._failures.clear()
                self._locked_until.clear()
                self._lock_strikes.clear()
            window = [t for t in self._failures.get(key, []) if now - t < 60.0]
            window.append(now)
            self._failures[key] = window
            if len(window) >= 10:
                strikes = min(5, self._lock_strikes.get(key, 0) + 1)
                self._lock_strikes[key] = strikes
                lock_sec = min(300, 60 * strikes)
                self._locked_until[key] = now + lock_sec
                self._failures[key] = []
                return True, lock_sec
            return False, 0

    def record_auth_success(self, ip: str | None) -> None:
        key = normalize_client_ip(ip) or "unknown"
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)
            self._lock_strikes.pop(key, None)

    def allow_request_access(self, ip: str | None) -> tuple[bool, int]:
        import time

        key = normalize_client_ip(ip) or "unknown"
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
    return get_web_auth_source() != "none"


def verify_web_password(token: str | None) -> bool:
    if not token:
        return False
    from aistudio_api.config import settings

    env_pwd = (settings.web_password or "").strip()
    if env_pwd:
        return _compare_secret_str(str(token), env_pwd)
    return admin_access_store.verify_ui_password(str(token))
