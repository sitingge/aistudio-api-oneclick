"""Local waa-signer subprocess manager using multiplexed stdio NDJSON IPC.

Lifecycle guarantees:
1. Parent-child pipe binding: when Python exits or crashes, the OS closes the
   child's stdin write end, causing Go's stdin reader to hit EOF and exit.
2. Linux kernel PR_SET_PDEATHSIG (SIGTERM) on fork/exec as an extra safeguard.
3. Explicit graceful shutdown (`shutdown` RPC + stdin EOF + wait/terminate/kill)
   and synchronous atexit fallback.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import ctypes
import json
import os
import signal
import subprocess
import sys
from collections import deque
from collections.abc import AsyncGenerator
from pathlib import Path

from aistudio_api.domain.errors import RequestError, TransportError
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("waa.daemon")

_PR_SET_PDEATHSIG = 1
# 请求行上限与 Go 端 maxIPCLineBytes (64 MiB) 严格对齐；
# 响应读取行上限设为 192 MiB，完整容纳 Go 端 maxUnaryBodyBytes (128 MiB) 经 base64 编码 (~171 MiB) 后的单行 JSON。
_MAX_IPC_REQUEST_BYTES = 64 * 1024 * 1024
_MAX_IPC_LINE_BYTES = 192 * 1024 * 1024


def _repo_root() -> Path:
    """Repository root directory (4 levels above this module)."""
    return Path(__file__).resolve().parents[4]


def signer_binary_path(root_dir: Path | None = None) -> Path:
    """Return expected path to the compiled local waa-signer binary."""
    bin_name = "waa-signer.exe" if sys.platform == "win32" else "waa-signer"
    return (root_dir or _repo_root()) / "waa-signer" / "bin" / bin_name


def is_signer_binary_ready(root_dir: Path | None = None) -> bool:
    """Check whether the local waa-signer binary exists and is executable."""
    bin_path = signer_binary_path(root_dir)
    return bin_path.is_file() and (
        sys.platform == "win32" or os.access(bin_path, os.X_OK)
    )


def _missing_binary_message(bin_path: Path) -> str:
    install_cmd = ".\\install.bat" if sys.platform == "win32" else "bash install.sh"
    return (
        f"未检测到本地 WAA 签名器二进制文件: {bin_path}。"
        f"请先运行一键安装编译脚本: {install_cmd}"
    )


def _set_parent_death_signal() -> None:
    """Linux kernel-level hook: child process receives SIGTERM if parent dies."""
    if sys.platform != "linux":
        return
    try:
        libc = ctypes.CDLL(None)
        libc.prctl(_PR_SET_PDEATHSIG, signal.SIGTERM)
    except Exception:
        pass


class LocalSignerProcess:
    """Manages a single local waa-signer child process over multiplexed stdio NDJSON."""

    def __init__(self, binary_path: Path | None = None) -> None:
        self._binary_path = binary_path
        self._proc: asyncio.subprocess.Process | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._start_lock: asyncio.Lock | None = None
        self._write_lock: asyncio.Lock | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, object]]] = {}
        self._streams: dict[int, asyncio.Queue[dict[str, object]]] = {}
        self._active_rpc_ids: set[int] = set()
        self._ready_future: asyncio.Future[dict[str, object]] | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: deque[str] = deque(maxlen=30)
        self._active_proxy: str | None = None

    def _resolve_binary(self) -> Path:
        return self._binary_path or signer_binary_path()

    def _ensure_loop_primitives(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop = loop
            self._start_lock = asyncio.Lock()
            self._write_lock = asyncio.Lock()
        return loop

    @property
    def is_running(self) -> bool:
        return (
            self._proc is not None
            and self._proc.returncode is None
            and self._stdout_task is not None
            and not self._stdout_task.done()
        )

    @property
    def has_active_rpcs(self) -> bool:
        """是否存在正在通过本签名进程传输的流式或非流式 rpc.send 请求。"""
        return bool(self._streams) or bool(self._active_rpc_ids)

    def _build_command(
        self, bin_path: Path, *, proxy_override: str | None = None
    ) -> list[str]:
        from aistudio_api.config import resolve_data_dir, settings

        state_dir = resolve_data_dir() / "waa_workers"
        state_dir.mkdir(parents=True, exist_ok=True)
        cmd = [str(bin_path), "-state-dir", str(state_dir)]
        proxy = (
            proxy_override if proxy_override is not None else (settings.proxy_url or "")
        ).strip()
        # 始终显式传 -proxy（直连/TUN 时传 ""），防止 waa-signer 触发内部 discoverProxy() 偷偷连回残留本地端口
        cmd.extend(["-proxy", proxy])
        timezone = os.getenv("AISTUDIO_TIMEZONE", "").strip()
        if timezone:
            cmd.extend(["-timezone", timezone])
        locale = (os.getenv("AISTUDIO_LOCALE") or os.getenv("WAA_LOCALE") or "").strip()
        if locale:
            cmd.extend(["-locale", locale])
        return cmd

    async def ensure_started(self) -> None:
        """Start the local waa-signer IPC child process if not already running (auto-restarts on proxy switch)."""
        from aistudio_api.config import settings

        loop = self._ensure_loop_primitives()
        assert self._start_lock is not None
        async with self._start_lock:
            current_proxy = (settings.proxy_url or "").strip() or None
            if self.is_running:
                if current_proxy == self._active_proxy:
                    return
                logger.info(
                    "检测到代理变更: %s -> %s，自动重启 waa-signer 以切换新代理",
                    self._active_proxy or "直连/TUN",
                    current_proxy or "直连/TUN",
                )
                await self._stop_unlocked()
            elif self._proc is not None:
                # stdout 读取任务异常退出但子进程残留时，先彻底清理再重建
                await self._stop_unlocked()

            bin_path = self._resolve_binary()
            if not (
                bin_path.is_file()
                and (sys.platform == "win32" or os.access(bin_path, os.X_OK))
            ):
                raise TransportError(_missing_binary_message(bin_path))

            cmd = self._build_command(bin_path, proxy_override=current_proxy or "")
            self._active_proxy = current_proxy
            child_env = os.environ.copy()
            if sys.platform != "win32":
                if not child_env.get("SSL_CERT_FILE"):
                    prefix = child_env.get("PREFIX", "").strip()
                    for cert_cand in (
                        Path(prefix) / "etc" / "tls" / "cert.pem" if prefix else None,
                        Path("/data/data/com.termux/files/usr/etc/tls/cert.pem"),
                        Path("/etc/ssl/certs/ca-certificates.crt"),
                        Path("/etc/pki/tls/certs/ca-bundle.crt"),
                        Path("/etc/ssl/ca-bundle.pem"),
                        Path("/etc/ssl/cert.pem"),
                    ):
                        if cert_cand is not None and cert_cand.is_file():
                            child_env["SSL_CERT_FILE"] = str(cert_cand)
                            break
                if not child_env.get("SSL_CERT_DIR"):
                    prefix = child_env.get("PREFIX", "").strip()
                    for dir_cand in (
                        Path(prefix) / "etc" / "tls" / "certs" if prefix else None,
                        Path("/data/data/com.termux/files/usr/etc/tls/certs"),
                        Path("/system/etc/security/cacerts"),
                        Path("/etc/ssl/certs"),
                    ):
                        if dir_cand is not None and dir_cand.is_dir():
                            child_env["SSL_CERT_DIR"] = str(dir_cand)
                            break
            popen_kwargs: dict[str, object] = {
                "stdin": asyncio.subprocess.PIPE,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
                "cwd": str(bin_path.parent.parent),
                "env": child_env,
                "limit": _MAX_IPC_LINE_BYTES,
            }
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = (
                    subprocess.CREATE_NEW_PROCESS_GROUP
                    | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                )
            elif sys.platform == "linux":
                popen_kwargs["preexec_fn"] = _set_parent_death_signal

            proxy_hint = (
                cmd[cmd.index("-proxy") + 1] if "-proxy" in cmd else ""
            ) or "直连/TUN"
            logger.info(
                "启动本地 WAA IPC 签名进程: %s (proxy=%s)", bin_path, proxy_hint
            )
            ready_future: asyncio.Future[dict[str, object]] = loop.create_future()
            pending: dict[int, asyncio.Future[dict[str, object]]] = {}
            streams: dict[int, asyncio.Queue[dict[str, object]]] = {}
            active_rpc_ids: set[int] = set()
            self._ready_future = ready_future
            self._pending = pending
            self._streams = streams
            self._active_rpc_ids = active_rpc_ids
            self._stderr_tail.clear()
            proc = await asyncio.create_subprocess_exec(*cmd, **popen_kwargs)  # type: ignore[arg-type]
            self._proc = proc
            self._stdout_task = asyncio.create_task(
                self._read_stdout_loop(
                    proc,
                    pending=pending,
                    streams=streams,
                    active_rpc_ids=active_rpc_ids,
                    ready_future=ready_future,
                )
            )
            self._stderr_task = asyncio.create_task(self._read_stderr_loop(proc))

            try:
                ready = await asyncio.wait_for(ready_future, timeout=10.0)
                logger.info(
                    "本地 WAA IPC 签名进程已就绪 (PID=%d, engine=%s)",
                    proc.pid,
                    ready.get("engine", "spidermonkey-159"),
                )
            except Exception as exc:
                tail_hint = "; ".join(list(self._stderr_tail)[-5:])
                await self._stop_unlocked(target_proc=proc)
                suffix = f" (stderr: {tail_hint})" if tail_hint else ""
                raise TransportError(
                    f"本地 WAA 签名进程启动失败: {exc}{suffix}"
                ) from exc

    async def _read_stdout_loop(
        self,
        proc: asyncio.subprocess.Process,
        *,
        pending: dict[int, asyncio.Future[dict[str, object]]],
        streams: dict[int, asyncio.Queue[dict[str, object]]],
        active_rpc_ids: set[int],
        ready_future: asyncio.Future[dict[str, object]] | None,
    ) -> None:
        if proc.stdout is None:
            return
        close_reason = "waa-signer IPC stdout closed"
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError as exc:
                    logger.warning(
                        "忽略非法的 waa-signer IPC 响应: %s (%s)", text[:200], exc
                    )
                    continue
                if not isinstance(msg, dict):
                    continue

                if msg.get("event") == "ready":
                    if ready_future is not None and not ready_future.done():
                        ready_future.set_result(msg)
                    continue

                raw_id = msg.get("id")
                if isinstance(raw_id, int):
                    stream_q = streams.get(raw_id)
                    if stream_q is not None:
                        stream_q.put_nowait(msg)
                        if msg.get("event") in ("done", "error"):
                            streams.pop(raw_id, None)
                        continue
                    fut = pending.pop(raw_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
        except asyncio.CancelledError:
            close_reason = "waa-signer IPC reader cancelled"
            raise
        except Exception as exc:
            close_reason = f"waa-signer IPC stdout error: {exc}"
            logger.warning("读取 waa-signer IPC 输出异常: %s", exc)
        finally:
            if ready_future is not None and not ready_future.done():
                ready_future.set_exception(TransportError(close_reason))
            for fut in list(pending.values()):
                if not fut.done():
                    fut.set_exception(TransportError(close_reason))
            pending.clear()
            for stream_q in list(streams.values()):
                with contextlib.suppress(Exception):
                    stream_q.put_nowait(
                        {"event": "error", "ok": False, "error": close_reason}
                    )
            streams.clear()
            active_rpc_ids.clear()
            # 读取循环退出后若子进程仍在存活（例如 LimitOverrunError），主动终止避免僵尸进程占用
            if proc.returncode is None:
                with contextlib.suppress(Exception):
                    proc.terminate()
            if self._proc is proc:
                self._proc = None

    async def _read_stderr_loop(
        self, proc: asyncio.subprocess.Process | None = None
    ) -> None:
        target = proc or self._proc
        if target is None or target.stderr is None:
            return
        try:
            while True:
                line = await target.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if not text:
                    continue
                self._stderr_tail.append(text)
                if "level=ERROR" in text:
                    logger.error("[waa-signer] %s", text)
                elif "level=WARN" in text:
                    logger.warning("[waa-signer] %s", text)
                else:
                    logger.debug("[waa-signer] %s", text)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def request(
        self,
        method: str,
        params: dict[str, object] | None = None,
        *,
        timeout: float = 95.0,
    ) -> dict[str, object]:
        """Send one IPC request over stdin and await its correlated response."""
        await self.ensure_started()
        loop = self._ensure_loop_primitives()
        proc = self._proc
        pending = self._pending
        active_rpc_ids = self._active_rpc_ids
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise TransportError("本地 WAA 签名进程不可用")

        assert self._write_lock is not None
        self._next_id += 1
        req_id = self._next_id
        payload: dict[str, object] = {"id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode(
            "utf-8", errors="replace"
        )
        if len(encoded) > _MAX_IPC_REQUEST_BYTES:
            raise RequestError(
                413,
                f"请求体过大 ({len(encoded) / (1024 * 1024):.1f} MiB)，超过本地 IPC 单行上限 ({_MAX_IPC_REQUEST_BYTES // (1024 * 1024)} MiB)",
            )

        fut: asyncio.Future[dict[str, object]] = loop.create_future()
        pending[req_id] = fut
        is_rpc_send = method == "rpc.send"
        if is_rpc_send:
            active_rpc_ids.add(req_id)

        try:
            async with self._write_lock:
                proc.stdin.write(encoded)
                await proc.stdin.drain()
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.CancelledError:
            pending.pop(req_id, None)
            if is_rpc_send:
                with contextlib.suppress(Exception):
                    loop.create_task(self._send_cancel(req_id, target_proc=proc))
            raise
        except TimeoutError as exc:
            pending.pop(req_id, None)
            if is_rpc_send:
                await self._send_cancel(req_id, target_proc=proc)
            raise TransportError(f"waa-signer IPC 请求超时 ({method})") from exc
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            pending.pop(req_id, None)
            await self.stop(target_proc=proc)
            raise TransportError(f"waa-signer IPC 管道中断: {exc}") from exc
        except Exception:
            pending.pop(req_id, None)
            raise
        finally:
            if is_rpc_send:
                active_rpc_ids.discard(req_id)

    async def _send_cancel(
        self,
        target_id: int,
        *,
        target_proc: asyncio.subprocess.Process | None = None,
    ) -> None:
        proc = target_proc or self._proc
        if (
            proc is None
            or proc.stdin is None
            or proc.returncode is not None
            or self._write_lock is None
        ):
            return
        self._next_id += 1
        cancel_id = self._next_id
        payload = {
            "id": cancel_id,
            "method": "rpc.cancel",
            "params": {"targetId": target_id},
        }
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode(
            "utf-8", errors="replace"
        )
        with contextlib.suppress(Exception):
            async with self._write_lock:
                proc.stdin.write(encoded)
                await proc.stdin.drain()

    async def stream_request(
        self,
        method: str,
        params: dict[str, object] | None = None,
        *,
        timeout: float = 900.0,
    ) -> AsyncGenerator[dict[str, object], None]:
        """Send a streaming IPC request and yield correlated events until done/error."""
        await self.ensure_started()
        self._ensure_loop_primitives()
        proc = self._proc
        streams = self._streams
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise TransportError("本地 WAA 签名进程不可用")

        assert self._write_lock is not None
        self._next_id += 1
        req_id = self._next_id
        payload: dict[str, object] = {"id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode(
            "utf-8", errors="replace"
        )
        if len(encoded) > _MAX_IPC_REQUEST_BYTES:
            raise RequestError(
                413,
                f"请求体过大 ({len(encoded) / (1024 * 1024):.1f} MiB)，超过本地 IPC 单行上限 ({_MAX_IPC_REQUEST_BYTES // (1024 * 1024)} MiB)",
            )

        queue: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        streams[req_id] = queue

        finished = False
        try:
            async with self._write_lock:
                proc.stdin.write(encoded)
                await proc.stdin.drain()
            while True:
                msg = await asyncio.wait_for(queue.get(), timeout=timeout)
                ev = str(msg.get("event") or "")
                if ev in ("done", "error") or (not ev and "ok" in msg):
                    finished = True
                yield msg
                if finished:
                    break
        except TimeoutError as exc:
            raise TransportError(f"waa-signer IPC 流式请求超时 ({method})") from exc
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            await self.stop(target_proc=proc)
            raise TransportError(f"waa-signer IPC 管道中断: {exc}") from exc
        finally:
            streams.pop(req_id, None)
            if not finished:
                # 协程处于 CancelledError 取消态时，直接 await _send_cancel 会再次被取消中断，
                # 通过独立后台短任务发取消帧，确保 Go 端及时收到 rpc.cancel 并释放并发槽位。
                with contextlib.suppress(Exception):
                    asyncio.get_running_loop().create_task(
                        self._send_cancel(req_id, target_proc=proc)
                    )

    async def health(self, *, timeout: float = 5.0) -> dict[str, object]:
        """Query local IPC signer health and active worker count."""
        return await self.request("health", timeout=timeout)

    async def sync_proxy(self, new_proxy: str | None) -> bool:
        """Stop the running waa-signer when its active egress proxy differs from ``new_proxy``."""
        normalized = (new_proxy or "").strip() or None
        if not self.is_running or normalized == self._active_proxy:
            return False
        self._ensure_loop_primitives()
        assert self._start_lock is not None
        async with self._start_lock:
            if not self.is_running or normalized == self._active_proxy:
                return False
            logger.info(
                "同步切换 waa-signer 出口代理: %s -> %s（停止旧签名进程待下次重建）",
                self._active_proxy or "直连/TUN",
                normalized or "直连/TUN",
            )
            await self._stop_unlocked()
            return True

    async def _stop_unlocked(
        self,
        *,
        target_proc: asyncio.subprocess.Process | None = None,
    ) -> None:
        """在已持有 _start_lock 时停止子进程并清理状态，防止并发误杀新进程。"""
        if target_proc is not None and self._proc is not target_proc:
            return
        proc = self._proc
        self._proc = None
        stdout_task, self._stdout_task = self._stdout_task, None
        stderr_task, self._stderr_task = self._stderr_task, None
        pending, self._pending = self._pending, {}
        streams, self._streams = self._streams, {}
        active_rpc_ids, self._active_rpc_ids = self._active_rpc_ids, set()
        ready_future, self._ready_future = self._ready_future, None
        self._active_proxy = None

        if proc is not None and proc.returncode is None:
            pid = proc.pid
            logger.info("停止本地 WAA IPC 签名进程 (PID %d)", pid)
            if proc.stdin is not None:
                with contextlib.suppress(Exception):
                    self._next_id += 1
                    shutdown_msg = (
                        json.dumps({"id": self._next_id, "method": "shutdown"}) + "\n"
                    ).encode("utf-8")
                    proc.stdin.write(shutdown_msg)
                    await proc.stdin.drain()
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                with contextlib.suppress(Exception):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except TimeoutError:
                    with contextlib.suppress(Exception):
                        proc.kill()
                        await proc.wait()

        for task in (stdout_task, stderr_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        stop_err = TransportError("本地 WAA 签名进程已停止")
        if ready_future is not None and not ready_future.done():
            ready_future.set_exception(stop_err)
        for fut in list(pending.values()):
            if not fut.done():
                fut.set_exception(stop_err)
        pending.clear()
        for stream_q in list(streams.values()):
            with contextlib.suppress(Exception):
                stream_q.put_nowait(
                    {"event": "error", "ok": False, "error": "waa-signer stopped"}
                )
        streams.clear()
        active_rpc_ids.clear()

    async def stop(
        self,
        *,
        target_proc: asyncio.subprocess.Process | None = None,
    ) -> None:
        """Gracefully shut down the local waa-signer child process under _start_lock."""
        self._ensure_loop_primitives()
        assert self._start_lock is not None
        async with self._start_lock:
            await self._stop_unlocked(target_proc=target_proc)

    def stop_sync(self) -> None:
        """Best-effort synchronous cleanup for interpreter exit (atexit)."""
        proc = self._proc
        self._proc = None
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(Exception):
            if proc.stdin is not None:
                proc.stdin.close()
        with contextlib.suppress(Exception):
            proc.terminate()


_signer_process: LocalSignerProcess | None = None


def get_signer_process() -> LocalSignerProcess:
    """Return the shared singleton local IPC signer process manager."""
    global _signer_process
    if _signer_process is None:
        _signer_process = LocalSignerProcess()
    return _signer_process


async def ensure_signer_ready() -> None:
    """Verify binary and start local waa-signer IPC process on service startup."""
    bin_path = signer_binary_path()
    if not is_signer_binary_ready():
        logger.error("%s", _missing_binary_message(bin_path))
        return
    try:
        await get_signer_process().ensure_started()
    except Exception as exc:
        logger.warning("预启动本地 WAA IPC 签名进程失败（将在首次请求时重试）: %s", exc)


async def sync_signer_proxy(new_proxy: str | None) -> bool:
    """Stop shared waa-signer if running on a different proxy so next sign uses ``new_proxy``."""
    if _signer_process is None:
        return False
    return await _signer_process.sync_proxy(new_proxy)


async def stop_signer_daemon() -> None:
    """Stop the shared local waa-signer IPC process cleanly."""
    if _signer_process is not None:
        await _signer_process.stop()


def _atexit_cleanup() -> None:
    if _signer_process is not None:
        _signer_process.stop_sync()


atexit.register(_atexit_cleanup)
