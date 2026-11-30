"""Operational health of integrations, observed from real tool outcomes (MCP-009).

``status: connected`` only means an integration is configured. Whether it can
do its job is learned from the tools that use it: every tool call that needs an
integration records a success or a failure here. ``incidentflow_integrations_status``
reports that observation as ``health`` without running live checks, so the
status endpoint stays cheap.

The store is process-local and bounded. Each replica sees the calls it served;
an observation older than :data:`HEALTH_FRESHNESS_SECONDS` is reported as
``unknown`` with ``stale: true``.

States:
* ``healthy``     — the most recent call that used the integration succeeded.
* ``degraded``    — the most recent call failed with a transient error
  (timeout, rate limit, upstream 5xx); it may work on retry.
* ``unavailable`` — not configured, or the most recent call failed in a way that
  needs a configuration change (channel missing, bot not invited, scope
  missing, credentials expired).
* ``unknown``     — configured, but no recent call to judge by.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Lock
from typing import Any

HEALTH_FRESHNESS_SECONDS = 900
_MAX_ENTRIES = 2000

# Failure codes that keep failing until someone changes configuration.
_CONFIGURATION_FAILURES = frozenset(
    {
        "INTEGRATION_UNAVAILABLE",
        "UNAUTHENTICATED",
        "SLACK_CHANNEL_NOT_FOUND",
        "SLACK_BOT_NOT_IN_CHANNEL",
        "SLACK_MISSING_SCOPE",
        "SLACK_AUTH_EXPIRED",
        "SLACK_NOT_CONNECTED",
        "SLACK_CHANNEL_NOT_APPROVED",
    }
)
_AUTH_FAILURES = frozenset({"UNAUTHENTICATED", "SLACK_AUTH_EXPIRED"})
# Error codes that say something about the integration (not about the caller's input).
HEALTH_RELEVANT_CODES = frozenset(
    {"INTEGRATION_UNAVAILABLE", "UNAUTHENTICATED", "UPSTREAM_ERROR", "TIMEOUT", "RATE_LIMITED"}
)


@dataclass
class _Observation:
    last_success: float | None = None
    last_failure: float | None = None
    failure_code: str | None = None
    failure_message: str | None = None
    remediation: str | None = None
    touched: float = 0.0


_observations: dict[tuple[str, str], _Observation] = {}
_lock = Lock()


def _entry(workspace_id: str, integration: str) -> _Observation:
    key = (workspace_id, integration)
    entry = _observations.get(key)
    if entry is None:
        if len(_observations) >= _MAX_ENTRIES:
            oldest = min(_observations, key=lambda item: _observations[item].touched)
            _observations.pop(oldest, None)
        entry = _observations[key] = _Observation()
    return entry


def record_success(workspace_id: str, integration: str) -> None:
    if not workspace_id:
        return
    now = time.time()
    with _lock:
        entry = _entry(workspace_id, integration)
        entry.last_success = now
        entry.touched = now


def record_failure(
    workspace_id: str,
    integration: str,
    *,
    code: str,
    message: str | None = None,
    remediation: str | None = None,
) -> None:
    if not workspace_id:
        return
    now = time.time()
    with _lock:
        entry = _entry(workspace_id, integration)
        entry.last_failure = now
        entry.failure_code = code
        entry.failure_message = (message or "")[:300] or None
        entry.remediation = (remediation or "")[:300] or None
        entry.touched = now


def clear() -> None:
    with _lock:
        _observations.clear()


def _iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, tz=UTC).isoformat().replace("+00:00", "Z")


def health_for(workspace_id: str, integration: str, *, configured: bool) -> dict[str, Any]:
    """Health block for one integration, from the latest observed tool outcome."""

    with _lock:
        entry = _observations.get((workspace_id, integration))
        snapshot = None if entry is None else _Observation(**vars(entry))
    now = time.time()
    last_checked = None
    if snapshot is not None:
        candidates = [t for t in (snapshot.last_success, snapshot.last_failure) if t is not None]
        last_checked = max(candidates) if candidates else None
    age = None if last_checked is None else max(0, int(now - last_checked))
    stale = age is not None and age > HEALTH_FRESHNESS_SECONDS

    health: dict[str, Any] = {
        "state": "unknown",
        "configured": configured,
        "authenticated": None,
        "reachable": None,
        "last_success_at": _iso(snapshot.last_success) if snapshot else None,
        "last_attempt_at": _iso(last_checked),
        "check_age_seconds": age,
        "stale": stale,
        "cached": True,
        "source": "observed_tool_calls",
        "freshness_seconds": HEALTH_FRESHNESS_SECONDS,
        "failure_reason": None,
        "remediation": None,
    }
    if not configured:
        health["state"] = "unavailable"
        health["failure_reason"] = "not_configured"
        return health
    if snapshot is None or last_checked is None or stale:
        return health

    failed_last = snapshot.last_failure is not None and (
        snapshot.last_success is None or snapshot.last_failure >= snapshot.last_success
    )
    if not failed_last:
        health.update(state="healthy", authenticated=True, reachable=True)
        return health

    code = snapshot.failure_code or "UNKNOWN"
    health["failure_reason"] = code
    health["failure_message"] = snapshot.failure_message
    health["remediation"] = snapshot.remediation
    if code in _AUTH_FAILURES:
        health.update(state="unavailable", authenticated=False, reachable=True)
    elif code in _CONFIGURATION_FAILURES:
        health.update(state="unavailable", authenticated=True, reachable=True)
    else:
        health.update(state="degraded")
    return health
