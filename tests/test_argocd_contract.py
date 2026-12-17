"""Argo CD tools end to end through the MCP server (platform-api mocked with httpx).

Covers the canonical error contract (the code in the response is the code that is
logged and counted), the diff tool, the single-read get_application sections and
graceful degradation against an older platform-api.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from incidentflow_mcp.auth.context import clear_current_auth_context, set_current_auth_context
from incidentflow_mcp.config import Settings
from incidentflow_mcp.mcp.compatibility import fastmcp_contracts
from incidentflow_mcp.mcp.context import ToolRegistrationContext
from incidentflow_mcp.mcp.registration import argocd as registration
from incidentflow_mcp.mcp.server import create_mcp_server
from incidentflow_mcp.platform_api.argocd_client import PlatformArgoCDClient

SOURCE = {
    "type": "argocd",
    "integration_id": "int-1",
    "integration_name": "Production Argo CD",
    "server_url": "http://argo-cd.example",
    "fetched_at": "2026-12-16T21:44:04Z",
}

Handler = Callable[[httpx.Request], httpx.Response]


class _Harness:
    def __init__(self) -> None:
        self.handler: Handler = lambda _r: httpx.Response(500)
        self.requests: list[httpx.Request] = []
        self.failures: list[dict[str, Any]] = []

    def transport(self) -> httpx.MockTransport:
        def _record(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.handler(request)

        return httpx.MockTransport(_record)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Harness]:
    state = _Harness()
    settings = Settings(
        _env_file=None,
        platform_api_base_url="http://platform.test",
        platform_api_internal_api_key="secret-key",
    )

    async def no_guard(self: Any, tool_name: str) -> None:
        return None

    monkeypatch.setattr(ToolRegistrationContext, "resolve_tool_guard", no_guard)
    monkeypatch.setattr(
        registration,
        "PlatformArgoCDClient",
        lambda _settings, *, workspace_id: PlatformArgoCDClient(
            settings, workspace_id=workspace_id, transport=state.transport()
        ),
    )
    monkeypatch.setattr(
        fastmcp_contracts,
        "record_tool_failure",
        lambda **fields: state.failures.append(fields),
    )
    set_current_auth_context(
        {"authenticated": True, "auth_method": "oauth", "bearer_token": "t", "workspace_id": "ws"}
    )
    try:
        yield state
    finally:
        clear_current_auth_context()


async def _call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    mcp = create_mcp_server()
    result = await mcp._tool_manager.call_tool(name, arguments)
    envelope = result.structuredContent if hasattr(result, "structuredContent") else result
    assert isinstance(envelope, dict)
    return envelope


def _platform_error(code: str, http_status: int, status: str = "failed") -> Handler:
    return lambda _r: httpx.Response(
        200,
        json={
            "ok": False,
            "status": status,
            "source": SOURCE,
            "truncated": False,
            "warnings": [],
            "error": {
                "code": code,
                "message": "Argo CD said no",
                "http_status": http_status,
                "details": {"argocd_operation": "get_application", "application_name": "app"},
            },
        },
    )


_TOOLS: list[tuple[str, dict[str, Any]]] = [
    ("argocd_list_applications", {}),
    ("argocd_get_application", {"name": "app"}),
    ("argocd_get_application_resources", {"name": "app"}),
    ("argocd_get_application_diff", {"name": "app"}),
    ("argocd_find_recent_deployments", {}),
    ("argocd_analyze_application", {"name": "app"}),
]


@pytest.mark.parametrize(
    ("argocd_code", "http_status", "expected"),
    [
        ("ARGOCD_AUTHENTICATION_FAILED", 401, "INTEGRATION_UNAVAILABLE"),
        ("ARGOCD_RBAC_DENIED", 403, "PERMISSION_DENIED"),
        ("APPLICATION_NOT_FOUND", 404, "NOT_FOUND"),
        ("ARGOCD_RATE_LIMITED", 429, "RATE_LIMITED"),
        ("ARGOCD_UPSTREAM_UNAVAILABLE", 502, "UPSTREAM_ERROR"),
        ("ARGOCD_TIMEOUT", 504, "TIMEOUT"),
        ("ARGOCD_UPSTREAM_UNAVAILABLE", 503, "UPSTREAM_ERROR"),
        ("ARGOCD_MALFORMED_RESPONSE", 502, "UPSTREAM_ERROR"),
        ("ARGOCD_SOMETHING_NEW", 418, "UPSTREAM_ERROR"),
    ],
)
async def test_argocd_failures_map_to_one_code_everywhere(
    harness: _Harness, argocd_code: str, http_status: int, expected: str
) -> None:
    harness.handler = _platform_error(argocd_code, http_status)

    for tool, arguments in _TOOLS:
        harness.failures.clear()
        envelope = await _call(tool, arguments)

        assert envelope["status"] == "error", tool
        assert envelope["error"]["code"] == expected, tool
        assert envelope["error"]["details"]["argocd_error"]["code"] == argocd_code
        # The code logged/counted for the failure is the code in the response.
        assert [f["error_code"] for f in harness.failures] == [expected], tool
        assert "INVALID_ARGUMENT" not in json.dumps(envelope)


async def test_missing_app_403_stays_ambiguous(harness: _Harness) -> None:
    harness.handler = _platform_error("ARGOCD_RBAC_DENIED", 403, status="permission_denied")

    envelope = await _call("argocd_get_application_diff", {"name": "app"})

    assert envelope["error"]["code"] == "PERMISSION_DENIED"
    assert "was not found or is not visible" in envelope["error"]["message"]


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(200, text="<html>proxy error</html>"), "UPSTREAM_ERROR"),
        (httpx.Response(200, json=["not", "an", "object"]), "UPSTREAM_ERROR"),
        (httpx.Response(200, json={"ok": True}), "UPSTREAM_ERROR"),  # no source
        (httpx.Response(500, json={"code": "internal", "message": "boom"}), "UPSTREAM_ERROR"),
        (httpx.Response(429, json={"code": "rate_limited", "message": "slow"}), "RATE_LIMITED"),
        (httpx.Response(422, json={"code": "validation", "message": "bad"}), "INVALID_ARGUMENT"),
    ],
)
async def test_platform_api_transport_failures(
    harness: _Harness, response: httpx.Response, expected: str
) -> None:
    harness.handler = lambda _r: response

    envelope = await _call("argocd_get_application", {"name": "app"})

    assert envelope["error"]["code"] == expected
    assert [f["error_code"] for f in harness.failures] == [expected]


async def test_platform_api_timeout_and_connection_error(harness: _Harness) -> None:
    def _timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("", request=request)

    harness.handler = _timeout
    timeout = await _call("argocd_get_application_diff", {"name": "app"})
    assert timeout["error"]["code"] == "TIMEOUT"

    def _refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    harness.handler = _refused
    refused = await _call("argocd_get_application_diff", {"name": "app"})
    assert refused["error"]["code"] == "INTEGRATION_UNAVAILABLE"


async def test_invalid_input_is_rejected_before_platform_api(harness: _Harness) -> None:
    for tool, arguments in (
        ("argocd_get_application_diff", {"name": ""}),
        ("argocd_get_application_diff", {"name": "app", "response_mode": "raw"}),
        ("argocd_get_application_diff", {"name": "app", "limit": 0}),
        ("argocd_find_recent_deployments", {"mode": "everything"}),
    ):
        envelope = await _call(tool, arguments)
        assert envelope["error"]["code"] == "INVALID_ARGUMENT", (tool, arguments)
    assert harness.requests == []


# --- diff tool ---------------------------------------------------------------------
def _diff_payload() -> dict[str, Any]:
    return {
        "ok": True,
        "application": {
            "name": "incidentflow-qa-cockpit-prod",
            "project": "services",
            "destination": {"server": "https://kubernetes.default.svc", "namespace": "prod"},
            "health_status": "Healthy",
            "sync_status": "OutOfSync",
        },
        "revisions": {"compared": "b081d880", "last_deployed": "9c72cd86"},
        "comparison": {"compared_at": "2026-12-16T21:42:22Z", "conditions": []},
        "summary": {"analyzed": 2, "changed": 1, "modified": 1, "missing": 0, "extra": 0},
        "resources": [
            {
                "group": "apps",
                "kind": "Deployment",
                "namespace": "prod",
                "name": "qa-cockpit",
                "sync_status": "OutOfSync",
                "change_type": "modified",
                "field_changes": [
                    {
                        "path": "spec.template.spec.containers[name=app].image",
                        "change": "changed",
                        "live": "repo/app:1.0.0",
                        "desired": "repo/app:1.1.0",
                    },
                    {
                        "path": "spec.template.spec.containers[name=app].env[name=TOKEN].value",
                        "change": "changed",
                        "live": "[REDACTED]",
                        "desired": "[REDACTED]",
                        "redacted": True,
                    },
                ],
            }
        ],
        "response_mode": "compact",
        "only_changed": True,
        "limits": {"max_resources": 20},
        "truncation": {"truncated": False},
        "truncated": False,
        "warnings": [],
        "source": SOURCE,
    }


async def test_diff_tool_forwards_parameters_and_returns_contract(harness: _Harness) -> None:
    harness.handler = lambda _r: httpx.Response(200, json=_diff_payload())

    envelope = await _call(
        "argocd_get_application_diff",
        {
            "name": "incidentflow-qa-cockpit-prod",
            "resource_kind": "Deployment",
            "only_changed": False,
            "limit": 5,
            "response_mode": "full",
        },
    )

    assert envelope["status"] == "success"
    data = envelope["data"]
    assert data["summary"]["modified"] == 1
    assert data["resources"][0]["field_changes"][0]["desired"] == "repo/app:1.1.0"
    assert "extensions" not in data  # every field is part of the strict contract
    request = harness.requests[0]
    assert request.url.path == "/internal/integrations/argocd/application/diff"
    assert harness.bodies()[0] == {
        "workspace_id": "ws",
        "name": "incidentflow-qa-cockpit-prod",
        "resource_kind": "Deployment",
        "only_changed": False,
        "limit": 5,
        "response_mode": "full",
    }


async def test_diff_tool_against_older_platform_api(harness: _Harness) -> None:
    harness.handler = lambda _r: httpx.Response(
        404, json={"code": "http_error", "message": "Not Found", "request_id": "r"}
    )

    envelope = await _call("argocd_get_application_diff", {"name": "app"})

    assert envelope["error"]["code"] == "INTEGRATION_UNAVAILABLE"
    assert "platform-api must be upgraded" in envelope["error"]["message"]


async def test_diff_tool_missing_integration_is_not_reported_as_old_platform(
    harness: _Harness,
) -> None:
    harness.handler = lambda _r: httpx.Response(
        404, json={"code": "not_found", "message": "Argo CD integration is not configured"}
    )

    envelope = await _call("argocd_get_application_diff", {"name": "app"})

    assert envelope["error"]["code"] == "NOT_FOUND"
    assert "upgraded" not in envelope["error"]["message"]


# --- get_application: one read, sections derived (old last_operation defect) -------------
def _application_payload() -> dict[str, Any]:
    return {
        "ok": True,
        "application": {
            "name": "incidentflow-qa-cockpit-prod",
            "sync_status": "OutOfSync",
            "revision": "b081d88028a3ee099d0b8fe6a8b406d7c7d1805b",
            "operation": {
                "phase": "Succeeded",
                "message": "successfully synced (all tasks run)",
                "started_at": "2026-11-29T21:19:43Z",
                "finished_at": "2026-11-29T21:19:51Z",
                "sync_revision": "9c72cd86b0dd8f9b672ac8d83978f2fccb00803f",
                "resource_results": [
                    {"kind": "Deployment", "name": "qa", "status": "Synced", "message": "ok"},
                    {"kind": "Service", "name": "qa", "status": "SyncFailed", "message": "x"},
                ],
            },
            "history": [
                {"id": i, "revision": f"rev-{i}", "deployed_at": f"2026-11-{10 + i}T10:00:00Z"}
                for i in range(4)
            ],
        },
        "source": SOURCE,
        "truncated": False,
        "warnings": [],
    }


async def test_get_application_sections_come_from_a_single_read(harness: _Harness) -> None:
    """Old defect: each include section was a separate call; one timing out failed the tool."""
    harness.handler = lambda _r: httpx.Response(200, json=_application_payload())

    envelope = await _call(
        "argocd_get_application",
        {"name": "qa", "include": ["sync_history", "last_operation"], "sync_history_limit": 3},
    )

    assert len(harness.requests) == 1
    data = envelope["data"]
    assert [h["revision"] for h in data["sync_history"]["history"]] == ["rev-3", "rev-2", "rev-1"]
    assert data["sync_history"]["total"] == 4
    last = data["last_operation"]
    # The operation succeeded but the application is OutOfSync now: both are reported.
    assert last["operation"]["phase"] == "Succeeded"
    assert last["current_sync_status"] == "OutOfSync"
    assert last["operation"]["resource_summary"] == {
        "total": 2,
        "by_status": {"Synced": 1, "SyncFailed": 1},
        "problem_count": 1,
    }
    # Compact mode does not repeat the sections inside application.
    app = data["application"]
    assert app["operation_ref"] == "last_operation"
    assert "resource_results" not in app["operation"]
    assert app["history_ref"] == "sync_history"
    assert len(app["history"]) == 1


async def test_get_application_full_mode_keeps_everything(harness: _Harness) -> None:
    harness.handler = lambda _r: httpx.Response(200, json=_application_payload())

    envelope = await _call(
        "argocd_get_application",
        {"name": "qa", "include": ["last_operation"], "response_mode": "full"},
    )

    data = envelope["data"]
    assert len(data["application"]["history"]) == 4
    assert len(data["application"]["operation"]["resource_results"]) == 2
    assert len(data["last_operation"]["operation"]["resource_results"]) == 2


# --- recent deployments against old and new platform-api -------------------------------------
async def test_recent_deployments_history_parameters(harness: _Harness) -> None:
    harness.handler = lambda _r: httpx.Response(
        200,
        json={
            "ok": True,
            "mode": "history",
            "deployments": [],
            "returned": 0,
            "total": 0,
            "limit": 10,
            "next_cursor": None,
            "filters": {"since": "2026-12-01T00:00:00Z"},
            "source": SOURCE,
            "truncated": False,
            "warnings": [],
        },
    )

    envelope = await _call(
        "argocd_find_recent_deployments",
        {"mode": "history", "since": "2026-12-01T00:00:00Z", "application": "api", "limit": 10},
    )

    assert envelope["status"] == "success"
    assert envelope["data"]["mode"] == "history"
    assert harness.bodies()[0] == {
        "workspace_id": "ws",
        "limit": 10,
        "application": "api",
        "mode": "history",
        "since": "2026-12-01T00:00:00Z",
    }


async def test_recent_deployments_default_request_is_unchanged(harness: _Harness) -> None:
    harness.handler = lambda _r: httpx.Response(
        200, json={"ok": True, "deployments": [], "source": SOURCE}
    )

    await _call("argocd_find_recent_deployments", {"project": "services"})

    assert harness.bodies()[0] == {"workspace_id": "ws", "project": "services", "limit": 50}


async def test_recent_deployments_history_against_older_platform_api(harness: _Harness) -> None:
    harness.handler = lambda _r: httpx.Response(
        200, json={"ok": True, "deployments": [], "source": SOURCE, "warnings": []}
    )

    envelope = await _call("argocd_find_recent_deployments", {"mode": "history"})

    assert envelope["status"] == "success"
    assert envelope["data"]["mode"] == "latest"
    assert any("does not support deployment history" in w for w in envelope["meta"]["warnings"])


async def test_successful_response_size_is_observed(harness: _Harness) -> None:
    from prometheus_client import REGISTRY

    def _count() -> float:
        value = REGISTRY.get_sample_value(
            "incidentflow_mcp_tool_response_bytes_count", {"tool": "argocd_get_application_diff"}
        )
        return value or 0.0

    before = _count()
    harness.handler = lambda _r: httpx.Response(200, json=_diff_payload())

    await _call("argocd_get_application_diff", {"name": "app"})

    assert _count() == before + 1


# --- transient connection resets -------------------------------------------------
async def test_sidecar_connection_reset_is_retried_once() -> None:
    """Regression (DEV audit): one diff returned 503 UC upstream_reset_before_response_started."""

    from incidentflow_mcp.config import Settings
    from incidentflow_mcp.platform_api.argocd_client import PlatformArgoCDClient

    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(
                503,
                text="upstream connect error or disconnect/reset before headers. "
                "reset reason: connection termination",
                headers={"content-type": "text/plain"},
            )
        return httpx.Response(200, json={"ok": True, "application": {"name": "checkout"}})

    client = PlatformArgoCDClient(
        Settings(
            _env_file=None,
            platform_api_base_url="https://platform.example",
            platform_api_internal_api_key="internal-token",
            environment="test",
            log_level="warning",
        ),
        workspace_id="ws-1",
        transport=httpx.MockTransport(handler),
    )

    assert (await client.health())["ok"] is True
    assert len(calls) == 2


async def test_platform_api_json_503_is_not_retried() -> None:
    from incidentflow_mcp.config import Settings
    from incidentflow_mcp.platform_api.argocd_client import PlatformArgoCDClient

    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503, json={"code": "unavailable", "message": "Argo CD is down"})

    client = PlatformArgoCDClient(
        Settings(
            _env_file=None,
            platform_api_base_url="https://platform.example",
            platform_api_internal_api_key="internal-token",
            environment="test",
            log_level="warning",
        ),
        workspace_id="ws-1",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(httpx.HTTPStatusError):
        await client.health()
    assert len(calls) == 1
