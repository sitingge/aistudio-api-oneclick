"""进程级共享 SSLContext 缓存。

Windows 下每次新建 ``httpx.AsyncClient`` / ``httpx.AsyncHTTPTransport`` 都会同步解析
CA 证书链并阻塞 asyncio 事件循环约 0.9~1.3 秒；按 ``http2`` 维度分槽复用已初始化的
``ssl.SSLContext``（避免 HTTP/1.1 与 HTTP/2 互相改写 ALPN），可将客户端构造耗时降到 <1ms。
"""

from __future__ import annotations

import ssl
import threading

_lock = threading.Lock()
_cached_contexts: dict[bool, ssl.SSLContext] = {}


def get_shared_ssl_context(*, http2: bool = False) -> ssl.SSLContext:
    """返回进程级复用的默认 HTTPS SSLContext（遵循 SSL_CERT_FILE / SSL_CERT_DIR / certifi）。"""
    key = bool(http2)
    ctx = _cached_contexts.get(key)
    if ctx is not None:
        return ctx
    with _lock:
        ctx = _cached_contexts.get(key)
        if ctx is None:
            import httpx

            ctx = httpx.create_ssl_context(verify=True, trust_env=True)
            _cached_contexts[key] = ctx
        return ctx


def warmup_shared_ssl_contexts() -> None:
    """在后台线程预先构建 HTTP/1.1 与 HTTP/2 共享 SSLContext，消除首笔请求冷构造开销。"""
    get_shared_ssl_context(http2=False)
    get_shared_ssl_context(http2=True)
