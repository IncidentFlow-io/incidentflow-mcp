"""MCP tool invocation guard (HTTP layer): rate limits and the execution budget.

Concurrency and the tool deadline are enforced at the tool execution boundary
(:mod:`incidentflow_mcp.rate_limit.execution`); this layer prepares that budget
and keeps a backstop deadline on the response stream.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import anyio
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from incidentflow_mcp.observability.tool_events import GUARD_ERROR_SOURCE, record_tool_rejection
from incidentflow_mcp.rate_limit.bucket_keys import BucketKeyResolver
from incidentflow_mcp.rate_limit.execution import (
    ToolExecutionBudget,
    reset_current_budget,
    set_current_budget,
    timeout_error_fields,
)
from incidentflow_mcp.rate_limit.identity import ResolvedIdentity
from incidentflow_mcp.rate_limit.metrics import (
    mcp_tool_calls_total,
    mcp_tool_rate_limited_total,
    mcp_tool_timeouts_total,
)
from incidentflow_mcp.rate_limit.policy import PolicyResolver, RateLimitPolicy
from incidentflow_mcp.rate_limit.redis_store import RedisRateLimitStore
from incidentflow_mcp.tools.contracts import ErrorCode, error_envelope

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MCPToolCall:
    request_id: object | None
    tool_name: str
    arguments: dict[str, Any] = field(default_factory=dict)


class ToolInvocationGuard:
    def __init__(
        self,
        store: RedisRateLimitStore,
        policy_resolver: PolicyResolver,
        bucket_keys: BucketKeyResolver,
    ) -> None:
        self._store = store
        self._policy_resolver = policy_resolver
        self._bucket_keys = bucket_keys

    async def guard(
        self,
        *,
        request: Request,
        call_next,
        identity: ResolvedIdentity,
        policy: RateLimitPolicy,
        tool_call: MCPToolCall,
    ) -> Response:
        mcp_tool_calls_total.inc()
        tool_key = self._bucket_keys.tool_key(identity, policy)

        tool_result = await self._store.take_token(
            scope=f"tool:{tool_call.tool_name}",
            identity_key=tool_key,
            limit_per_min=policy.tool_limit_per_min,
        )
        if not tool_result.allowed:
            mcp_tool_rate_limited_total.inc()
            record_tool_rejection(
                reason="rate_limited",
                error_code="mcp_tool_rate_limited",
                error_type="MCPToolRateLimit",
                retryable=True,
            )
            logger.warning(
                "rate_limit_hit type=tool policy=%s tool=%s identity=%s",
                policy.name,
                tool_call.tool_name,
                tool_key,
            )
            return tool_guard_error_response(
                tool_call=tool_call,
                code=ErrorCode.RATE_LIMITED,
                reason="rate_limited",
                limit_scope="tool",
                message="Rate limit exceeded for tool invocation",
                retry_after_seconds=_retry_after_seconds(tool_result.reset_after_ms),
            )

        if self._policy_resolver.is_expensive_tool(tool_call.tool_name, tool_call.arguments):
            expensive_result = await self._store.take_token(
                scope=f"tool-expensive:{tool_call.tool_name}",
                identity_key=tool_key,
                limit_per_min=policy.expensive_tool_limit_per_min,
            )
            if not expensive_result.allowed:
                mcp_tool_rate_limited_total.inc()
                record_tool_rejection(
                    reason="rate_limited",
                    error_code="mcp_tool_rate_limited",
                    error_type="MCPToolRateLimit",
                    retryable=True,
                )
                logger.warning(
                    "rate_limit_hit type=tool_expensive policy=%s tool=%s identity=%s",
                    policy.name,
                    tool_call.tool_name,
                    tool_key,
                )
                return tool_guard_error_response(
                    tool_call=tool_call,
                    code=ErrorCode.RATE_LIMITED,
                    reason="rate_limited",
                    limit_scope="tool_expensive",
                    message="Rate limit exceeded for tool invocation",
                    retry_after_seconds=_retry_after_seconds(expensive_result.reset_after_ms),
                )

        timeout_seconds = self._policy_resolver.resolve_tool_timeout_seconds(
            identity=identity,
            tool_name=tool_call.tool_name,
            policy=policy,
        )
        concurrency_key = self._bucket_keys.concurrency_key(identity, policy)
        concurrency_scope = f"tool-concurrency:{tool_call.tool_name}"
        concurrency_ttl_ms = max(60_000, (timeout_seconds + 5) * 1000)
        store = self._store
        lease = uuid.uuid4().hex

        queue_scope = f"tool-queue:{tool_call.tool_name}"

        async def release(scope: str) -> None:
            await store.release_concurrency(scope=scope, identity_key=concurrency_key, lease=lease)

        async def acquire(scope: str, limit: int, ttl_ms: int) -> bool:
            try:
                return await store.acquire_concurrency(
                    scope=scope,
                    identity_key=concurrency_key,
                    limit=limit,
                    ttl_ms=ttl_ms,
                    lease=lease,
                )
            except BaseException:
                # The Redis command may have succeeded before its response was cancelled.
                with anyio.move_on_after(1, shield=True):
                    await release(scope)
                raise

        # The slot and the deadline are enforced where the tool actually runs
        # (see rate_limit.execution): the context is copied into the SDK task.
        budget = ToolExecutionBudget(
            tool_name=tool_call.tool_name,
            timeout_seconds=timeout_seconds,
            concurrency_limit=policy.concurrency_limit,
            policy_name=policy.name,
            acquire=lambda: acquire(
                concurrency_scope, policy.concurrency_limit, concurrency_ttl_ms
            ),
            release=lambda: release(concurrency_scope),
            acquire_queue=lambda: acquire(
                queue_scope,
                policy.concurrency_max_queued,
                math.ceil((policy.concurrency_queue_timeout_seconds + STREAM_GRACE_SECONDS) * 1000),
            ),
            release_queue=lambda: release(queue_scope),
            queue_timeout_seconds=policy.concurrency_queue_timeout_seconds,
        )
        # The HTTP stream gets a short grace period on top of the tool deadline,
        # so the tool's own TIMEOUT envelope normally wins.
        stream_timeout = (
            policy.concurrency_queue_timeout_seconds + timeout_seconds + STREAM_GRACE_SECONDS
        )
        stream_deadline = time.monotonic() + stream_timeout
        token = set_current_budget(budget)
        try:
            response = await asyncio.wait_for(call_next(request), timeout=stream_timeout)
        except TimeoutError:
            budget.abort()
            _record_stream_timeout(policy.name, tool_call.tool_name, timeout_seconds)
            return _timeout_response(tool_call, timeout_seconds)
        except BaseException:
            budget.abort()
            raise
        finally:
            reset_current_budget(token)

        # MCP Streamable HTTP answers tools/call with an SSE stream: ``call_next``
        # returns as soon as headers are sent, while the tool is still running.
        body_iterator = getattr(response, "body_iterator", None)
        if body_iterator is None:
            return response
        response.body_iterator = _guarded_body(  # type: ignore[attr-defined]
            body_iterator,
            deadline=stream_deadline,
            on_abandon=budget.abort,
            on_timeout=lambda: _record_stream_timeout(
                policy.name, tool_call.tool_name, timeout_seconds
            ),
            timeout_event=(
                _timeout_sse_event(tool_call, timeout_seconds)
                if response.headers.get("content-type", "").startswith("text/event-stream")
                else None
            ),
        )
        return response


STREAM_GRACE_SECONDS = 5


def _record_stream_timeout(policy_name: str, tool_name: str, timeout_seconds: int) -> None:
    mcp_tool_timeouts_total.inc()
    record_tool_rejection(
        reason="timeout",
        error_code="mcp_tool_timeout",
        error_type="MCPToolTimeout",
        retryable=True,
    )
    logger.warning(
        "tool_stream_timeout policy=%s tool=%s timeout_seconds=%d",
        policy_name,
        tool_name,
        timeout_seconds,
    )


async def _guarded_body(
    body: AsyncIterator[Any],
    *,
    deadline: float,
    on_abandon: Callable[[], None],
    on_timeout: Callable[[], None],
    timeout_event: bytes | None,
) -> AsyncIterator[Any]:
    """Relay a response body; a backstop for a stream that outlives its tool.

    If the stream ends (or the client goes away) before a JSON-RPC response was
    relayed, the running tool is cancelled via ``on_abandon``. If the backstop
    deadline passes first, an SSE stream gets a TIMEOUT tool envelope.
    """

    iterator = body.__aiter__()
    answered = False
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            try:
                chunk = await asyncio.wait_for(iterator.__anext__(), timeout=remaining)
            except StopAsyncIteration:
                return
            raw = chunk if isinstance(chunk, bytes) else str(chunk).encode()
            if b'"jsonrpc"' in raw and (b'"result"' in raw or b'"error"' in raw):
                answered = True
            yield chunk
    except TimeoutError:
        on_timeout()
        if timeout_event is not None and not answered:
            yield timeout_event
    finally:
        # Even a completed stream can carry no terminal response for the budget.
        # abort() is a no-op after execution has finished.
        on_abandon()
        close = getattr(iterator, "aclose", None)
        if close is not None:
            try:
                await close()
            except Exception:  # pragma: no cover - best effort cleanup
                logger.debug("tool guard: closing response body failed", exc_info=True)


def parse_tool_call_payload(payload: Any) -> MCPToolCall | None:
    if not isinstance(payload, dict):
        return None
    if payload.get("method") != "tools/call":
        return None

    params = payload.get("params")
    if not isinstance(params, dict):
        return None

    tool_name_raw = params.get("name")
    if not isinstance(tool_name_raw, str) or not tool_name_raw.strip():
        return None

    arguments = params.get("arguments")
    return MCPToolCall(
        request_id=payload.get("id"),
        tool_name=tool_name_raw.strip(),
        arguments=arguments if isinstance(arguments, dict) else {},
    )


def build_transport_rate_limit_headers(
    *, limit: int, remaining: int, reset_after_ms: int
) -> dict[str, str]:
    retry_after_seconds = max(1, math.ceil(reset_after_ms / 1000))
    reset_epoch = int(time.time()) + retry_after_seconds
    return {
        "Retry-After": str(retry_after_seconds),
        "X-RateLimit-Limit": str(limit),
        "X-RateLimit-Remaining": str(max(0, remaining)),
        "X-RateLimit-Reset": str(reset_epoch),
    }


def _retry_after_seconds(reset_after_ms: int) -> int:
    return max(1, math.ceil(reset_after_ms / 1000))


def tool_guard_error_response(
    *,
    tool_call: MCPToolCall,
    code: ErrorCode,
    reason: str,
    limit_scope: str,
    message: str,
    retry_after_seconds: int | None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Return a guard rejection as a normal ``tools/call`` error result.

    The client gets the same envelope as any other tool error
    (``structuredContent.error.code`` = RATE_LIMITED/TIMEOUT, ``retryable`` and
    ``details.retry_after_seconds``) instead of a JSON-RPC protocol error or a
    bare HTTP 429. ``Retry-After`` is also set as a header.
    """

    response_headers = dict(headers or {})
    if retry_after_seconds is not None:
        response_headers["Retry-After"] = str(retry_after_seconds)
    return JSONResponse(
        status_code=200,
        headers=response_headers,
        content=_guard_error_message(
            tool_call=tool_call,
            code=code,
            reason=reason,
            limit_scope=limit_scope,
            message=message,
            retry_after_seconds=retry_after_seconds,
        ),
    )


def _guard_error_message(
    *,
    tool_call: MCPToolCall,
    code: ErrorCode,
    reason: str,
    limit_scope: str,
    message: str,
    retry_after_seconds: int | None,
) -> dict[str, Any]:
    """JSON-RPC ``tools/call`` result carrying a guard error envelope."""

    details: dict[str, Any] = {
        "source": GUARD_ERROR_SOURCE,
        "reason": reason,
        "limit_scope": limit_scope,
    }
    if retry_after_seconds is not None:
        details["retry_after_seconds"] = retry_after_seconds
    envelope = error_envelope(
        tool_name=tool_call.tool_name,
        code=code,
        message=message,
        retryable=True,
        details=details,
    )
    return {
        "jsonrpc": "2.0",
        "id": tool_call.request_id,
        "result": {
            "content": [{"type": "text", "text": json.dumps(envelope, indent=2)}],
            "structuredContent": envelope,
            "isError": True,
        },
    }


def _timeout_payload(tool_call: MCPToolCall, timeout_seconds: int) -> dict[str, Any]:
    fields = timeout_error_fields(timeout_seconds)
    envelope = error_envelope(
        tool_name=tool_call.tool_name,
        code=fields["code"],
        message=fields["message"],
        retryable=True,
        details=fields["details"],
    )
    return {
        "jsonrpc": "2.0",
        "id": tool_call.request_id,
        "result": {
            "content": [{"type": "text", "text": json.dumps(envelope, indent=2)}],
            "structuredContent": envelope,
            "isError": True,
        },
    }


def _timeout_response(tool_call: MCPToolCall, timeout_seconds: int) -> JSONResponse:
    return JSONResponse(status_code=200, content=_timeout_payload(tool_call, timeout_seconds))


def _timeout_sse_event(tool_call: MCPToolCall, timeout_seconds: int) -> bytes:
    payload = _timeout_payload(tool_call, timeout_seconds)
    return b"event: message\ndata: " + json.dumps(payload).encode() + b"\n\n"
