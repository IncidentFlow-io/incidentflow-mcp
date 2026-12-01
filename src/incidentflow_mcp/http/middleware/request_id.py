"""
Request correlation ID middleware.

Reads X-Request-ID from incoming headers if present; otherwise generates a
UUID4.  Stores the ID in request.state.request_id and echoes it back in the
X-Request-ID response header so clients and logs can correlate requests.
"""

import re
import uuid
from contextvars import ContextVar

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

_SAFE_REQUEST_ID = re.compile(r"[^A-Za-z0-9_.:-]")
_current_http_request_id: ContextVar[str | None] = ContextVar(
    "incidentflow_http_request_id", default=None
)


def current_http_request_id() -> str | None:
    """The X-Request-ID of the HTTP request being served, if any."""

    return _current_http_request_id.get()


def _safe_request_id(raw: str | None) -> str:
    cleaned = _SAFE_REQUEST_ID.sub("", raw or "")[:64]
    return cleaned or str(uuid.uuid4())


class RequestIDMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = _safe_request_id(request.headers.get("x-request-id"))
        request.state.request_id = request_id
        # Copied into the MCP SDK task that runs the tool, so the tool envelope
        # carries the same id as the HTTP response header and the logs.
        token = _current_http_request_id.set(request_id)
        try:
            response = await call_next(request)
        finally:
            _current_http_request_id.reset(token)
        response.headers["x-request-id"] = request_id
        return response
