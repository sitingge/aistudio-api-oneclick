"""请求级「当前尝试账号」上下文。

用于把报错精确归因到具体账号：Gemini/OpenAI 两条协议最终都会经过
``handle_attempt_exception``，那里把本次尝试所用账号写入 ContextVar，
任何后续 ``record_error`` 都会自动带上 ``account_id`` / ``auth_user`` / ``account_email``，
不必在每个抛错点手写参数。

兼容 Python 3.11（官方 Docker 镜像基础版本）：通过 ``create_tracked_task`` 为每个子任务
绑定独立的可变记录槽位，无需依赖 Python 3.12+ 才有的 ``asyncio.Task.get_context()``。
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from contextvars import ContextVar
from typing import Any, TypeVar

T = TypeVar("T")

_current: ContextVar[dict[str, Any] | None] = ContextVar(
    "aistudio_attempt", default=None
)
# 每个由 create_tracked_task 启动的子任务各自持有独立的单元素列表槽位，
# 供外层（或同缓存条目的其他客户端）在 Python 3.11/3.12/3.13 上无差错读取最新尝试账号。
_task_slot: ContextVar[list[dict[str, Any] | None] | None] = ContextVar(
    "aistudio_attempt_slot", default=None
)


def set_attempt_account(
    *,
    account_id: str | None,
    email: str | None = None,
    auth_user: str | None = None,
    model: str | None = None,
    attempt: int | None = None,
) -> None:
    """记录本次尝试所用的账号（None 表示清空）。"""
    slot = _task_slot.get()
    if not account_id:
        _current.set(None)
        if slot is not None:
            slot[0] = None
        return
    info = {
        "account_id": account_id,
        "account_email": email,
        "auth_user": auth_user,
        "model": model,
        "attempt": attempt,
    }
    _current.set(info)
    if slot is not None:
        slot[0] = info


def current_attempt_account() -> dict[str, Any] | None:
    return _current.get()


def clear_attempt_account() -> None:
    _current.set(None)
    slot = _task_slot.get()
    if slot is not None:
        slot[0] = None


def create_tracked_task(coro: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
    """创建带共享尝试账号槽位的 asyncio.Task（兼容 Python 3.11 无 Task.get_context 场景）。"""
    initial = current_attempt_account()
    slot: list[dict[str, Any] | None] = [dict(initial) if isinstance(initial, dict) else None]

    async def _wrapped() -> T:
        _task_slot.set(slot)
        return await coro

    task: asyncio.Task[T] = asyncio.create_task(_wrapped())
    setattr(task, "_aistudio_attempt_slot", slot)
    return task


def sync_attempt_account_from_task(task: Any) -> dict[str, Any] | None:
    """将独立 asyncio.Task 内部记录的尝试账号同步回当前协程上下文。"""
    if task is not None:
        # 1. 优先读取跨 Python 版本共享槽位（兼容 Python 3.11）
        slot = getattr(task, "_aistudio_attempt_slot", None)
        if isinstance(slot, list) and slot and isinstance(slot[0], dict) and slot[0].get("account_id"):
            copied = dict(slot[0])
            _current.set(copied)
            cur_slot = _task_slot.get()
            if cur_slot is not None and cur_slot is not slot:
                cur_slot[0] = copied
            return copied
        # 2. 兜底使用 Python 3.12+ Task.get_context()（兼容非 create_tracked_task 创建的任务）
        get_ctx = getattr(task, "get_context", None)
        if callable(get_ctx):
            try:
                ctx = get_ctx()
                val = ctx.get(_current)
                if isinstance(val, dict) and val.get("account_id"):
                    copied = dict(val)
                    _current.set(copied)
                    cur_slot = _task_slot.get()
                    if cur_slot is not None:
                        cur_slot[0] = copied
                    return copied
            except Exception:
                pass
    return current_attempt_account()


__all__ = [
    "clear_attempt_account",
    "create_tracked_task",
    "current_attempt_account",
    "set_attempt_account",
    "sync_attempt_account_from_task",
]
