"""统一的 401 / 长期闲置 Cookie 过期防风控自动续票协调器。

由对话链路（``api_service_gemini``）、模型发现（``model_discovery``）和保活兜底
（``cookie_keepalive``）共同复用，保证全系统遵守同一套防风控红线与冷却状态：

1. 绝不调用 Python 直连 ``RotateCookies``，绝不启动或新建任何额外浏览器进程；
2. 必须具备明确 ``account_id`` 并强制 ``strict_account_binding=True``，只定向通知该账号
   归属且已在线的浏览器扩展实例，绝不跨浏览器广播；
3. 按浏览器会话组（``cookie_id``）加单飞锁（single-flight）与两级解耦冷却：
   - Stage 1（``force_tab=False``）：纯本地读取浏览器最新 Cookie（0 次 Google 请求，10 分钟冷却）；
   - Stage 2（``force_tab=True``）：仅在开启 ``refresh_on_expired`` 且浏览器未退出登录时，
     静默刷新归属浏览器已有 PG 标签页，或无 PG 标签页时在归属浏览器后台新建一个 PG 标签页
     并保留（15 分钟全局冷却，与对话/模型拉取/保活共享）；
4. 浏览器上报 ``needs_login=True`` 时立即熔断 5 分钟，绝不反复刷新标签页。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("session.recovery")

# 全局共享的按浏览器会话（cookie_id / account_id）限流表
LAST_LOCAL_SYNC: dict[str, float] = {}
LAST_LOCAL_SYNC_SUCCEEDED: dict[str, float] = {}
LAST_TAB_RECOVERY: dict[str, float] = {}
LAST_NEEDS_LOGIN: dict[str, float] = {}
LAST_RECOVERY_SUCCESS: dict[str, tuple[float, str, int]] = {}

# 同一浏览器会话并发触发 401 时串行单飞，防止对话与模型拉取同时向扩展连发指令
_SESSION_LOCKS: dict[str, asyncio.Lock] = {}


@dataclass(slots=True)
class SessionRecoveryResult:
    """一次统一 401 扩展续票的结果。"""

    recovered: bool
    stage: str = "none"  # "none" | "local_sync" | "force_tab"
    needs_login: bool = False
    changed_count: int = 0
    updated_count: int = 0
    via: str | None = None
    error: str | None = None


def reset_recovery_throttles() -> None:
    """清空所有限流表与熔断记录（主要用于测试或人工显式重置）。"""
    LAST_LOCAL_SYNC.clear()
    LAST_LOCAL_SYNC_SUCCEEDED.clear()
    LAST_TAB_RECOVERY.clear()
    LAST_NEEDS_LOGIN.clear()
    LAST_RECOVERY_SUCCESS.clear()


def clear_recovery_throttle(
    *, account_id: str | None = None, cookie_id: str | None = None
) -> None:
    """清除指定账号/会话组（或全部）的 401 自动续票冷却，供用户手动点「恢复」后立即生效。"""
    if not account_id and not cookie_id:
        reset_recovery_throttles()
        return
    keys: set[str] = set()
    if account_id:
        keys.add(str(account_id))
        keys.add(resolve_session_throttle_key(account_id, cookie_id))
    if cookie_id:
        keys.add(str(cookie_id))
    for k in keys:
        LAST_LOCAL_SYNC.pop(k, None)
        LAST_LOCAL_SYNC_SUCCEEDED.pop(k, None)
        LAST_TAB_RECOVERY.pop(k, None)
        LAST_NEEDS_LOGIN.pop(k, None)
        LAST_RECOVERY_SUCCESS.pop(k, None)


def _remaining_cooldown(table: dict[str, float], key: str, seconds: float) -> int:
    last = table.get(key, 0.0)
    if last <= 0.0:
        return 0
    rem = seconds - (time.time() - last)
    return max(0, int(rem))


def _get_session_lock(session_key: str) -> asyncio.Lock:
    lock = _SESSION_LOCKS.get(session_key)
    if lock is None:
        lock = asyncio.Lock()
        _SESSION_LOCKS[session_key] = lock
    return lock


def allow_local_sync(session_key: str, cooldown_seconds: float = 600.0) -> bool:
    """Stage 1 纯本地 Cookie 同步冷却：同一浏览器会话 10 分钟内只触发一次。"""
    now = time.time()
    if now - LAST_LOCAL_SYNC.get(session_key, 0.0) < cooldown_seconds:
        return False
    LAST_LOCAL_SYNC[session_key] = now
    return True


def allow_force_tab_recovery(session_key: str, cooldown_seconds: float = 900.0) -> bool:
    """Stage 2 后台静默 PG 标签页续票冷却：同一浏览器会话 15 分钟内最多 1 次，且受未登录熔断保护。"""
    now = time.time()
    if now - LAST_NEEDS_LOGIN.get(session_key, 0.0) < 300.0:
        return False
    if now - LAST_TAB_RECOVERY.get(session_key, 0.0) < cooldown_seconds:
        return False
    LAST_TAB_RECOVERY[session_key] = now
    return True


def resolve_session_throttle_key(account_id: str, cookie_id: str | None = None) -> str:
    """把账号映射为所属浏览器会话组键（优先 cookie_id，避免同浏览器多登子号重复触发）。"""
    if cookie_id:
        return str(cookie_id)
    try:
        from aistudio_api.infrastructure.account.account_store import AccountStore

        acc_meta = AccountStore().get_account(account_id)
        if acc_meta is not None and getattr(acc_meta, "cookie_id", None):
            return str(acc_meta.cookie_id)
    except Exception:
        pass
    return str(account_id)


def _extract_changed_count(res: dict[str, object]) -> int:
    raw = (
        res.get("changed_count")
        if res.get("changed_count") is not None
        else (res.get("changed") or 0)
    )
    try:
        return int(str(raw))
    except (ValueError, TypeError):
        return 0


def _extract_updated_count(res: dict[str, object]) -> int:
    try:
        return int(str(res.get("updated_count") or 0))
    except (ValueError, TypeError):
        return 0


def _is_refresh_on_expired_enabled() -> bool:
    try:
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_cookie_keepalive,
        )

        return bool(get_configured_cookie_keepalive().get("refresh_on_expired", True))
    except Exception:
        return True


async def recover_session_on_401(
    *,
    account_id: str | None,
    cookie_id: str | None = None,
    local_reason: str = "401_recovery",
    tab_reason: str = "401_tab_recovery",
    allow_tab_fallback: bool = True,
    accept_updated_on_tab: bool = False,
) -> SessionRecoveryResult:
    """统一的 401 / 过期两级扩展自动续票入口（单飞 + 归属绑定 + 全局冷却）。

    - Stage 1（``force_tab=False``）：先纯本地同步浏览器最新 Cookie，拿到变更立刻返回 ``recovered=True``；
    - Stage 2（``force_tab=True``）：当 Stage 1 返回 0 变更、或 Stage 1 处于冷却内（例如刚同步了次要
      Cookie 但紧接着原地重试仍 401）时，只要未报 ``needs_login`` 且 15 分钟冷却与 ``refresh_on_expired``
      开关均允许，就通知归属浏览器在后台静默刷新已有 PG 标签页（无 PG 标签页时后台新建一个并保留）。
    """
    from aistudio_api.infrastructure.browser import extension_bridge

    if not account_id:
        return SessionRecoveryResult(
            recovered=False,
            via="missing_account_id",
            error="缺少归属账号 ID，已跳过续票",
        )
    if not extension_bridge.is_connected():
        return SessionRecoveryResult(
            recovered=False, via="extension_offline", error="浏览器扩展未连接"
        )

    session_key = resolve_session_throttle_key(account_id, cookie_id)
    lock = _get_session_lock(session_key)
    wait_started_at = time.time()

    async with lock:
        # 单飞复用：若等锁期间兄弟协程已完成续票或确认已登出，直接复用结果，严禁再跌落触发 Stage 2 刷页
        recent_ok = LAST_RECOVERY_SUCCESS.get(session_key)
        if recent_ok is not None and recent_ok[0] >= wait_started_at:
            logger.info(
                "账号 %s 复用同会话并发续票结果（stage=%s, changed=%d），跳过重复触发 Stage 2",
                account_id,
                recent_ok[1],
                recent_ok[2],
            )
            return SessionRecoveryResult(
                recovered=True,
                stage=recent_ok[1],
                needs_login=False,
                changed_count=recent_ok[2],
                via="single_flight_coalesced",
            )
        if LAST_NEEDS_LOGIN.get(session_key, 0.0) >= wait_started_at:
            return SessionRecoveryResult(
                recovered=False,
                stage="local_sync",
                needs_login=True,
                via="single_flight_coalesced",
                error="并发同会话已确认浏览器退出登录",
            )

        local_sync_ok_without_login_err = False
        last_via: str | None = None
        last_err: str | None = None

        # Stage 1：纯本地读取扩展 Cookie（0 次 Google 请求，10 分钟冷却）
        # 仅在 Stage 1 实际收到扩展有效响应（ok=True）后才记录冷却并允许后续升级 Stage 2；
        # 若扩展短暂离线/超时失败，回滚冷却并阻断直接跳过 Stage 1 误入高风控 Stage 2。
        now_stage1 = time.time()
        stage1_in_cooldown = now_stage1 - LAST_LOCAL_SYNC.get(session_key, 0.0) < 600.0
        if not stage1_in_cooldown:
            try:
                br = await extension_bridge.request_refresh(
                    account_id=account_id,
                    force_tab=False,
                    strict_account_binding=False,
                    reason=local_reason,
                    timeout=15.0,
                )
            except Exception as exc:
                LAST_LOCAL_SYNC_SUCCEEDED.pop(session_key, None)
                logger.warning(
                    "账号 %s 扩展纯本地同步异常(reason=%s): %s",
                    account_id,
                    local_reason,
                    exc,
                )
                return SessionRecoveryResult(
                    recovered=False, via="exception", error=str(exc)
                )

            changed_cnt = _extract_changed_count(br)
            updated_cnt = _extract_updated_count(br)
            last_via = str(br.get("via")) if br.get("via") else None
            last_err = str(br.get("error")) if br.get("error") else None

            if br.get("needs_login"):
                LAST_LOCAL_SYNC[session_key] = time.time()
                LAST_LOCAL_SYNC_SUCCEEDED.pop(session_key, None)
                LAST_NEEDS_LOGIN[session_key] = time.time()
                logger.warning(
                    "账号 %s 扩展上报浏览器已退出登录（跳过后台刷新标签页，reason=%s）: error=%s",
                    account_id,
                    local_reason,
                    last_err,
                )
                return SessionRecoveryResult(
                    recovered=False,
                    stage="local_sync",
                    needs_login=True,
                    changed_count=changed_cnt,
                    updated_count=updated_cnt,
                    via=last_via,
                    error=last_err,
                )

            if br.get("ok"):
                resp_ts = time.time()
                LAST_LOCAL_SYNC[session_key] = resp_ts
                LAST_LOCAL_SYNC_SUCCEEDED[session_key] = resp_ts
                local_sync_ok_without_login_err = True
                if changed_cnt > 0:
                    LAST_NEEDS_LOGIN.pop(session_key, None)
                    LAST_RECOVERY_SUCCESS[session_key] = (
                        resp_ts,
                        "local_sync",
                        changed_cnt,
                    )
                    logger.info(
                        "账号 %s 触发 401 后扩展纯本地同步到新 Cookie（变更 %d 个账号，reason=%s），准备原地重试",
                        account_id,
                        changed_cnt,
                        local_reason,
                    )
                    return SessionRecoveryResult(
                        recovered=True,
                        stage="local_sync",
                        needs_login=False,
                        changed_count=changed_cnt,
                        updated_count=updated_cnt,
                        via=last_via,
                    )
            else:
                LAST_LOCAL_SYNC.pop(session_key, None)
                LAST_LOCAL_SYNC_SUCCEEDED.pop(session_key, None)
                local_sync_ok_without_login_err = False
                logger.warning(
                    "账号 %s 扩展纯本地同步失败(reason=%s): via=%s, error=%s",
                    account_id,
                    local_reason,
                    last_via,
                    last_err,
                )
        else:
            # Stage 1 仍在冷却内：仅当本轮冷却确实来自一次有效的扩展响应时，才允许升级 Stage 2
            last_sync_ts = LAST_LOCAL_SYNC.get(session_key, 0.0)
            last_ok_ts = LAST_LOCAL_SYNC_SUCCEEDED.get(session_key, 0.0)
            local_sync_ok_without_login_err = (
                last_ok_ts > 0.0 and last_ok_ts >= last_sync_ts
            )

        # Stage 2：低频静默 PG 标签页续票（与 Stage 1 冷却解耦；15 分钟全局冷却 + 归属浏览器强绑定）
        if allow_tab_fallback and local_sync_ok_without_login_err:
            if not _is_refresh_on_expired_enabled():
                logger.info(
                    "账号 %s 未触发后台刷新 PG 标签页：设置项 cookie_keepalive.refresh_on_expired 已关闭",
                    account_id,
                )
            elif not allow_force_tab_recovery(session_key):
                rem_login = _remaining_cooldown(LAST_NEEDS_LOGIN, session_key, 300.0)
                rem_tab = _remaining_cooldown(LAST_TAB_RECOVERY, session_key, 900.0)
                logger.info(
                    "账号 %s 跳过后台刷新 PG 标签页（防风控冷却中：needs_login熔断剩%ds / 刷页冷却剩%ds，点控制台「恢复」可重置）",
                    account_id,
                    rem_login,
                    rem_tab,
                )
            else:
                logger.info(
                    "账号 %s 纯本地同步未能恢复登录态，启动低频续票（15 分钟冷却，reason=%s）：通知归属浏览器后台刷新/新建 PG 标签页",
                    account_id,
                    tab_reason,
                )
                try:
                    tab_br = await extension_bridge.request_refresh(
                        account_id=account_id,
                        force_tab=True,
                        strict_account_binding=True,
                        reason=tab_reason,
                        timeout=35.0,
                    )
                except Exception as exc:
                    logger.warning(
                        "账号 %s 后台刷新/新建 PG 标签页异常(reason=%s): %s",
                        account_id,
                        tab_reason,
                        exc,
                    )
                    return SessionRecoveryResult(
                        recovered=False,
                        stage="force_tab",
                        via="exception",
                        error=str(exc),
                    )

                tab_changed_cnt = _extract_changed_count(tab_br)
                tab_updated_cnt = _extract_updated_count(tab_br)
                tab_via = str(tab_br.get("via")) if tab_br.get("via") else None
                tab_err = str(tab_br.get("error")) if tab_br.get("error") else None

                if tab_br.get("needs_login"):
                    LAST_NEEDS_LOGIN[session_key] = time.time()
                    logger.warning(
                        "账号 %s 后台刷新 PG 标签页检测到浏览器已退出登录(reason=%s): %s",
                        account_id,
                        tab_reason,
                        tab_err,
                    )
                    return SessionRecoveryResult(
                        recovered=False,
                        stage="force_tab",
                        needs_login=True,
                        changed_count=tab_changed_cnt,
                        updated_count=tab_updated_cnt,
                        via=tab_via,
                        error=tab_err,
                    )

                if tab_br.get("ok") and (
                    tab_changed_cnt > 0
                    or (accept_updated_on_tab and tab_updated_cnt > 0)
                ):
                    LAST_NEEDS_LOGIN.pop(session_key, None)
                    LAST_RECOVERY_SUCCESS[session_key] = (
                        time.time(),
                        "force_tab",
                        max(tab_changed_cnt, tab_updated_cnt),
                    )
                    logger.info(
                        "账号 %s 归属浏览器后台刷新/新建 PG 标签页续票成功（变更 %d / 更新 %d，reason=%s），准备原地重试",
                        account_id,
                        tab_changed_cnt,
                        tab_updated_cnt,
                        tab_reason,
                    )
                    return SessionRecoveryResult(
                        recovered=True,
                        stage="force_tab",
                        needs_login=False,
                        changed_count=tab_changed_cnt,
                        updated_count=tab_updated_cnt,
                        via=tab_via,
                    )

                logger.warning(
                    "账号 %s 后台刷新 PG 标签页未获得新 Cookie(reason=%s): ok=%s, via=%s, changed=%d, needs_login=%s, error=%s",
                    account_id,
                    tab_reason,
                    tab_br.get("ok"),
                    tab_via,
                    tab_changed_cnt,
                    tab_br.get("needs_login"),
                    tab_err,
                )
                return SessionRecoveryResult(
                    recovered=False,
                    stage="force_tab",
                    needs_login=False,
                    changed_count=tab_changed_cnt,
                    updated_count=tab_updated_cnt,
                    via=tab_via,
                    error=tab_err,
                )

        return SessionRecoveryResult(
            recovered=False,
            stage="none",
            needs_login=False,
            via=last_via,
            error=last_err,
        )
