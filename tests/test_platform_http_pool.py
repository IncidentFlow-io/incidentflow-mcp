"""Calls to platform-api share keep-alive connections without sharing anything else."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from incidentflow_mcp.platform_api.http import (
    close_platform_transport,
    platform_transport,
)


class _Server:
    """Counts TCP connections and records the headers of every request."""

    def __init__(self) -> None:
        self.connections = 0
        self.requests: list[str] = []
        self.writers: list[asyncio.StreamWriter] = []

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self.writers.append(writer)
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                self.requests.append(head.decode().lower())
                writer.write(b"HTTP/1.1 200 OK\r\nSet-Cookie: s=1\r\nContent-Length: 2\r\n\r\nok")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            return
        finally:
            writer.close()


@asynccontextmanager
async def _serve() -> AsyncIterator[tuple[_Server, str]]:
    state = _Server()
    server = await asyncio.start_server(state.handle, "127.0.0.1", 0)
    try:
        yield state, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
    finally:
        await close_platform_transport()
        server.close()


async def _get(url: str, token: str) -> int:
    async with httpx.AsyncClient(timeout=5, transport=platform_transport()) as client:
        response = await client.get(url, headers={"Authorization": f"Bearer {token}"})
    return response.status_code


def test_separate_clients_reuse_one_connection_and_keep_their_own_credentials() -> None:
    async def run() -> None:
        async with _serve() as (server, url):
            assert await _get(url, "tenant-a") == 200
            assert await _get(url, "tenant-b") == 200

            assert server.connections == 1
            assert "bearer tenant-a" in server.requests[0]
            assert "bearer tenant-b" in server.requests[1]
            assert "tenant-a" not in server.requests[1]
            # A cookie set for one caller is not replayed for the next one.
            assert "cookie:" not in server.requests[1]

    asyncio.run(run())


def test_connection_closed_by_the_server_is_replaced() -> None:
    async def run() -> None:
        async with _serve() as (server, url):
            assert await _get(url, "t") == 200
            server.writers[0].close()
            await server.writers[0].wait_closed()
            await asyncio.sleep(0.05)
            assert await _get(url, "t") == 200
            assert server.connections == 2

    asyncio.run(run())


def test_parallel_calls_are_not_queued_behind_each_other() -> None:
    async def run() -> None:
        async with _serve() as (server, url):
            assert await asyncio.gather(*(_get(url, "t") for _ in range(30))) == [200] * 30
            assert server.connections > 1

    asyncio.run(run())


def test_each_event_loop_and_each_shutdown_gets_a_fresh_pool() -> None:
    async def current() -> httpx.AsyncBaseTransport:
        first = platform_transport()
        assert platform_transport() is first
        await close_platform_transport()
        await close_platform_transport()
        assert platform_transport() is not first
        return first

    assert asyncio.run(current()) is not asyncio.run(current())
