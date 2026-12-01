"""MCP-002 / MCP-003: concurrency slot and deadline at the tool execution boundary.

In stateless Streamable HTTP mode the MCP SDK runs a tool in its own task group,
so the HTTP stream ending does not stop the tool. These tests drive the guard the
way production does: the HTTP guard prepares the budget, and the tool runs in a
separate task that inherits the context (``asyncio.create_task`` copies it, as the
SDK's task group does).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import Any

import pytest
from fastapi import Request
from starlette.responses import StreamingResponse

from incidentflow_mcp.config import Settings
from incidentflow_mcp.rate_limit.bucket_keys import BucketKeyResolver
from incidentflow_mcp.rate_limit.execution import (
    ToolBudgetExceeded,
    ToolExecutionBudget,
    remaining_deadline_seconds,
    reset_current_budget,
    run_within_budget,
    set_current_budget,
)
from incidentflow_mcp.rate_limit.identity import ResolvedIdentity
from incidentflow_mcp.rate_limit.metrics import (
    mcp_tool_active_executions,
    mcp_tool_cancellations_total,
)
from incidentflow_mcp.rate_limit.policy import DefaultPolicyResolver
from incidentflow_mcp.rate_limit.tool_guard import MCPToolCall, ToolInvocationGuard

_TOOL = "k8s_list_pods"


def _identity(workspace: str = "w1", user: str = "u1") -> ResolvedIdentity:
    return ResolvedIdentity(
        authenticated=True,
        ip_address="127.0.0.1",
        workspace_id=workspace,
        user_id=user,
        client_id="c1",
        plan="any",
    )


def _value(metric: Any) -> float:
    return float(metric._value.get())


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


def _guard(
    store,
    *,
    timeout_seconds: int = 30,
    concurrency: int = 1,
    queue: float = 0.0,
    bucket_scope: str = "principal",
):
    settings = Settings(
        _env_file=None,
        tool_concurrency_queue_timeout_seconds=queue,
        rate_limit_authenticated_bucket_scope=bucket_scope,
        redis_url="redis://test-only",
        platform_api_base_url=None,
        tool_concurrency_authenticated=concurrency,
        tool_limit_authenticated_per_min=1000,
        tool_timeout_seconds=timeout_seconds,
        expensive_tools="",
    )
    resolver = DefaultPolicyResolver(settings)
    return ToolInvocationGuard(store, resolver, BucketKeyResolver()), resolver


def _counting_budget(
    *, timeout_seconds: int = 30, limit: int = 1, state: dict[str, int] | None = None
) -> ToolExecutionBudget:
    counters = state if state is not None else {}
    counters.setdefault("active", 0)
    counters.setdefault("releases", 0)

    async def acquire() -> bool:
        if counters["active"] >= limit:
            return False
        counters["active"] += 1
        return True

    async def release() -> None:
        counters["active"] -= 1
        counters["releases"] += 1

    return ToolExecutionBudget(
        tool_name=_TOOL,
        timeout_seconds=timeout_seconds,
        concurrency_limit=limit,
        policy_name="test",
        acquire=acquire,
        release=release,
    )


async def _run_in_tool_task(budget: ToolExecutionBudget, fn) -> Any:
    token = set_current_budget(budget)
    try:
        task = asyncio.create_task(run_within_budget(_TOOL, fn))
    finally:
        reset_current_budget(token)
    return await task


# --- budget unit tests -------------------------------------------------------


async def test_without_budget_the_tool_runs_unguarded() -> None:
    async def tool() -> str:
        return "ok"

    assert await run_within_budget(_TOOL, tool) == "ok"


async def test_slot_is_held_for_the_whole_execution_and_released_once() -> None:
    state: dict[str, int] = {}
    started = asyncio.Event()
    finish = asyncio.Event()

    async def slow() -> str:
        started.set()
        await finish.wait()
        return "done"

    first = asyncio.create_task(_run_in_tool_task(_counting_budget(state=state), slow))
    await started.wait()
    assert state["active"] == 1

    async def fast() -> str:
        return "fast"

    with pytest.raises(ToolBudgetExceeded) as rejected:
        await _run_in_tool_task(_counting_budget(state=state), fast)
    assert rejected.value.fields["details"]["reason"] == "concurrency_limit"
    assert rejected.value.fields["retryable"] is True

    finish.set()
    assert await first == "done"
    assert state == {"active": 0, "releases": 1}
    assert await _run_in_tool_task(_counting_budget(state=state), fast) == "fast"
    assert state == {"active": 0, "releases": 2}


async def test_timeout_cancels_the_tool_and_releases_the_slot() -> None:
    state: dict[str, int] = {}
    outcome: dict[str, bool] = {}

    async def hangs() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            outcome["cancelled"] = True
            raise

    timeouts_before = _value(mcp_tool_active_executions)
    started = time.monotonic()
    with pytest.raises(ToolBudgetExceeded) as exc_info:
        await _run_in_tool_task(_counting_budget(timeout_seconds=1, state=state), hangs)
    elapsed = time.monotonic() - started

    fields = exc_info.value.fields
    assert fields["code"] == "TIMEOUT"
    assert fields["retryable"] is True
    assert fields["details"]["timeout_seconds"] == 1
    assert fields["details"]["error_kind"] == "TOOL_TIMEOUT"
    assert outcome == {"cancelled": True}
    assert elapsed < 1.5
    assert state == {"active": 0, "releases": 1}
    assert _value(mcp_tool_active_executions) == timeouts_before


async def test_tool_exception_releases_the_slot() -> None:
    state: dict[str, int] = {}

    async def boom() -> None:
        raise RuntimeError("tool failed")

    with pytest.raises(RuntimeError):
        await _run_in_tool_task(_counting_budget(state=state), boom)
    assert state == {"active": 0, "releases": 1}


async def test_client_disconnect_cancels_the_running_tool() -> None:
    state: dict[str, int] = {}
    outcome: dict[str, bool] = {}
    started = asyncio.Event()
    budget = _counting_budget(state=state)
    cancellations_before = _value(mcp_tool_cancellations_total)

    async def slow() -> None:
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            outcome["cancelled"] = True
            raise

    task = asyncio.create_task(_run_in_tool_task(budget, slow))
    await started.wait()
    budget.abort()
    with pytest.raises(ToolBudgetExceeded) as exc_info:
        await task

    assert exc_info.value.fields["details"]["reason"] == "client_cancelled"
    assert outcome == {"cancelled": True}
    assert state == {"active": 0, "releases": 1}
    assert _value(mcp_tool_cancellations_total) == cancellations_before + 1


async def test_outer_cancellation_propagates_and_releases_the_slot() -> None:
    state: dict[str, int] = {}
    started = asyncio.Event()
    gauge_before = _value(mcp_tool_active_executions)

    async def slow() -> None:
        started.set()
        await asyncio.sleep(10)

    task = asyncio.create_task(_run_in_tool_task(_counting_budget(state=state), slow))
    await started.wait()
    assert _value(mcp_tool_active_executions) == gauge_before + 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert state == {"active": 0, "releases": 1}
    assert _value(mcp_tool_active_executions) == gauge_before


async def test_budget_is_consumed_once_and_only_by_its_own_tool() -> None:
    state: dict[str, int] = {}
    budget = _counting_budget(state=state)
    token = set_current_budget(budget)
    try:

        async def other() -> str:
            return "other"

        # A different tool name never consumes this call's budget.
        assert await run_within_budget("logs_query", other) == "other"
        assert state["active"] == 0 and not budget.consumed
    finally:
        reset_current_budget(token)


async def test_remaining_deadline_caps_downstream_timeouts() -> None:
    assert remaining_deadline_seconds(15.0) == 15.0
    budget = _counting_budget(timeout_seconds=2)
    token = set_current_budget(budget)
    try:
        assert remaining_deadline_seconds(15.0) <= 2.0
        assert remaining_deadline_seconds(0.5) == 0.5
    finally:
        reset_current_budget(token)


# --- through the HTTP guard ---------------------------------------------------


def _tool_endpoint(tool, *, keep_stream_open: float = 0.0):
    """Fake MCP app: run the tool in its own task (like the SDK) and stream the result."""

    async def call_next(_: Request) -> StreamingResponse:
        async def execute() -> bytes:
            try:
                result = await run_within_budget(_TOOL, tool)
                payload: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "result": result}
            except ToolBudgetExceeded as exc:
                payload = {"jsonrpc": "2.0", "id": 1, "result": {"error": exc.fields}}
            return b"event: message\ndata: " + json.dumps(payload, default=str).encode() + b"\n\n"

        task = asyncio.create_task(execute())

        async def body():
            yield await asyncio.shield(task)
            if keep_stream_open:
                await asyncio.sleep(keep_stream_open)

        return StreamingResponse(body(), media_type="text/event-stream")

    return call_next


async def _guarded_call(guard, resolver, identity, call_next, request_id: int = 1):
    return await guard.guard(
        request=_request(),
        call_next=call_next,
        identity=identity,
        policy=resolver.resolve(identity),
        tool_call=MCPToolCall(request_id=request_id, tool_name=_TOOL),
    )


async def _drain(response) -> dict[str, Any]:
    body = b"".join([chunk async for chunk in response.body_iterator])
    return json.loads(body.split(b"data: ", 1)[1])


async def test_limit_of_five_is_never_exceeded_and_capacity_recovers(rate_limit_store) -> None:
    guard, resolver = _guard(rate_limit_store, concurrency=5)
    running = 0
    peak = 0
    gauge_before = _value(mcp_tool_active_executions)

    async def slow_tool() -> dict[str, bool]:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(0.2)
        finally:
            running -= 1
        return {"ok": True}

    async def one(i: int) -> dict[str, Any]:
        response = await _guarded_call(
            guard, resolver, _identity(), _tool_endpoint(slow_tool), request_id=i
        )
        return await _drain(response)

    results = await asyncio.gather(*(one(i) for i in range(8)))
    rejected = [r for r in results if "error" in r["result"]]
    succeeded = [r for r in results if r["result"] == {"ok": True}]

    assert peak <= 5
    assert len(succeeded) == 5
    assert len(rejected) == 3
    assert {r["result"]["error"]["details"]["reason"] for r in rejected} == {"concurrency_limit"}
    assert rate_limit_store._concurrency == {}
    assert _value(mcp_tool_active_executions) == gauge_before

    # Capacity returns to normal after the burst.
    again = await asyncio.gather(*(one(i) for i in range(5)))
    assert all(r["result"] == {"ok": True} for r in again)


async def test_idle_open_stream_does_not_hold_a_slot(rate_limit_store) -> None:
    guard, resolver = _guard(rate_limit_store, concurrency=1)

    async def fast_tool() -> dict[str, bool]:
        return {"ok": True}

    first = await _guarded_call(
        guard, resolver, _identity(), _tool_endpoint(fast_tool, keep_stream_open=0.5)
    )
    iterator = first.body_iterator.__aiter__()
    await iterator.__anext__()  # the result was relayed; the stream stays open
    assert rate_limit_store._concurrency == {}

    second = await _guarded_call(guard, resolver, _identity(), _tool_endpoint(fast_tool), 2)
    assert (await _drain(second))["result"] == {"ok": True}
    await iterator.aclose()


async def test_client_disconnect_before_result_cancels_the_tool(rate_limit_store) -> None:
    guard, resolver = _guard(rate_limit_store, concurrency=1)
    outcome: dict[str, bool] = {}
    started = asyncio.Event()

    async def slow_tool() -> None:
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            outcome["cancelled"] = True
            raise

    response = await _guarded_call(guard, resolver, _identity(), _tool_endpoint(slow_tool))
    iterator = response.body_iterator.__aiter__()
    pending = asyncio.create_task(iterator.__anext__())
    await started.wait()
    pending.cancel()  # client went away mid-stream: the ASGI send loop is cancelled
    with contextlib.suppress(asyncio.CancelledError):
        await pending
    await iterator.aclose()
    for _ in range(20):
        if outcome:
            break
        await asyncio.sleep(0.01)

    assert outcome == {"cancelled": True}
    assert rate_limit_store._concurrency == {}


async def test_workspaces_do_not_share_concurrency_slots(rate_limit_store) -> None:
    guard, resolver = _guard(rate_limit_store, concurrency=1)
    release = asyncio.Event()

    async def blocking_tool() -> dict[str, bool]:
        await release.wait()
        return {"ok": True}

    async def fast_tool() -> dict[str, bool]:
        return {"ok": True}

    busy = await _guarded_call(
        guard, resolver, _identity("w1", "u1"), _tool_endpoint(blocking_tool)
    )
    pending = asyncio.create_task(_drain(busy))
    await asyncio.sleep(0.05)

    same = await _guarded_call(guard, resolver, _identity("w1", "u1"), _tool_endpoint(fast_tool), 2)
    other = await _guarded_call(
        guard, resolver, _identity("w2", "u2"), _tool_endpoint(fast_tool), 3
    )
    assert (await _drain(same))["result"]["error"]["details"]["reason"] == "concurrency_limit"
    assert (await _drain(other))["result"] == {"ok": True}

    release.set()
    assert (await pending)["result"] == {"ok": True}
    assert rate_limit_store._concurrency == {}


async def test_stream_backstop_emits_timeout_when_the_tool_never_answers(
    rate_limit_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("incidentflow_mcp.rate_limit.tool_guard.STREAM_GRACE_SECONDS", 0)
    guard, resolver = _guard(rate_limit_store, timeout_seconds=1)

    async def call_next(_: Request) -> StreamingResponse:
        async def body():
            await asyncio.sleep(5)  # a transport that never relays the result
            yield b""

        return StreamingResponse(body(), media_type="text/event-stream")

    response = await _guarded_call(guard, resolver, _identity(), call_next, request_id=7)
    message = await _drain(response)
    assert message["id"] == 7
    error = message["result"]["structuredContent"]["error"]
    assert error["code"] == "TIMEOUT"
    assert error["details"]["timeout_seconds"] == 1


async def test_agent_command_timeout_is_capped_by_the_tool_budget(monkeypatch) -> None:
    """MCP-003: the remaining tool deadline is propagated to the Kubernetes agent."""
    import httpx

    from incidentflow_mcp.platform_api.agent_commands_client import (
        PlatformAPIAgentCommandsClient,
    )

    sent: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.update(json.loads(request.content))
        return httpx.Response(200, json={"status": "succeeded", "data": {}})

    real_client = httpx.AsyncClient

    def fake_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        sent["http_timeout"] = kwargs.get("timeout")
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", fake_client)
    settings = Settings(
        _env_file=None, platform_api_base_url="https://platform.example", environment="test"
    )
    client = PlatformAPIAgentCommandsClient(settings)
    token = set_current_budget(_counting_budget(timeout_seconds=4))
    try:
        await client.send_agent_command(
            cluster_id="c1",
            action="list_pods",
            params={"namespace": "default"},
            bearer_token="t",
            timeout_seconds=30,
        )
    finally:
        reset_current_budget(token)

    assert sent["timeout_seconds"] <= 4
    assert sent["http_timeout"] <= 4.01


async def test_burst_waits_in_the_bounded_queue_instead_of_failing(rate_limit_store) -> None:
    """ChatGPT-style burst: 6 parallel calls, limit 2, 0.2 s tools -> all succeed."""
    guard, resolver = _guard(rate_limit_store, concurrency=2, queue=2.0)
    running = 0
    peak = 0

    async def slow_tool() -> dict[str, bool]:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(0.2)
        finally:
            running -= 1
        return {"ok": True}

    async def one(i: int) -> dict[str, Any]:
        response = await _guarded_call(
            guard, resolver, _identity(), _tool_endpoint(slow_tool), request_id=i
        )
        return await _drain(response)

    results = await asyncio.gather(*(one(i) for i in range(6)))
    assert all(r["result"] == {"ok": True} for r in results)
    assert peak <= 2
    assert rate_limit_store._concurrency == {}


async def test_queue_wait_is_bounded_and_then_rejects(rate_limit_store) -> None:
    guard, resolver = _guard(rate_limit_store, concurrency=1, queue=0.3)
    release = asyncio.Event()

    async def blocking_tool() -> dict[str, bool]:
        await release.wait()
        return {"ok": True}

    busy = await _guarded_call(guard, resolver, _identity(), _tool_endpoint(blocking_tool))
    pending = asyncio.create_task(_drain(busy))
    await asyncio.sleep(0.05)

    started = time.monotonic()
    queued = await _guarded_call(guard, resolver, _identity(), _tool_endpoint(blocking_tool), 2)
    rejected = await _drain(queued)
    waited = time.monotonic() - started

    assert rejected["result"]["error"]["details"]["reason"] == "concurrency_limit"
    assert 0.25 <= waited < 1.0
    release.set()
    assert (await pending)["result"] == {"ok": True}
    assert rate_limit_store._concurrency == {}


async def test_execution_timeout_is_independent_of_queue_wait() -> None:
    state: dict[str, int] = {"active": 1}
    budget = _counting_budget(timeout_seconds=1, limit=1, state=state)
    budget.queue_timeout_seconds = 1

    async def release_initial_call() -> None:
        await asyncio.sleep(0.55)
        state["active"] = 0

    async def tool() -> str:
        assert remaining_deadline_seconds(2) > 0.9
        await asyncio.sleep(0.55)
        return "finished"

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(release_initial_call())
        assert await _run_in_tool_task(budget, tool) == "finished"
    assert state == {"active": 0, "releases": 1}


async def test_two_replicas_share_redis_leases() -> None:
    import os
    from statistics import median
    from uuid import uuid4

    from incidentflow_mcp.rate_limit.execution import current_budget
    from incidentflow_mcp.rate_limit.redis_store import RedisRateLimitStore

    url = os.getenv("INCIDENTFLOW_TEST_REDIS_URL")
    if not url:
        pytest.skip("set INCIDENTFLOW_TEST_REDIS_URL to an isolated local Redis")
    prefix = f"incidentflow-test:{uuid4()}"
    stores = [RedisRateLimitStore(url, key_prefix=prefix) for _ in range(2)]
    replicas = [_guard(store, concurrency=2, queue=2) for store in stores]
    active = peak = 0

    async def request(index: int) -> tuple[float, float, float]:
        nonlocal active, peak
        started = time.monotonic()
        phases: dict[str, float] = {}

        async def tool() -> dict[str, bool]:
            nonlocal active, peak
            budget = current_budget()
            assert budget is not None
            admission_finished = time.monotonic()
            phases["wait"] = admission_finished - phases["dispatched"]
            active += 1
            peak = max(active, peak)
            try:
                await asyncio.sleep(0.1)
            finally:
                active -= 1
                phases["execution"] = time.monotonic() - admission_finished
            return {"ok": True}

        endpoint = _tool_endpoint(tool)

        async def dispatch(req: Request) -> StreamingResponse:
            phases["dispatched"] = time.monotonic()
            return await endpoint(req)

        guard, resolver = replicas[index % 2]
        response = await _guarded_call(guard, resolver, _identity(), dispatch, index)
        assert (await _drain(response))["result"] == {"ok": True}
        total = time.monotonic() - started
        return phases["wait"], phases["execution"], total - phases["wait"] - phases["execution"]

    try:
        samples = await asyncio.gather(*(request(i) for i in range(6)))
        assert peak == 2 and active == 0
        for label, measurements in zip(
            ("admission", "execution", "transport"), zip(*samples, strict=True), strict=True
        ):
            print(f"{label}_median_ms={median(measurements) * 1000:.2f}")

        # Both users in w1 share its execution limit even on different replicas.
        # A request from the same user in w2 has separate capacity.
        ws_replicas = [
            _guard(store, concurrency=1, queue=0.25, bucket_scope="workspace") for store in stores
        ]
        started, finish = asyncio.Event(), asyncio.Event()

        async def hold_tool() -> dict[str, bool]:
            started.set()
            await finish.wait()
            return {"ok": True}

        async def quick_tool() -> dict[str, bool]:
            return {"ok": True}

        async def in_workspace(replica, workspace, user, tool):
            guard, resolver = ws_replicas[replica]
            return await _drain(
                await _guarded_call(
                    guard, resolver, _identity(workspace, user), _tool_endpoint(tool)
                )
            )

        held = asyncio.create_task(in_workspace(0, "w1", "u1", hold_tool))
        try:
            await asyncio.wait_for(started.wait(), 1)
            assert (await in_workspace(1, "w2", "u1", quick_tool))["result"] == {"ok": True}
            before = time.monotonic()
            rejected = await asyncio.wait_for(in_workspace(1, "w1", "u2", quick_tool), 1)
            assert time.monotonic() - before >= 0.20
            assert rejected["result"]["error"]["details"]["reason"] == "concurrency_limit"
            assert not await stores[0]._client.keys(f"{prefix}:concurrency-leases:tool-queue:*")
        finally:
            finish.set()
            assert (await held)["result"] == {"ok": True}
        assert (await in_workspace(1, "w1", "u2", quick_tool))["result"] == {"ok": True}

        first, second = stores
        bucket = {"scope": "lease-test", "identity_key": "w1"}
        assert await first.acquire_concurrency(**bucket, limit=1, ttl_ms=30, lease="expired")
        await asyncio.sleep(0.06)
        assert await second.acquire_concurrency(**bucket, limit=1, ttl_ms=1000, lease="live")
        await first.release_concurrency(**bucket, lease="expired")
        assert not await first.acquire_concurrency(**bucket, limit=1, ttl_ms=1000, lease="late")
        await second.release_concurrency(**bucket, lease="live")
        assert await first.acquire_concurrency(**bucket, limit=1, ttl_ms=1000, lease="next")
        await first.release_concurrency(**bucket, lease="next")
        assert not await first._client.keys(f"{prefix}:concurrency-leases:*")
    finally:
        await asyncio.gather(*(store.close() for store in stores))


async def test_abort_while_queued_does_not_run_or_release_another_calls_lease() -> None:
    attempted = asyncio.Event()
    state = {"active": 1, "releases": 0}
    budget = _counting_budget(state=state)
    budget.queue_timeout_seconds = 5
    acquire = budget.acquire

    async def acquire_full_slot() -> bool:
        attempted.set()
        return await acquire()

    budget.acquire = acquire_full_slot

    async def should_not_run() -> None:
        pytest.fail("A disconnected call reached the tool")

    pending = asyncio.create_task(_run_in_tool_task(budget, should_not_run))
    await attempted.wait()
    budget.abort()
    with pytest.raises(ToolBudgetExceeded) as error:
        await asyncio.wait_for(pending, timeout=1)
    assert error.value.fields["details"]["reason"] == "client_cancelled"
    assert state == {"active": 1, "releases": 0}


async def test_polling_deadline_returns_an_admitted_job_id() -> None:
    from incidentflow_mcp.mcp.services.async_jobs import execute_external_status_check

    class SlowPoll:
        cancelled = False

        async def submit_job(self, payload) -> dict:
            return {"job_id": "job-test", "status": "queued"}

        async def get_job(self, job_id) -> dict:
            try:
                await asyncio.sleep(10)
            finally:
                self.cancelled = True
            return {"job_id": job_id, "status": "succeeded"}

    client = SlowPoll()
    settings = Settings(_env_file=None, platform_api_ai_poll_after_seconds=1)

    async def execute() -> dict:
        return await execute_external_status_check(
            settings=settings,
            client=client,
            providers=["aws"],
            workspace_id="w1",
        )

    result = await _run_in_tool_task(_counting_budget(timeout_seconds=2), execute)
    assert result["mode"] == "async"
    assert result["job_id"] == "job-test"
    assert result["job_status"] == "queued"
    assert client.cancelled


async def test_queue_slot_limit_rejects_excess_and_recovers(rate_limit_store) -> None:
    settings = Settings(
        _env_file=None,
        tool_concurrency_authenticated=1,
        tool_concurrency_queue_timeout_seconds=2,
        tool_concurrency_max_queued=1,
    )
    resolver = DefaultPolicyResolver(settings)
    guard = ToolInvocationGuard(rate_limit_store, resolver, BucketKeyResolver())
    started, finish = asyncio.Event(), asyncio.Event()

    async def hold():
        started.set()
        await finish.wait()
        return {"ok": True}

    async def invoke(index):
        response = await _guarded_call(guard, resolver, _identity(), _tool_endpoint(hold), index)
        return await _drain(response)

    running = asyncio.create_task(invoke(1))
    await asyncio.wait_for(started.wait(), timeout=1)
    queued = asyncio.create_task(invoke(2))
    try:
        async with asyncio.timeout(1):
            while not any("tool-queue:" in key for key in rate_limit_store._concurrency):
                await asyncio.sleep(0.01)
        excess = await asyncio.wait_for(invoke(3), timeout=0.5)
        assert excess["result"]["error"]["details"]["reason"] == "concurrency_limit"
    finally:
        finish.set()
        for result in await asyncio.gather(running, queued):
            assert result["result"] == {"ok": True}
    assert rate_limit_store._concurrency == {}


async def test_task_cancel_during_queue_cleanup_releases_new_execution_slot() -> None:
    occupied = True
    release_started = asyncio.Event()
    execution_releases = 0
    queue_released = False

    async def acquire() -> bool:
        return not occupied

    async def enter_queue() -> bool:
        nonlocal occupied
        occupied = False
        return True

    async def release_queue() -> None:
        nonlocal queue_released
        if not release_started.is_set():
            release_started.set()
            await asyncio.sleep(10)
        queue_released = True

    async def release_execution() -> None:
        nonlocal execution_releases
        execution_releases += 1

    async def should_not_run() -> None:
        pytest.fail("A cancelled request reached its handler")

    budget = _counting_budget()
    budget.acquire = acquire
    budget.release = release_execution
    budget.acquire_queue = enter_queue
    budget.release_queue = release_queue
    budget.queue_timeout_seconds = 2
    token = set_current_budget(budget)
    try:
        execution = asyncio.create_task(run_within_budget(_TOOL, should_not_run))
    finally:
        reset_current_budget(token)
    await asyncio.wait_for(release_started.wait(), 1)
    execution.cancel()
    with pytest.raises(asyncio.CancelledError):
        await execution
    assert execution_releases == 1
    assert queue_released
