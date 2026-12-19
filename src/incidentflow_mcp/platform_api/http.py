"""Shared HTTP settings for short-lived platform-api clients."""

from __future__ import annotations

import asyncio
import ssl
from functools import lru_cache
from weakref import WeakKeyDictionary

import httpx

# Well below platform-api's own keep-alive (3700 s), so it never closes one in use.
_KEEPALIVE_SECONDS = 30.0


@lru_cache(maxsize=1)
def shared_ssl_context() -> ssl.SSLContext:
    """httpx's default TLS context, built once.

    Every ``httpx.AsyncClient()`` otherwise re-reads the CA bundle, which blocks the
    event loop for several milliseconds per platform call.
    """
    return httpx.create_ssl_context()


class _PooledTransport(httpx.AsyncBaseTransport):
    """Connection pool that outlives the short-lived clients using it.

    ``async with httpx.AsyncClient(...)`` closes its transport on exit; here that must
    not close the shared connections. Headers, cookies and timeouts stay per client.
    """

    def __init__(self, inner: httpx.AsyncHTTPTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        return None

    async def close_pool(self) -> None:
        await self._inner.aclose()


# A connection belongs to the event loop that opened it.
_pools: WeakKeyDictionary[asyncio.AbstractEventLoop, _PooledTransport] = WeakKeyDictionary()


def platform_transport() -> httpx.AsyncBaseTransport:
    """Shared keep-alive connections to platform-api.

    A new client per call paid for a DNS lookup and a TCP connect every time: median
    69 ms against 9 ms on a kept connection (measured on DEMO, 2026-12-19).
    """
    loop = asyncio.get_running_loop()
    pool = _pools.get(loop)
    if pool is None:
        pool = _PooledTransport(
            httpx.AsyncHTTPTransport(
                verify=shared_ssl_context(),
                limits=httpx.Limits(
                    # Callers bound their own concurrency; the pool must not queue them.
                    max_connections=None,
                    max_keepalive_connections=20,
                    keepalive_expiry=_KEEPALIVE_SECONDS,
                ),
            )
        )
        _pools[loop] = pool
    return pool


async def close_platform_transport() -> None:
    """Close the pool of the running event loop (process shutdown)."""
    pool = _pools.pop(asyncio.get_running_loop(), None)
    if pool is not None:
        await pool.close_pool()
