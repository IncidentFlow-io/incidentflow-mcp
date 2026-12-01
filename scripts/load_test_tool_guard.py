"""Focused local load test of the MCP tool guard over real Streamable HTTP + SSE.

Runs the real ASGI app under uvicorn on 127.0.0.1 with an in-memory rate-limit
store (no Redis) and a synthetic tool registered with the production execution
wrapper. Scenarios:

1. burst      — N parallel calls of one tool by one user (ChatGPT fan-out).
2. sustained  — K clients loop for a few seconds; throughput and rejections.
3. keepalive  — a slow tool over SSE: are keep-alive pings relayed before the result?
4. hang       — a tool that never finishes: TIMEOUT envelope at the deadline and
                the slot is released for the next call.

Usage::

    uv run python scripts/load_test_tool_guard.py               # current defaults
    uv run python scripts/load_test_tool_guard.py --queue 0     # old behaviour

Not part of the pytest suite; numbers depend on the machine.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import incidentflow_mcp.app as app_module
import incidentflow_mcp.auth.repository as repository
import incidentflow_mcp.config as config_module
from incidentflow_mcp.auth.repository import InMemoryTokenRepository
from incidentflow_mcp.config import Settings
from tests.conftest import InMemoryRateLimitStore

TOKEN = "load-test-token"
_state: dict[str, Any] = {"running": 0, "peak": 0, "tool_seconds": 0.5}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _build_app(*, concurrency: int, queue: float, timeout: int) -> Any:
    settings = Settings(
        _env_file=None,
        incidentflow_pat=TOKEN,
        platform_api_base_url=None,
        environment="test",
        log_level="warning",
        redis_url="redis://load-test",
        tool_timeout_seconds=timeout,
        tool_timeout_overrides="load_hang=3",
        tool_concurrency_authenticated=concurrency,
        tool_concurrency_queue_timeout_seconds=queue,
        tool_limit_authenticated_per_min=10_000,
        rate_limit_authenticated_per_min=10_000,
        expensive_tools="",
    )
    config_module._settings = settings
    repository._repo = InMemoryTokenRepository()
    store = InMemoryRateLimitStore()
    app_module.RedisRateLimitStore = lambda _url: store  # type: ignore[assignment,misc]
    app = app_module.create_app()

    from types import MethodType

    from incidentflow_mcp.mcp.compatibility.fastmcp_contracts import (
        run_tool_with_structured_errors,
    )

    async def load_probe(seconds: float = 0.5) -> dict[str, Any]:
        _state["running"] += 1
        _state["peak"] = max(_state["peak"], _state["running"])
        try:
            await asyncio.sleep(seconds)
        finally:
            _state["running"] -= 1
        return {"ok": True}

    server = app.state.mcp_server
    for name in ("load_probe", "load_hang"):
        server.add_tool(load_probe, name=name)
        tool = server._tool_manager._tools[name]
        object.__setattr__(tool, "run", MethodType(run_tool_with_structured_errors, tool))
    app.state.load_store = store
    return app


async def _call(
    client: httpx.AsyncClient,
    request_id: int,
    seconds: float,
    user: str = "u-1",
    tool: str = "load_probe",
) -> dict[str, Any]:
    started = time.perf_counter()
    pings = 0
    first_byte: float | None = None
    result: dict[str, Any] = {}
    async with client.stream(
        "POST",
        "/mcp",
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "application/json, text/event-stream",
            "x-workspace-id": "ws-1",
            "x-user-id": user,
        },
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": {"seconds": seconds}},
        },
    ) as response:
        async for line in response.aiter_lines():
            if first_byte is None:
                first_byte = time.perf_counter() - started
            if line.startswith(":"):
                pings += 1
            elif line.startswith("data: "):
                result = json.loads(line.removeprefix("data: ")).get("result", {})
    elapsed = time.perf_counter() - started
    error = (result.get("structuredContent") or {}).get("error") if result.get("isError") else None
    return {
        "elapsed": elapsed,
        "pings": pings,
        "ok": error is None and bool(result),
        "reason": (error or {}).get("details", {}).get("reason") if error else None,
        "code": (error or {}).get("code") if error else None,
    }


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def _summary(name: str, results: list[dict[str, Any]]) -> dict[str, Any]:
    latencies = [r["elapsed"] for r in results]
    reasons: dict[str, int] = {}
    for item in results:
        if not item["ok"]:
            key = str(item["reason"] or item["code"])
            reasons[key] = reasons.get(key, 0) + 1
    return {
        "scenario": name,
        "calls": len(results),
        "ok": sum(1 for r in results if r["ok"]),
        "rejected": reasons,
        "p50_s": round(statistics.median(latencies), 3) if latencies else 0,
        "p95_s": round(_pct(latencies, 0.95), 3),
        "max_s": round(max(latencies), 3) if latencies else 0,
        "peak_parallel": _state["peak"],
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--queue", type=float, default=5.0)
    parser.add_argument("--burst", type=int, default=6)
    parser.add_argument("--tool-seconds", type=float, default=1.0)
    args = parser.parse_args()

    import sse_starlette.sse as sse

    sse.EventSourceResponse.DEFAULT_PING_INTERVAL = 1  # fast pings for the keepalive scenario

    import logging

    app = _build_app(concurrency=args.concurrency, queue=args.queue, timeout=30)
    logging.getLogger().setLevel(logging.ERROR)
    for name in ("incidentflow_mcp", "uvicorn", "mcp"):
        logging.getLogger(name).setLevel(logging.ERROR)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    serve = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)

    report: list[dict[str, Any]] = []
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=60) as client:
        _state["peak"] = 0
        burst = await asyncio.gather(
            *(_call(client, i, args.tool_seconds) for i in range(args.burst))
        )
        report.append(_summary(f"burst x{args.burst} ({args.tool_seconds}s tool)", burst))

        _state["peak"] = 0
        sustained: list[dict[str, Any]] = []
        stop_at = time.monotonic() + 5

        async def worker(worker_id: int) -> None:
            n = 0
            while time.monotonic() < stop_at:
                sustained.append(await _call(client, 1000 * worker_id + n, 0.3))
                n += 1

        await asyncio.gather(*(worker(i) for i in range(4)))
        summary = _summary("sustained 4 clients x 5s (0.3s tool)", sustained)
        summary["throughput_per_s"] = round(summary["ok"] / 5, 2)
        report.append(summary)

        _state["peak"] = 0
        users = await asyncio.gather(
            *(_call(client, 3000 + i, args.tool_seconds, user=f"u-{i % 3}") for i in range(6))
        )
        report.append(_summary("6 calls from 3 users (isolation)", users))

        _state["peak"] = 0
        keepalive = await _call(client, 5000, 2.5)
        item = _summary("keepalive 2.5s tool, ping=1s", [keepalive])
        item["pings_before_result"] = keepalive["pings"]
        report.append(item)

        _state["peak"] = 0
        hang = await _call(client, 6000, 30, tool="load_hang")
        follow_up = await _call(client, 6001, 0.1, tool="load_hang")
        item = _summary("hang (30s tool, 3s deadline) + follow-up", [hang, follow_up])
        item["hang_code"] = hang["code"]
        item["hang_elapsed_s"] = round(hang["elapsed"], 2)
        item["follow_up_ok"] = follow_up["ok"]
        item["slots_left"] = dict(app.state.load_store._concurrency)
        report.append(item)

    server.should_exit = True
    await serve
    print(
        json.dumps(
            {"concurrency": args.concurrency, "queue_s": args.queue, "results": report}, indent=2
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
