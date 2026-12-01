"""Metrics used by rate limiting and MCP tool execution guards."""

from __future__ import annotations

from collections import defaultdict
from threading import Lock
from typing import ClassVar, Protocol


class CounterLike(Protocol):
    def inc(self, amount: float = 1.0) -> None: ...


class GaugeLike(Protocol):
    def inc(self, amount: float = 1.0) -> None: ...

    def dec(self, amount: float = 1.0) -> None: ...


class _FallbackCounter:
    _values: ClassVar[defaultdict[str, float]] = defaultdict(float)
    _lock: ClassVar[Lock] = Lock()

    def __init__(self, name: str) -> None:
        self._name = name

    def inc(self, amount: float = 1.0) -> None:
        with self._lock:
            self._values[self._name] += amount


class _FallbackGauge(_FallbackCounter):
    def dec(self, amount: float = 1.0) -> None:
        self.inc(-amount)


try:
    from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

    def _counter(name: str, doc: str) -> CounterLike:
        return Counter(name, doc)

    def _gauge(name: str, doc: str) -> GaugeLike:
        return Gauge(name, doc)

    def render_prometheus_metrics() -> bytes:
        return generate_latest()

    METRICS_CONTENT_TYPE = CONTENT_TYPE_LATEST
except ImportError:

    def _counter(name: str, doc: str) -> CounterLike:
        del doc
        return _FallbackCounter(name)

    def _gauge(name: str, doc: str) -> GaugeLike:
        del doc
        return _FallbackGauge(name)

    def render_prometheus_metrics() -> bytes:
        lines = [
            "# Metrics backend unavailable (prometheus_client not installed)",
            "# Install optional dependency: prometheus-client",
        ]
        return "\n".join(lines).encode("utf-8")

    METRICS_CONTENT_TYPE = "text/plain; charset=utf-8"


mcp_http_requests_total = _counter(
    "mcp_http_requests_total",
    "Total number of HTTP requests that reached rate-limited MCP/auth endpoints.",
)
mcp_http_rate_limited_total = _counter(
    "mcp_http_rate_limited_total",
    "Total number of HTTP requests rejected by transport-level rate limiting.",
)
mcp_tool_calls_total = _counter(
    "mcp_tool_calls_total",
    "Total number of MCP tools/call requests.",
)
mcp_tool_rate_limited_total = _counter(
    "mcp_tool_rate_limited_total",
    "Total number of MCP tool invocations rejected by rate limiting.",
)
mcp_tool_timeouts_total = _counter(
    "mcp_tool_timeouts_total",
    "Total number of MCP tool invocations that exceeded execution timeout.",
)
mcp_tool_concurrency_rejections_total = _counter(
    "mcp_tool_concurrency_rejections_total",
    "Total number of MCP tool invocations rejected due to concurrency limits.",
)
mcp_rate_limit_backend_errors_total = _counter(
    "mcp_rate_limit_backend_errors_total",
    "Total number of Redis/backend errors while evaluating rate limits.",
)
mcp_tool_active_executions = _gauge(
    "mcp_tool_active_executions",
    "MCP tool executions currently holding a concurrency slot (this process).",
)
mcp_tool_cancellations_total = _counter(
    "mcp_tool_cancellations_total",
    "MCP tool executions cancelled before completion (client disconnect or shutdown).",
)
mcp_tool_queued_executions = _gauge(
    "mcp_tool_queued_executions",
    "MCP tool invocations currently waiting for a concurrency slot (this process).",
)
mcp_tool_queued_total = _counter(
    "mcp_tool_queued_total",
    "MCP tool invocations that had to wait for a concurrency slot.",
)
mcp_tool_queue_wait_seconds_total = _counter(
    "mcp_tool_queue_wait_seconds_total",
    "Total seconds MCP tool invocations spent waiting for a concurrency slot.",
)
