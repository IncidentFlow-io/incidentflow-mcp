"""Canonical MCP tool error mapping.

Every tool failure resolves to exactly one :class:`ErrorCode`. Handlers that
detect a failure inline return :func:`tool_error` (a marked payload the contract
wrapper turns into an error envelope); uncaught exceptions are mapped by
:func:`map_exception`. The resolved code is the single value that appears in
``structuredContent.error.code``, the MCP ``isError`` outcome, logs, and metrics.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
from pydantic import ValidationError

from incidentflow_mcp.tools.contracts import ErrorCode, default_retryable

logger = logging.getLogger(__name__)

# Marker key: a dict carrying this key is an inline tool-error signal, not data.
TOOL_ERROR_MARKER = "__tool_error__"


def tool_error(
    code: ErrorCode | str,
    message: str,
    *,
    retryable: bool | None = None,
    details: Any | None = None,
) -> dict[str, Any]:
    """Return a marked inline tool-error payload for a handler to ``return``."""

    resolved = code if isinstance(code, ErrorCode) else ErrorCode(str(code))
    return {
        TOOL_ERROR_MARKER: {
            "code": resolved,
            "message": message,
            "retryable": default_retryable(resolved) if retryable is None else bool(retryable),
            "details": details,
        }
    }


def is_tool_error(payload: Any) -> bool:
    """True when ``payload`` is a marked inline tool-error signal."""

    return isinstance(payload, dict) and TOOL_ERROR_MARKER in payload


def tool_error_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract the ``{code, message, retryable, details}`` block from a marked payload."""

    return dict(payload[TOOL_ERROR_MARKER])


def _code_for_http_status(status_code: int) -> ErrorCode:
    if status_code == 400:
        return ErrorCode.INVALID_ARGUMENT
    if status_code == 401:
        return ErrorCode.UNAUTHENTICATED
    if status_code == 403:
        return ErrorCode.PERMISSION_DENIED
    if status_code == 404:
        return ErrorCode.NOT_FOUND
    if status_code == 409:
        return ErrorCode.CONFLICT
    if status_code == 429:
        return ErrorCode.RATE_LIMITED
    if 500 <= status_code < 600:
        return ErrorCode.UPSTREAM_ERROR
    if 400 <= status_code < 500:
        return ErrorCode.INVALID_ARGUMENT
    return ErrorCode.UPSTREAM_ERROR


def _upstream_http_message(status_code: int, body: Any) -> str:
    if isinstance(body, dict):
        upstream = body.get("message") or body.get("detail")
        if isinstance(upstream, str) and upstream.strip():
            if status_code in (400, 422):
                # The caller's argument was rejected: say what is wrong with it, without
                # an "upstream failed" frame that reads like a server fault.
                return upstream.strip()[:300]
            return f"Upstream request failed with HTTP {status_code}: {upstream.strip()[:300]}"
    return f"Upstream request failed with HTTP {status_code}"


_MAX_UPSTREAM_TEXT = 500
_UPSTREAM_KEYS = ("code", "error", "message", "detail", "details", "request_id")


def _validation_errors(exc: ValidationError) -> list[dict[str, Any]]:
    """JSON-safe, bounded validation errors (no doc URLs, no exception objects)."""

    errors: list[dict[str, Any]] = []
    for item in exc.errors()[:20]:
        entry: dict[str, Any] = {
            "type": item.get("type"),
            "loc": [part if isinstance(part, (str, int)) else str(part) for part in item["loc"]],
            "msg": str(item.get("msg") or "")[:300],
        }
        value = item.get("input")
        if isinstance(value, (bool, int, float)):
            entry["input"] = value
        errors.append(entry)
    return errors


def _validation_message(errors: list[dict[str, Any]]) -> str:
    if not errors:
        return "Invalid tool arguments"
    first = errors[0]
    location = ".".join(str(part) for part in first["loc"]) or "arguments"
    return f"Invalid tool arguments: {location}: {first['msg']}"


def _bounded_upstream_body(body: Any) -> Any:
    """Keep only the error-shaped part of an upstream body, size-bounded."""

    if isinstance(body, dict):
        kept = {key: body[key] for key in _UPSTREAM_KEYS if key in body}
        text = json.dumps(kept, default=str)
        if len(text) > _MAX_UPSTREAM_TEXT * 4:
            return {"truncated": True, "message": text[:_MAX_UPSTREAM_TEXT]}
        return kept or None
    if isinstance(body, str):
        return body.strip()[:_MAX_UPSTREAM_TEXT] or None
    return None


class UpstreamResponseError(Exception):
    """An upstream (platform-api, integration) answered with an unusable body.

    Raised instead of letting ``ValueError``/``ValidationError`` escape: those map to
    INVALID_ARGUMENT, which would blame the caller for a malformed upstream response.
    """


class ResourceNotFoundError(Exception):
    """A named resource does not exist; the message says what to use instead."""


def map_exception(exc: Exception) -> dict[str, Any]:
    """Map an exception to canonical error fields ``{code, message, retryable, details}``.

    Messages never carry internal URLs, stack traces or exception reprs.
    """

    if isinstance(exc, ResourceNotFoundError):
        return {
            "code": ErrorCode.NOT_FOUND,
            "message": str(exc),
            "retryable": False,
            "details": None,
        }

    if isinstance(exc, UpstreamResponseError):
        return {
            "code": ErrorCode.UPSTREAM_ERROR,
            "message": str(exc) or "Upstream returned an unusable response",
            "retryable": True,
            "details": {"dependency_error": "malformed_response"},
        }

    # pydantic input validation
    if isinstance(exc, ValidationError):
        errors = _validation_errors(exc)
        return {
            "code": ErrorCode.INVALID_ARGUMENT,
            "message": _validation_message(errors),
            "retryable": False,
            "details": {"errors": errors},
        }

    # plain argument errors raised by handlers
    if isinstance(exc, (ValueError, TypeError)):
        return {
            "code": ErrorCode.INVALID_ARGUMENT,
            "message": str(exc),
            "retryable": False,
            "details": None,
        }

    # upstream HTTP errors from platform-api / integrations
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        code = _code_for_http_status(status_code)
        details: dict[str, Any] = {"http_status": status_code}
        retry_after = exc.response.headers.get("Retry-After")
        if retry_after and retry_after.strip().isdigit():
            details["retry_after_seconds"] = int(retry_after.strip())
        try:
            body = exc.response.json()
        except ValueError:
            body = exc.response.text
        upstream = _bounded_upstream_body(body)
        if upstream:
            details["upstream_response"] = upstream
        return {
            "code": code,
            # str(exc) embeds the internal upstream URL; never return it to clients.
            "message": _upstream_http_message(status_code, body),
            "retryable": default_retryable(code),
            "details": details,
        }

    # httpx messages can embed internal hostnames/URLs: use fixed messages.
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return {
            "code": ErrorCode.TIMEOUT,
            "message": "Upstream request timed out",
            "retryable": True,
            "details": {"dependency_error": exc.__class__.__name__},
        }

    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionError)):
        return {
            "code": ErrorCode.INTEGRATION_UNAVAILABLE,
            "message": "Upstream integration is unavailable",
            "retryable": True,
            "details": {"dependency_error": exc.__class__.__name__},
        }

    if isinstance(exc, httpx.HTTPError):
        return {
            "code": ErrorCode.UPSTREAM_ERROR,
            "message": "Upstream request failed",
            "retryable": True,
            "details": {"dependency_error": exc.__class__.__name__},
        }

    # Unexpected failure: the exception text may hold internals; log it, do not return it.
    logger.warning("mcp_tool_internal_error", exc_info=exc)
    return {
        "code": ErrorCode.INTERNAL_ERROR,
        "message": "Internal error while running the tool",
        "retryable": False,
        "details": {"exception_type": exc.__class__.__name__},
    }


def structured_guard_error(raw: str) -> dict[str, Any]:
    """Map an integration or entitlement guard rejection to a canonical error.

    ``raw`` is a JSON string (or plain text) produced by a guard.  Integration
    guards without an explicit code retain the historical
    ``INTEGRATION_UNAVAILABLE`` fallback; entitlement guards preserve their
    deliberately stable public error codes.
    """

    message = raw
    details: Any = None
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        decoded = None
    if isinstance(decoded, dict):
        message = str(decoded.get("message") or decoded.get("error") or raw)
        details = decoded
        raw_code = decoded.get("code")
        if isinstance(raw_code, str):
            try:
                code = ErrorCode(raw_code)
            except ValueError:
                code = ErrorCode.INTEGRATION_UNAVAILABLE
            else:
                return tool_error(
                    code,
                    message,
                    retryable=default_retryable(code),
                    details=details,
                )
    return tool_error(
        ErrorCode.INTEGRATION_UNAVAILABLE,
        message,
        retryable=False,
        details=details,
    )


def _canonical_code(code: ErrorCode | str) -> ErrorCode | None:
    if isinstance(code, ErrorCode):
        return code
    try:
        return ErrorCode(str(code))
    except ValueError:
        return None


def structured_tool_exception(
    exc: Exception,
    *,
    code: ErrorCode | str | None = None,
) -> dict[str, Any]:
    """Map an exception to a marked inline tool-error payload.

    ``code`` overrides the inferred canonical code when a caller has more context.
    """

    fields = map_exception(exc)
    if code is not None:
        resolved = _canonical_code(code)
        if resolved is None:
            # A legacy integration-specific label (e.g. ``GRAFANA_HTTP_ERROR``) is not a
            # canonical code: keep the code inferred from the exception (HTTP status,
            # timeout, ...) and record the label instead of failing the error path.
            details = fields.get("details")
            details = dict(details) if isinstance(details, dict) else {}
            details["integration_error"] = str(code)
            fields["details"] = details
        else:
            fields["code"] = resolved
            fields["retryable"] = default_retryable(resolved)
    return tool_error(
        fields["code"],
        fields["message"],
        retryable=fields["retryable"],
        details=fields.get("details"),
    )
