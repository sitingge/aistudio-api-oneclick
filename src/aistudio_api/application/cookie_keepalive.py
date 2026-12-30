"""Cookie 保活：定期轮换滚动凭据 + 探活，尽量让账号长期不用重导。

Google 的 AI Studio 会话靠一组 Cookie 撑着，其中短效的是
``__Secure-1PSIDTS`` / ``SIDCC`` 这类滚动凭据；只要定期带着它们去访问
Google（``accounts.google.com/RotateCookies``、``aistudio.google.com``），
Google 下发的 ``Set-Cookie`` 就会把有效期往后推。

本模块做三件事：
1. ``refresh_account()``：单个账号「轮换 → 探活 → 回写 → 解除失效隔离」一条龙；
2. ``refresh_all()``：批量续期，并把每次结果记进内存状态，供控制台展示；
3. ``keepalive_loop()``：后台定时调用 ``refresh_all()``，间隔可配置。

注意：如果账号连 ``SID``/``SAPISID`` 都被 Google 判废（例如异地风控、账号被风控），
再续期也救不回来——那种情况只能重新登录导 Cookie。
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import threading
import time
from typing import Any

from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("cookie.keepalive")

_MAX_ERRORS = 20
_LAST_BROWSER: dict[str, float] = {}
_BROWSER_COOLDOWN = 600.0  # 同账号/会话 10 分钟内最多触发一次扩展刷新
_state: dict[str, Any] = {
    "running": False,
    "running_since": None,
    "run_id": None,
    "last_run": None,
    "last_run_text": None,
    "last_duration_ms": None,
    "ok": 0,
    "skipped": 0,
    "failed": 0,
    "changed": 0,
    "errors": [],
    "accounts": {},
}
_run_id_seq = itertools.count(1)
_lock = threading.Lock()
_keepalive_wake: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None
_silent_browser_wake: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None


def _get_loop_event(
    slot_name: str,
) -> asyncio.Event:
    """为指定后台循环获取绑定在当前事件循环上的独立唤醒事件，避免多循环共用或跨循环复用。"""
    loop = asyncio.get_running_loop()
    with _lock:
        current = globals().get(slot_name)
        if current is not None and current[0] is loop and not loop.is_closed():
            return current[1]
        ev = asyncio.Event()
        globals()[slot_name] = (loop, ev)
        return ev


def _get_keepalive_wake() -> asyncio.Event:
    return _get_loop_event("_keepalive_wake")


def _get_silent_browser_wake() -> asyncio.Event:
    return _get_loop_event("_silent_browser_wake")


def _signal_event_entry(
    entry: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None,
) -> None:
    if entry is None:
        return
    loop, ev = entry
    if loop.is_closed():
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        ev.set()
    else:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(ev.set)


def notify_config_changed() -> None:
    """前端修改保活间隔或开关后，分别唤醒两个后台保活循环按新配置重新计时。"""
    with _lock:
        entries = (_keepalive_wake, _silent_browser_wake)
    for entry in entries:
        _signal_event_entry(entry)


def _now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def record_account(
    account_id: str,
    *,
    ok: bool,
    changed: bool = False,
    status: int | None = None,
    error: str | None = None,
    note: str | None = None,
) -> None:
    """记录单个账号一次续期结果（控制台展示用）。"""
    with _lock:
        entry = _state["accounts"].setdefault(account_id, {})
        entry.update(
            {
                "ok": ok,
                "changed": changed,
                "status": status,
                "error": error,
                "note": note,
                "checked_at": time.time(),
                "checked_at_text": _now_text(),
            }
        )
        if ok:
            entry["last_ok_at"] = time.time()
            entry["last_ok_text"] = _now_text()
            entry["error"] = None
        else:
            entry["error_at"] = time.time()
            entry["error_at_text"] = _now_text()
            _state["errors"].append(
                {
                    "account_id": account_id,
                    "time": _now_text(),
                    "error": error or "未知错误",
                }
            )
            del _state["errors"][:-_MAX_ERRORS]


def snapshot(accounts: list[Any] | None = None) -> dict[str, Any]:
    """返回保活状态 + 每个账号的 Cookie 年龄。"""
    now = time.time()
    with _lock:
        state = {
            "running": _state["running"],
            "last_run": _state["last_run"],
            "last_run_text": _state["last_run_text"],
            "last_duration_ms": _state["last_duration_ms"],
            "ok": _state["ok"],
            "skipped": _state["skipped"],
            "failed": _state["failed"],
            "changed": _state["changed"],
            "errors": list(_state["errors"]),
            "accounts": {k: dict(v) for k, v in _state["accounts"].items()},
        }
    rows = []
    bindings: dict[str, dict[str, Any]] = {}
    if accounts:
        try:
            from aistudio_api.infrastructure.browser import extension_bridge

            bindings = extension_bridge.get_account_extension_bindings(accounts)
        except Exception:
            bindings = {}
    for acc in accounts or []:
        info = state["accounts"].get(acc.id, {})
        last_rot = getattr(acc, "last_rotated_at", None)
        bind = bindings.get(acc.id) or {}
        rows.append(
            {
                "id": acc.id,
                "email": getattr(acc, "email", None),
                "auth_user": getattr(acc, "auth_user", "0"),
                "enabled": getattr(acc, "enabled", True),
                "needs_verification": bool(getattr(acc, "needs_verification", False)),
                "rotated_at": last_rot,
                "age_minutes": round((now - last_rot) / 60, 1) if last_rot else None,
                "extension_bound": bool(bind.get("extension_bound", False)),
                "bound_browser_label": bind.get("bound_browser_label"),
                **info,
            }
        )
    state["rows"] = rows
    return state


async def refresh_account(
    account_id: str,
    *,
    reason: str = "keepalive",
    force: bool = False,
) -> dict[str, Any]:
    """把一个账号的 Cookie 续期一次：轮换 → 探活 → 回写 → 解除失效隔离。"""
    from aistudio_api.api.state import runtime_state
    from aistudio_api.infrastructure.account.cookie_parser import (
        load_cookies_from_auth_file,
        probe_aistudio_session,
    )

    account_service = runtime_state.account_service
    if account_service is None:
        return {"ok": False, "error": "服务未初始化"}

    account = account_service.get_account(account_id)
    if account is None:
        return {"ok": False, "error": "账号不存在"}
    if account.needs_verification and not force:
        record_account(account_id, ok=False, error="账号需要身份验证，先完成验证")
        return {"ok": False, "error": "账号需要身份验证"}

    auth_path = account_service.get_account_auth_path(account_id)
    if auth_path is None:
        record_account(account_id, ok=False, error="缺少 auth.json")
        return {"ok": False, "error": "缺少 auth.json"}
    before = load_cookies_from_auth_file(auth_path)
    if not before:
        record_account(account_id, ok=False, error="Cookie 为空")
        return {"ok": False, "error": "Cookie 为空"}
    expected_cookie_id = account.cookie_id or ""

    session = runtime_state.client.session if runtime_state.client else None
    result = await account_service.rotate_account_cookies(account_id, session)
    if result.get("stale") or not account_service.is_cookie_generation_current(
        account_id, expected_cookie_id
    ):
        logger.info(
            "续期过程中检测到账号凭据已重新导入（cookie_id 变化），放弃旧 Cookie 回写: account=%s",
            account_id,
        )
        return {
            "ok": True,
            "stale": True,
            "changed": False,
            "note": "检测到新导入凭证，已跳过旧续期回写",
        }
    status = int(result.get("status") or 0)
    changed = bool(result.get("updated"))
    ok = bool(result.get("ok"))

    # RotateCookies 与 aistudio 首页访问是 Google 刷新滚动凭据的常规动作；
    # 如果两者都没吐出新 SIDCC，只要后续探活显示页面仍是登录态，也应视为保活成功。
    # 反之如果 RotateCookies 返回 401 或首页跳回登录页，再尝试用真实浏览器续期。
    from aistudio_api.infrastructure.account.cookie_parser import (
        warmup_aistudio_session,
    )

    refreshed = load_cookies_from_auth_file(auth_path) if auth_path else {}
    warm = await warmup_aistudio_session(refreshed or before)
    if not account_service.is_cookie_generation_current(account_id, expected_cookie_id):
        logger.info(
            "预热探活期间检测到账号凭据已重新导入，放弃旧 Cookie 合并回写: account=%s",
            account_id,
        )
        return {
            "ok": True,
            "stale": True,
            "changed": False,
            "note": "检测到新导入凭证，已跳过旧续期回写",
        }
    warm_updated = list(warm.get("updated") or [])
    if warm_updated:
        account_service.update_account_cookies(
            account_id=account_id,
            new_cookies={k: (refreshed or before).get(k, "") for k in warm_updated},
            rotated_at=time.time(),
            expected_cookie_id=expected_cookie_id,
        )
        changed = True
    if warm.get("alive") is False:
        ok = False
        status = int(warm.get("status") or 0) or status

    note = None
    if not ok:
        # 轮换失败时用一次轻量探活确认会话是不是真的死了
        alive, probe_note = await probe_aistudio_session(refreshed or before)
        note = probe_note
        probe_failed_network = bool(
            isinstance(probe_note, str) and probe_note.startswith("probe_error:")
        )
        if alive and not probe_failed_network:
            # 某些无 LSID 的导入格式 RotateCookies 会跳过，但 aistudio 会话本身依然存活
            ok = True
            status = int(warm.get("status") or 200)
            note = (
                f"轮换跳过/返回 {result.get('skipped') or status}，但页面会话探活正常"
            )
        elif probe_failed_network:
            # 断网或代理不通时探活本身失败，绝不能误判成续期成功！
            ok = False
            status = 0
            note = f"网络异常，无法连接 Google 验证会话：{probe_note}"
        else:
            ok = False
            note = f"会话已失效：{probe_note or '探活失败'}"
            # 统一走防风控 401 扩展续票协调器（强绑定归属浏览器 + 共用全局冷却，绝不起 Playwright）
            from aistudio_api.application.session_recovery import (
                recover_session_on_401,
            )
            from aistudio_api.infrastructure.browser import extension_bridge

            if extension_bridge.is_connected():
                rec = await recover_session_on_401(
                    account_id=account_id,
                    cookie_id=expected_cookie_id or None,
                    local_reason=f"keepalive_{reason}",
                    tab_reason=f"keepalive_{reason}_tab",
                    allow_tab_fallback=bool(force or reason != "startup"),
                    accept_updated_on_tab=True,
                )
                if rec.recovered and not rec.needs_login:
                    ok = True
                    changed = bool(rec.changed_count or rec.updated_count)
                    status = 200
                    note = f"归属浏览器扩展续票成功（{rec.stage}，更新 {rec.updated_count or rec.changed_count} 个号池账号）"
                elif rec.needs_login:
                    note = "真实浏览器里也是未登录，请在您自己的浏览器打开 Google PG 登录一次"
                else:
                    note = f"归属浏览器扩展续票未成功：{rec.error or '处于防风控冷却或未检测到新 Cookie'}"
            else:
                note = "会话已失效且未检测到扩展在线，请在您的浏览器打开 Google PG 同步或手动导入 Cookie"

    if ok and runtime_state.rotator is not None:
        # 续期成功仅解除「登录态失效」隔离，严格保留当日 429 额度冷却与滴流态
        st = runtime_state.rotator.get_account_stats(account_id)
        if st is not None and st.session_expired:
            runtime_state.rotator.clear_cooldown(account_id, preserve_drip=True)
    if ok and account_service.is_cookie_generation_current(
        account_id, expected_cookie_id
    ):
        # 刷新账号的 last_rotated_at，避免 Age 显示一直变老（仅在代际未变更且读盘成功时回写，严禁回退旧 before）
        latest_disk_cookies = load_cookies_from_auth_file(auth_path)
        if latest_disk_cookies:
            account_service.update_account_cookies(
                account_id=account_id,
                new_cookies=latest_disk_cookies,
                rotated_at=time.time(),
                expected_cookie_id=expected_cookie_id,
            )
    # 如果账号停在被标记失效状态，续期成功时同时记入日志与解除冷却
    record_account(
        account_id,
        ok=ok,
        changed=changed,
        status=status,
        error=None if ok else (result.get("error") or note or "轮换失败"),
        note=note,
    )
    logger.info(
        "Cookie 续期%s: account=%s, reason=%s, status=%s, changed=%s, %s",
        "成功" if ok else "失败",
        account_id,
        reason,
        status,
        changed,
        note or "",
    )
    return {
        "ok": ok,
        "status": status,
        "changed": changed,
        "updated": result.get("updated") or [],
        "note": note,
        "error": None if ok else (result.get("error") or note),
    }


async def refresh_all(
    *,
    reason: str = "keepalive",
    only_ids: list[str] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """批量续期（默认所有启用中的账号）。"""
    from aistudio_api.api.state import runtime_state

    service = runtime_state.account_service
    started = time.perf_counter()
    with _lock:
        # 上一轮如果卡住超过 10 分钟（网络挂起等），直接接管，避免永久「进行中」
        if _state["running"]:
            started_at = _state.get("running_since")
            if started_at is None or time.time() - started_at < 600:
                return {"ok": False, "error": "上一轮续期还在进行中，请稍等"}
            logger.warning("上一轮 Cookie 续期疑似卡住，强制接管")
        run_id = next(_run_id_seq)
        _state["running"] = True
        _state["running_since"] = time.time()
        _state["run_id"] = run_id
        _state["ok"] = 0
        _state["skipped"] = 0
        _state["failed"] = 0
        _state["changed"] = 0
    results: dict[str, Any] = {}
    try:
        from aistudio_api.infrastructure.browser import extension_bridge

        accounts = service.list_accounts() if service is not None else []
        targets = [
            acc
            for acc in accounts
            if (acc.id in only_ids if only_ids else acc.enabled)
            and (force or not getattr(acc, "needs_verification", False))
        ]
        # 优先走真实浏览器扩展被动读取同步（只更新号池已有账号，不主动高频请求 Google）
        bindings = extension_bridge.get_account_extension_bindings(targets)
        ext_covered_ids: set[str] = set()
        ext_online = extension_bridge.is_connected()
        # 如果本次仅针对外部手动导入（未绑定扩展）的单号/子集续期，跳过等待无关浏览器扩展，避免白等 18 秒超时
        has_bound_or_batch = (not only_ids) or any(
            bool((bindings.get(t.id) or {}).get("extension_bound", False))
            for t in targets
        )
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_cookie_keepalive,
        )

        allow_direct_rotate = bool(
            get_configured_cookie_keepalive().get("allow_direct_rotate", False)
        )
        # 开启纯 VPS 无人值守直连续期时，自动禁用扩展保活，避免双端同时轮换触发 Google 风控登出
        if targets and ext_online and has_bound_or_batch and not allow_direct_rotate:
            ext_res = await extension_bridge.request_refresh(
                force_tab=(reason == "manual" or force),
                reason=f"batch_{reason}",
                timeout=18.0,
            )
            if ext_res.get("ok"):
                for m in ext_res.get("matched_accounts") or []:
                    if isinstance(m, dict) and m.get("id"):
                        mid = str(m["id"])
                        ext_covered_ids.add(mid)
                        if any(t.id == mid for t in targets):
                            results[mid] = {
                                "ok": True,
                                "status": 200,
                                "changed": bool(ext_res.get("changed")),
                                "updated": [],
                                "note": "真实浏览器扩展同步",
                                "error": None,
                            }

        # 自动保活/启动自检期间严禁用 Python httpx 直连 accounts.google.com/RotateCookies
        # （Python OpenSSL TLS + 伪造 UA 抢先轮换 PSIDTS/SIDCC 会直接与本机真实浏览器冲突，
        # 触发 Google「设备不安全 / 疑似窃取 Cookie」并强制踢出全部账号）。
        skip_direct_rotation = (not allow_direct_rotate) and (not force or ext_online)
        if reason in ("keepalive", "startup") and not allow_direct_rotate:
            skip_direct_rotation = True
        for acc in targets:
            if acc.id in ext_covered_ids:
                continue
            is_ext_bound = bool(
                (bindings.get(acc.id) or {}).get("extension_bound", False)
            )
            if skip_direct_rotation:
                if not is_ext_bound:
                    note_text = "外部手动导入账号（未绑定本机扩展，无法使用扩展保活；可正常调用，过期后请手动重新导入）"
                elif ext_online:
                    note_text = "扩展在线但该账号所属浏览器未命中，跳过 Python 直连 RotateCookies（避免跨设备风控）"
                else:
                    note_text = "已禁用 Python 直连 RotateCookies（防触发 Google 设备不安全登出，请通过浏览器扩展同步）"
                results[acc.id] = {
                    "ok": False,
                    "skipped": True,
                    "status": 200,
                    "changed": False,
                    "updated": [],
                    "note": note_text,
                    "error": None,
                }
                continue
            try:
                results[acc.id] = await refresh_account(
                    acc.id, reason=reason, force=bool(only_ids)
                )
            except Exception as exc:
                results[acc.id] = {"ok": False, "error": str(exc)}
                record_account(acc.id, ok=False, error=str(exc))
            await asyncio.sleep(0.3)
        ok_count = sum(
            1 for r in results.values() if r.get("ok") and not r.get("skipped")
        )
        skipped_count = sum(1 for r in results.values() if r.get("skipped"))
        failed_count = sum(
            1 for r in results.values() if not r.get("ok") and not r.get("skipped")
        )
        changed_count = sum(1 for r in results.values() if r.get("changed"))
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        run_text = _now_text()
        with _lock:
            if _state.get("run_id") == run_id:
                _state["skipped"] = skipped_count
                _state["ok"] = ok_count
                _state["failed"] = failed_count
                _state["changed"] = changed_count
                _state["last_run"] = time.time()
                _state["last_run_text"] = run_text
                _state["last_duration_ms"] = duration_ms
        logger.info(
            "Cookie 批量续期完成(%s): 成功=%d, 跳过=%d, 失败=%d, 有变化的=%d, 耗时=%.0fms",
            reason,
            ok_count,
            skipped_count,
            failed_count,
            changed_count,
            duration_ms,
        )
        overall_ok = not (failed_count > 0 and ok_count == 0)
        return {
            "ok": overall_ok,
            "ok_count": ok_count,
            "skipped_count": skipped_count,
            "failed_count": failed_count,
            "results": results,
            "summary": snapshot()["last_run_text"],
        }
    finally:
        with _lock:
            if _state.get("run_id") == run_id:
                _state["running"] = False
                _state["running_since"] = None
                _state["run_id"] = None


def allow_browser_attempt(account_id: str) -> bool:
    """浏览器刷新很重，同账号 30 分钟内只试一次。"""
    now = time.time()
    if now - _LAST_BROWSER.get(account_id, 0.0) < _BROWSER_COOLDOWN:
        return False
    _LAST_BROWSER[account_id] = now
    return True


def _safe_interval_minutes(raw: Any, default: float, minimum: float) -> float:
    import math

    if isinstance(raw, bool) or raw is None:
        return max(minimum, default)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return max(minimum, default)
    if not math.isfinite(val) or val <= 0:
        return max(minimum, default)
    return max(minimum, val)


async def silent_browser_keepalive_loop() -> None:
    """真实浏览器扩展静默保活：定时通知扩展在后台无感知刷新一次 PG，并只更新号池已有账号。"""
    import contextlib

    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cookie_keepalive,
    )

    await asyncio.sleep(30.0)
    wake = _get_silent_browser_wake()
    skip_next_refresh = False
    while True:
        wake.clear()
        cfg = get_configured_cookie_keepalive()
        raw_mode = cfg.get("browser_mode")
        mode = "off" if raw_mode is False else str(raw_mode or "off").strip().lower()
        interval = _safe_interval_minutes(
            cfg.get("browser_interval_minutes"), 60.0, 3.0
        )
        if (
            not cfg.get("enabled", True)
            or mode == "off"
            or bool(cfg.get("allow_direct_rotate", False))
        ):
            skip_next_refresh = False
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), timeout=120.0)
            continue
        if not skip_next_refresh:
            try:
                if extension_bridge.is_connected():
                    res = await extension_bridge.request_refresh(
                        force_tab=False,
                        reason="silent_keepalive",
                        timeout=18.0,
                    )
                    logger.info(
                        "扩展无感知刷新: ok=%s, updated=%s, needs_login=%s",
                        res.get("ok"),
                        res.get("updated_count"),
                        res.get("needs_login"),
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("扩展无感知保活异常: %s", exc)
        skip_next_refresh = False
        woken = False
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(wake.wait(), timeout=interval * 60.0)
            woken = True
        if woken:
            # 配置刚变更：按新配置重新进入等待周期，不立即误触发额外一次刷新，也不原地空转
            skip_next_refresh = True


async def bootstrap_browser_cookies_on_startup() -> dict[str, Any]:
    """启动时等待浏览器扩展重连并被动同步本地 Cookie；绝不抢跑用 Python 直连 RotateCookies。"""
    from aistudio_api.api.state import runtime_state
    from aistudio_api.infrastructure.account.cookie_parser import (
        compute_session_anchor,
        load_cookies_from_auth_file,
    )
    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cookie_keepalive,
    )

    service = runtime_state.account_service
    if service is None:
        return {"ok": False, "reason": "no_service"}

    # 给浏览器扩展预留最多 12 秒重连时间（扩展断线重连退避为 5 秒），避免刚重启就误判扩展离线
    for _ in range(12):
        if extension_bridge.is_connected():
            break
        await asyncio.sleep(1.0)

    synced_from_browser = 0
    if extension_bridge.is_connected():
        ext_res = await extension_bridge.request_refresh(
            force_tab=False,
            reason="startup",
            timeout=15.0,
        )
        synced_from_browser = int(ext_res.get("updated_count") or 0)
        return {
            "ok": True,
            "synced_from_browser": synced_from_browser,
            "refreshed": 0,
            "refresh_result": {"ok": True, "results": {}},
        }

    # 默认严格禁止 Python httpx 在启动时直连 accounts.google.com/RotateCookies，
    # 防止与本机 Edge/Chrome 跨 TLS 指纹争抢轮换 PSIDTS/SIDCC 触发 Google 风控全号登出。
    if not bool(get_configured_cookie_keepalive().get("allow_direct_rotate", False)):
        logger.info(
            "启动自检未检测到扩展在线，已跳过 Python 直连 RotateCookies（防触发 Google 设备风控；扩展上线后会自动同步）"
        )
        return {
            "ok": True,
            "synced_from_browser": 0,
            "refreshed": 0,
            "refresh_result": {"ok": True, "results": {}},
        }

    # 仅在用户显式启用 allow_direct_rotate=true（例如无浏览器的纯 Docker/服务器环境）时才执行轻量续期
    accounts = [
        acc
        for acc in service.list_accounts()
        if acc.enabled and not getattr(acc, "needs_verification", False)
    ]
    seen_anchors: set[str] = set()
    targets: list[str] = []
    for acc in accounts:
        apath = service.get_account_auth_path(acc.id)
        cdict = load_cookies_from_auth_file(apath) if apath else {}
        anchor = compute_session_anchor(cdict) if cdict else ""
        if anchor:
            if anchor in seen_anchors:
                continue
            seen_anchors.add(anchor)
        targets.append(acc.id)

    res = (
        await refresh_all(reason="startup", only_ids=targets)
        if targets
        else {"ok": True, "results": {}}
    )
    return {
        "ok": True,
        "synced_from_browser": synced_from_browser,
        "refreshed": len(targets),
        "refresh_result": res,
    }


async def keepalive_loop() -> None:
    """后台保活循环：动态读取间隔配置，按用户设定的分钟数定时调用 refresh_all()。"""
    import contextlib

    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cookie_keepalive,
    )

    cfg = get_configured_cookie_keepalive()
    if cfg.get("enabled", True):
        interval = _safe_interval_minutes(cfg.get("interval_minutes"), 60.0, 1.0) * 60.0
        logger.info("Cookie 自动保活已启动: 每 %.0f 分钟续期一次", interval / 60)
        await asyncio.sleep(3.0)
        try:
            boot = await bootstrap_browser_cookies_on_startup()
            logger.info(
                "启动 Cookie 自检/续期完成: 浏览器直读同步=%d, 续期组数=%d",
                boot.get("synced_from_browser", 0),
                boot.get("refreshed", 0),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("启动 Cookie 自检/续期异常: %s", exc)
    else:
        logger.info("Cookie 自动保活当前处于关闭状态（可在控制台随时开启）")

    wake = _get_keepalive_wake()
    while True:
        cfg = get_configured_cookie_keepalive()
        enabled = bool(cfg.get("enabled", True))
        interval = _safe_interval_minutes(cfg.get("interval_minutes"), 60.0, 1.0) * 60.0
        wake.clear()
        woken = False
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(wake.wait(), timeout=interval if enabled else 120.0)
            woken = True
        if woken:
            # 配置刚变更：按新的间隔重新计时，不立即误触发额外一次刷新
            continue
        cfg = get_configured_cookie_keepalive()
        if not cfg.get("enabled", True):
            continue
        try:
            await refresh_all(reason="keepalive")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Cookie 保活循环异常: %s", exc)


__all__ = [
    "keepalive_loop",
    "notify_config_changed",
    "record_account",
    "refresh_account",
    "refresh_all",
    "silent_browser_keepalive_loop",
    "snapshot",
]
