"""End-to-end: the tool guard over a real Streamable HTTP ``tools/call``.

Unit coverage of the execution budget lives in ``test_tool_execution_budget.py``.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from starlette.responses import StreamingResponse

from incidentflow_mcp.app import create_app
from incidentflow_mcp.auth.repository import InMemoryTokenRepository
from incidentflow_mcp.config import Settings
from incidentflow_mcp.rate_limit.bucket_keys import BucketKeyResolver
from incidentflow_mcp.rate_limit.identity import ResolvedIdentity
from incidentflow_mcp.rate_limit.policy import DefaultPolicyResolver
from incidentflow_mcp.rate_limit.tool_guard import MCPToolCall, ToolInvocationGuard

_IDENTITY = ResolvedIdentity(
    authenticated=True,
    ip_address="127.0.0.1",
    workspace_id="w1",
    user_id="u1",
    client_id="c1",
    plan="any",
)
_RESULT_EVENT = b'event: message\ndata: {"jsonrpc": "2.0", "id": 1, "result": {"content": []}}\n\n'


def _request() -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [],
        "query_string": b"",
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
        "scheme": "http",
        "http_version": "1.1",
    }

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def _guard(store, *, timeout_seconds: int = 30, concurrency: int = 1):
    settings = Settings(
        _env_file=None,
        redis_url="redis://test-only",
        platform_api_base_url=None,
        tool_concurrency_authenticated=concurrency,
        tool_limit_authenticated_per_min=100,
        tool_timeout_seconds=timeout_seconds,
        expensive_tools="",
    )
    resolver = DefaultPolicyResolver(settings)
    guard = ToolInvocationGuard(store, resolver, BucketKeyResolver())
    return guard, resolver.resolve(_IDENTITY)


def _sse(*chunks: bytes, delay: float = 0.0):
    async def call_next(_: Request) -> StreamingResponse:
        async def body():
            for chunk in chunks:
                await asyncio.sleep(delay)
                yield chunk

        return StreamingResponse(body(), media_type="text/event-stream")

    return call_next


async def _drain(response) -> bytes:
    return b"".join([chunk async for chunk in response.body_iterator])


async def _call(guard, policy, call_next, request_id: int = 1):
    return await guard.guard(
        request=_request(),
        call_next=call_next,
        identity=_IDENTITY,
        policy=policy,
        tool_call=MCPToolCall(request_id=request_id, tool_name="k8s_list_pods"),
    )


def _envelope(body: bytes) -> dict:
    return json.loads(body)["result"]["structuredContent"]


def _add_hardened_tool(app, fn, name: str) -> None:
    """Register a test tool with the same execution wrapper as production tools."""
    from types import MethodType

    from incidentflow_mcp.mcp.compatibility.fastmcp_contracts import (
        run_tool_with_structured_errors,
    )

    server = app.state.mcp_server
    server.add_tool(fn, name=name)
    tool = server._tool_manager._tools[name]
    object.__setattr__(tool, "run", MethodType(run_tool_with_structured_errors, tool))


def test_end_to_end_slow_tool_over_sse_gets_timeout_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        _env_file=None,
        incidentflow_pat="test-secret-token",
        platform_api_base_url=None,
        environment="test",
        log_level="warning",
        redis_url="redis://test-only",
        tool_timeout_seconds=1,
        tool_limit_authenticated_per_min=100,
        expensive_tools="",
    )
    monkeypatch.setattr("incidentflow_mcp.config._settings", settings)
    monkeypatch.setattr("incidentflow_mcp.auth.repository._repo", InMemoryTokenRepository())
    app = create_app()

    outcome: dict[str, bool] = {}

    async def slow_probe() -> dict:
        try:
            await asyncio.sleep(3)
        except asyncio.CancelledError:
            outcome["cancelled"] = True
            raise
        outcome["completed"] = True
        return {"ok": True}

    _add_hardened_tool(app, slow_probe, "slow_probe")
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer test-secret-token",
                "Accept": "application/json, text/event-stream",
                "x-workspace-id": "ws-1",
                "x-user-id": "u-1",
            },
            json={
                "jsonrpc": "2.0",
                "id": 42,
                "method": "tools/call",
                "params": {"name": "slow_probe", "arguments": {}},
            },
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    data_lines = [line for line in response.text.splitlines() if line.startswith("data: ")]
    assert data_lines, response.text
    message = json.loads(data_lines[-1].removeprefix("data: "))
    assert message["id"] == 42
    assert message["result"]["isError"] is True
    error = message["result"]["structuredContent"]["error"]
    assert error["code"] == "TIMEOUT"
    assert error["retryable"] is True
    assert error["details"]["timeout_seconds"] == 1
    assert error["details"]["error_kind"] == "TOOL_TIMEOUT"
    # The tool itself was cancelled at the deadline, not left running.
    assert outcome == {"cancelled": True}


def test_end_to_end_concurrent_calls_respect_the_slot_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real SDK task group: the budget reaches the tool task and caps parallel runs."""
    from concurrent.futures import ThreadPoolExecutor

    settings = Settings(
        _env_file=None,
        incidentflow_pat="test-secret-token",
        platform_api_base_url=None,
        environment="test",
        log_level="warning",
        redis_url="redis://test-only",
        tool_timeout_seconds=10,
        tool_concurrency_authenticated=2,
        tool_concurrency_queue_timeout_seconds=0,
        tool_limit_authenticated_per_min=100,
        expensive_tools="",
    )
    monkeypatch.setattr("incidentflow_mcp.config._settings", settings)
    monkeypatch.setattr("incidentflow_mcp.auth.repository._repo", InMemoryTokenRepository())
    app = create_app()
    state = {"running": 0, "peak": 0}

    async def held_probe() -> dict:
        state["running"] += 1
        state["peak"] = max(state["peak"], state["running"])
        try:
            await asyncio.sleep(0.5)
        finally:
            state["running"] -= 1
        return {"ok": True}

    _add_hardened_tool(app, held_probe, "held_probe")

    def call(client: TestClient, request_id: int) -> dict:
        response = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer test-secret-token",
                "Accept": "application/json, text/event-stream",
                "x-workspace-id": "ws-1",
                "x-user-id": "u-1",
            },
            json={
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": {"name": "held_probe", "arguments": {}},
            },
        )
        lines = [line for line in response.text.splitlines() if line.startswith("data: ")]
        return json.loads(lines[-1].removeprefix("data: "))["result"]

    with TestClient(app, raise_server_exceptions=False) as client:
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda i: call(client, i), range(5)))
        follow_up = call(client, 99)

    errors = [r["structuredContent"]["error"] for r in results if r.get("isError")]
    assert state["peak"] <= 2
    assert len(results) - len(errors) >= 2
    assert errors, "at least one call must be rejected by the slot limit"
    assert {e["details"]["reason"] for e in errors} == {"concurrency_limit"}
    assert follow_up.get("isError") is not True
