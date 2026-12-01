"""Tool execution budget: concurrency slot + deadline at the tool execution boundary.

Why this lives here and not in the HTTP middleware
--------------------------------------------------
With ``stateless_http=True`` the MCP SDK runs every ``tools/call`` inside the
session manager's task group, not inside the HTTP request task. The HTTP layer
only relays an SSE stream. Ending or abandoning that stream (timeout, client
disconnect) therefore does not stop the tool, so a slot that is released by the
HTTP layer frees capacity while the tool is still running.

The HTTP guard (:mod:`incidentflow_mcp.rate_limit.tool_guard`) applies the rate
limits and then *describes* the budget for this call in a context variable. The
context is copied into the task that runs the tool, where
:func:`run_within_budget` takes the concurrency slot, runs the tool inside a
cancel scope with the deadline, and releases the slot exactly once in
``finally`` — on success, failure, timeout or cancellation.

Policy
------
* Concurrency: a call that finds every slot taken waits in a short, bounded
  queue (``queue_timeout_seconds``) and polls
  for a free slot. Only when that wait expires is it rejected (``RATE_LIMITED``,
  ``reason=concurrency_limit``). Clients such as ChatGPT fire several tool calls
  at once; the queue absorbs those bursts instead of failing the third call.
* Scope: per tool name and per rate-limit bucket (principal, workspace or IP,
  see ``BucketKeyResolver``), so one workspace cannot starve another.
* Distribution: leases are held in Redis (shared by all replicas) with a TTL
  of ``timeout + 5s`` (min 60s) as a crash backstop. If Redis is unavailable the
  tool is rejected because the distributed limit cannot be enforced.
* Deadline: ``anyio.CancelScope`` cancels the tool coroutine, including any
  in-flight downstream HTTP call. Synchronous tools cannot be interrupted.
* Client disconnect: the HTTP guard calls :meth:`ToolExecutionBudget.abort`,
  which cancels the running tool and records a cancellation.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import anyio

from incidentflow_mcp.observability.metrics import mcp_tool_execution_seconds
from incidentflow_mcp.observability.tool_events import GUARD_ERROR_SOURCE, record_tool_rejection
from incidentflow_mcp.rate_limit.metrics import (
    mcp_tool_active_executions,
    mcp_tool_cancellations_total,
    mcp_tool_concurrency_rejections_total,
    mcp_tool_queue_wait_seconds_total,
    mcp_tool_queued_executions,
    mcp_tool_queued_total,
    mcp_tool_timeouts_total,
)
from incidentflow_mcp.rate_limit.redis_store import ConcurrencyStoreUnavailable
from incidentflow_mcp.tools.contracts import ErrorCode

logger = logging.getLogger(__name__)

TOOL_TIMEOUT_MESSAGE = "Tool execution exceeded its configured deadline."
CONCURRENCY_MESSAGE = "Too many concurrent tool invocations"


@dataclass
class ToolExecutionBudget:
    """Limits for one ``tools/call``; created by the HTTP guard, consumed once."""

    tool_name: str
    timeout_seconds: int
    concurrency_limit: int
    policy_name: str
    acquire: Callable[[], Awaitable[bool]]
    release: Callable[[], Awaitable[None]]
    queue_timeout_seconds: float = 0.0
    acquire_queue: Callable[[], Awaitable[bool]] | None = None
    release_queue: Callable[[], Awaitable[None]] | None = None
    deadline: float = field(default=0.0)
    consumed: bool = False
    finished: bool = False
    client_disconnected: bool = False
    _cancel_scope: anyio.CancelScope | None = None

    def __post_init__(self) -> None:
        if not self.deadline:
            self.deadline = time.monotonic() + self.timeout_seconds

    def abort(self) -> None:
        """Cancel the running tool because nobody is waiting for its result."""

        if self.finished:
            return
        self.client_disconnected = True
        if self._cancel_scope is not None:
            self._cancel_scope.cancel()

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline - time.monotonic())


_CURRENT_BUDGET: ContextVar[ToolExecutionBudget | None] = ContextVar(
    "incidentflow_tool_execution_budget", default=None
)


def set_current_budget(budget: ToolExecutionBudget | None) -> Any:
    return _CURRENT_BUDGET.set(budget)


def reset_current_budget(token: Any) -> None:
    _CURRENT_BUDGET.reset(token)


def current_budget() -> ToolExecutionBudget | None:
    return _CURRENT_BUDGET.get()


def remaining_deadline_seconds(default: float) -> float:
    """Remaining tool budget for a downstream call, capped by ``default``."""

    budget = current_budget()
    if budget is None or budget.finished:
        return default
    return max(0.001, min(default, budget.remaining_seconds()))


def timeout_error_fields(timeout_seconds: int) -> dict[str, Any]:
    return {
        "code": ErrorCode.TIMEOUT,
        "message": TOOL_TIMEOUT_MESSAGE,
        "retryable": True,
        "details": {
            "source": GUARD_ERROR_SOURCE,
            "reason": "timeout",
            "limit_scope": "timeout",
            "error_kind": "TOOL_TIMEOUT",
            "timeout_seconds": timeout_seconds,
        },
    }


QUEUE_POLL_INTERVAL_SECONDS = 0.05
QUEUE_POLL_MAX_INTERVAL_SECONDS = 0.25


async def _acquire_with_queue(budget: ToolExecutionBudget) -> tuple[bool, float]:
    """Take a slot, waiting up to the queue timeout. Returns (acquired, waited_seconds)."""

    started = time.monotonic()
    if budget.queue_timeout_seconds <= 0:
        return await budget.acquire(), 0.0
    with anyio.move_on_after(budget.queue_timeout_seconds):
        if await budget.acquire():
            return True, 0.0
        if budget.acquire_queue is not None and not await budget.acquire_queue():
            return False, 0.0
        acquired = False
        interval = QUEUE_POLL_INTERVAL_SECONDS
        mcp_tool_queued_executions.inc()
        try:
            while True:
                await anyio.sleep(interval)
                acquired = await budget.acquire()
                if acquired:
                    return True, time.monotonic() - started
                interval = min(interval * 1.5, QUEUE_POLL_MAX_INTERVAL_SECONDS)
        finally:
            mcp_tool_queued_executions.dec()
            if budget.release_queue is not None:
                try:
                    with anyio.move_on_after(1, shield=True):
                        await budget.release_queue()
                except BaseException:
                    # Admission has not returned to run_within_budget yet.
                    if acquired:
                        with anyio.move_on_after(1, shield=True):
                            await budget.release()
                    with anyio.move_on_after(1, shield=True):
                        await budget.release_queue()
                    raise
    return False, time.monotonic() - started


def _concurrency_error_fields(limit: int) -> dict[str, Any]:
    return {
        "code": ErrorCode.RATE_LIMITED,
        "message": CONCURRENCY_MESSAGE,
        "retryable": True,
        "details": {
            "source": GUARD_ERROR_SOURCE,
            "reason": "concurrency_limit",
            "limit_scope": "concurrency",
            "concurrency_limit": limit,
            "retry_after_seconds": 1,
        },
    }


def _cancelled_error_fields() -> dict[str, Any]:
    return {
        "code": ErrorCode.INTERNAL_ERROR,
        "message": "Tool execution was cancelled because the client disconnected.",
        "retryable": True,
        "details": {"source": GUARD_ERROR_SOURCE, "reason": "client_cancelled"},
    }


class ToolBudgetExceeded(Exception):
    """Carries a guard error (timeout, concurrency, cancellation) as tool error fields."""

    def __init__(self, fields: dict[str, Any]) -> None:
        super().__init__(str(fields.get("message") or "tool budget exceeded"))
        self.fields = fields


async def run_within_budget[T](tool_name: str, run: Callable[[], Awaitable[T]]) -> T:
    """Run one tool under the budget the HTTP guard prepared for it.

    Without a budget (in-process calls, tests, non-HTTP transports) the tool
    runs unguarded. Raises :class:`ToolBudgetExceeded` for guard outcomes.
    """

    budget = current_budget()
    if budget is None or budget.consumed or budget.tool_name != tool_name:
        return await run()
    budget.consumed = True

    acquired = False
    scope = anyio.CancelScope()
    budget._cancel_scope = scope
    try:
        with scope:
            if budget.client_disconnected:
                scope.cancel()
                await anyio.lowlevel.checkpoint()
            try:
                acquired, waited = await _acquire_with_queue(budget)
            except ConcurrencyStoreUnavailable as exc:
                record_tool_rejection(
                    reason="concurrency_limit",
                    error_code="mcp_concurrency_backend_unavailable",
                    error_type="ConcurrencyStoreUnavailable",
                    retryable=True,
                )
                raise ToolBudgetExceeded(
                    {
                        "code": ErrorCode.INTEGRATION_UNAVAILABLE,
                        "message": "Tool admission is temporarily unavailable.",
                        "retryable": True,
                        "details": {"source": GUARD_ERROR_SOURCE, "reason": "concurrency_backend"},
                    }
                ) from exc
            if waited:
                mcp_tool_queued_total.inc()
                mcp_tool_queue_wait_seconds_total.inc(waited)
            if not acquired:
                mcp_tool_concurrency_rejections_total.inc()
                record_tool_rejection(
                    reason="concurrency_limit",
                    error_code="mcp_tool_concurrency_limit",
                    error_type="MCPToolConcurrencyLimit",
                    retryable=True,
                )
                logger.warning(
                    "tool_concurrency_rejection policy=%s tool=%s limit=%d queued_ms=%d",
                    budget.policy_name,
                    tool_name,
                    budget.concurrency_limit,
                    round(waited * 1000),
                )
                raise ToolBudgetExceeded(_concurrency_error_fields(budget.concurrency_limit))

            budget.deadline = time.monotonic() + budget.timeout_seconds
            scope.deadline = anyio.current_time() + budget.timeout_seconds
            mcp_tool_active_executions.inc()
            with mcp_tool_execution_seconds.labels(tool=tool_name).time():
                return await run()
        # Only reached when the scope swallowed its own cancellation.
        if budget.client_disconnected:
            mcp_tool_cancellations_total.inc()
            logger.info("tool_cancelled_client_disconnected tool=%s", tool_name)
            raise ToolBudgetExceeded(_cancelled_error_fields())
        mcp_tool_timeouts_total.inc()
        record_tool_rejection(
            reason="timeout",
            error_code="mcp_tool_timeout",
            error_type="MCPToolTimeout",
            retryable=True,
        )
        logger.warning(
            "tool_timeout policy=%s tool=%s timeout_seconds=%d",
            budget.policy_name,
            tool_name,
            budget.timeout_seconds,
        )
        raise ToolBudgetExceeded(timeout_error_fields(budget.timeout_seconds))
    except BaseException as exc:
        if isinstance(exc, anyio.get_cancelled_exc_class()):
            # Outer cancellation (shutdown, session teardown): never a success.
            mcp_tool_cancellations_total.inc()
        raise
    finally:
        budget.finished = True
        budget._cancel_scope = None
        if acquired:
            mcp_tool_active_executions.dec()
            with anyio.move_on_after(1, shield=True):
                try:
                    await budget.release()
                except Exception:  # pragma: no cover - store already fails open
                    logger.warning("tool_concurrency_release_failed tool=%s", tool_name)
