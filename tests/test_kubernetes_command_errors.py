"""platform-api failures of a Kubernetes command keep their meaning for MCP callers.

Under load on 2026-12-19 a retryable platform-api 503 reached the client as a
non-retryable INTERNAL_ERROR whose message was the raw upstream JSON.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from incidentflow_mcp.mcp.compatibility.fastmcp_contracts import nested_kubernetes_failure
from incidentflow_mcp.mcp.services.kubernetes_commands import _send_k8s_command
from incidentflow_mcp.tools.contracts import ErrorCode, default_retryable

_URL = "http://platform.internal.example/api/v1/agents/clusters/c1/commands"


class _FailingClient:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def send_agent_command(self, **_: Any) -> dict[str, Any]:
        raise self._exc


def _http_error(status: int, **kwargs: Any) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", _URL)
    response = httpx.Response(status, request=request, **kwargs)
    return httpx.HTTPStatusError("failed", request=request, response=response)


async def _failure(exc: Exception) -> dict[str, Any]:
    response = await _send_k8s_command(
        client=_FailingClient(exc),  # type: ignore[arg-type]
        bearer_token="t",
        cluster_id="c1",
        action="k8s.list_pods",
        params={"namespace": "demo"},
    )
    failure = nested_kubernetes_failure(response)
    assert failure is not None
    return failure


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [
        (401, ErrorCode.UNAUTHENTICATED, False),
        (403, ErrorCode.PERMISSION_DENIED, False),
        (404, ErrorCode.NOT_FOUND, False),
        (429, ErrorCode.RATE_LIMITED, True),
        (500, ErrorCode.UPSTREAM_ERROR, True),
        (503, ErrorCode.UPSTREAM_ERROR, True),
    ],
)
async def test_http_status_maps_to_canonical_code(
    status: int, code: ErrorCode, retryable: bool
) -> None:
    failure = await _failure(_http_error(status, json={"message": "Retry shortly."}))

    assert failure["code"] is code
    # None means "use the default of the code" in the error envelope.
    assert failure["retryable"] is None
    assert default_retryable(failure["code"]) is retryable
    assert failure["message"] == f"Upstream request failed with HTTP {status}: Retry shortly."


@pytest.mark.asyncio
async def test_non_json_upstream_body_is_not_returned() -> None:
    failure = await _failure(_http_error(503, text="<html>upstream at 10.244.0.216</html>"))

    assert failure["code"] is ErrorCode.UPSTREAM_ERROR
    assert "10.244.0.216" not in str(failure)


@pytest.mark.asyncio
async def test_unreachable_platform_api_hides_internal_host() -> None:
    failure = await _failure(httpx.ConnectError("cannot connect to platform.internal.example"))

    assert failure["code"] is ErrorCode.INTEGRATION_UNAVAILABLE
    assert default_retryable(failure["code"]) is True
    assert "platform.internal.example" not in str(failure)


def test_unknown_agent_code_stays_internal_error() -> None:
    failure = nested_kubernetes_failure(
        {"status": "failed", "error": {"code": "something_new", "message": "x"}}
    )

    assert failure is not None
    assert failure["code"] is ErrorCode.INTERNAL_ERROR
