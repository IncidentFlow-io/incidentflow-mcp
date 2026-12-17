"""MCP-007 (error hygiene) and MCP-008 (identifier validation at the MCP boundary)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from mcp.types import CallToolResult
from pydantic import BaseModel, ValidationError

from incidentflow_mcp.auth.context import clear_current_auth_context, set_current_auth_context
from incidentflow_mcp.config import Settings
from incidentflow_mcp.mcp.errors import map_exception
from incidentflow_mcp.mcp.registration import investigations as investigation_registration
from incidentflow_mcp.mcp.server import create_mcp_server

_UUID = "be02f333-7333-4072-bf56-e44b4572715c"


@pytest.fixture
def platform_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    settings = Settings(
        _env_file=None,
        incidentflow_pat="t",
        platform_api_base_url="https://platform.internal.example",
        environment="test",
        redis_url="redis://test-only",
    )
    monkeypatch.setattr("incidentflow_mcp.config.settings._settings", settings)
    return settings


@pytest.fixture
def auth_context():
    set_current_auth_context(
        {
            "authenticated": True,
            "auth_method": "oauth",
            "bearer_token": "token",
            "workspace_id": "ws_123",
            "user_id": "user_123",
        }
    )
    yield
    clear_current_auth_context()


def _envelope(result: Any) -> dict[str, Any]:
    if isinstance(result, CallToolResult):
        return dict(result.structuredContent or {})
    return result if isinstance(result, dict) else json.loads(result)


# --- MCP-008 -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("investigation_get", {"investigation_id": "not-a-uuid"}),
        ("investigation_continue", {"investigation_id": "123", "reason": "x"}),
        ("investigation_recheck", {"investigation_id": "inv_abc"}),
    ],
)
async def test_malformed_investigation_id_is_rejected_before_any_platform_call(
    monkeypatch: pytest.MonkeyPatch, platform_settings, auth_context, tool, arguments
) -> None:
    calls: list[tuple[str, str]] = []

    async def fake_request(self, method: str, path: str, **_: Any) -> dict[str, Any]:
        calls.append((method, path))
        return {}

    monkeypatch.setattr(
        investigation_registration.PlatformInvestigationsClient, "_request", fake_request
    )
    mcp = create_mcp_server()
    envelope = _envelope(await mcp._tool_manager.call_tool(tool, arguments))

    assert envelope["status"] == "error"
    assert envelope["error"]["code"] == "INVALID_ARGUMENT"
    assert "must be a UUID" in envelope["error"]["message"]
    assert envelope["error"]["retryable"] is False
    assert calls == []


async def test_valid_but_missing_investigation_returns_not_found(
    monkeypatch: pytest.MonkeyPatch, platform_settings, auth_context
) -> None:
    async def fake_request(self, method: str, path: str, **_: Any) -> dict[str, Any]:
        request = httpx.Request(method, f"https://platform.internal.example{path}")
        response = httpx.Response(
            404, json={"code": "not_found", "message": "Investigation not found"}, request=request
        )
        raise httpx.HTTPStatusError("404", request=request, response=response)

    monkeypatch.setattr(
        investigation_registration.PlatformInvestigationsClient, "_request", fake_request
    )
    mcp = create_mcp_server()
    envelope = _envelope(
        await mcp._tool_manager.call_tool("investigation_get", {"investigation_id": _UUID})
    )

    # A foreign-workspace id gets the same 404 from platform-api: no existence leak.
    assert envelope["error"]["code"] == "NOT_FOUND"
    assert "platform.internal.example" not in json.dumps(envelope)


async def test_uppercase_uuid_is_normalized_and_forwarded(
    monkeypatch: pytest.MonkeyPatch, platform_settings, auth_context
) -> None:
    calls: list[str] = []

    async def fake_request(self, method: str, path: str, **_: Any) -> dict[str, Any]:
        calls.append(path)
        return {"accepted": True, "job_id": "j", "investigation_id": _UUID, "mode": "recheck"}

    monkeypatch.setattr(
        investigation_registration.PlatformInvestigationsClient, "_request", fake_request
    )
    mcp = create_mcp_server()
    await mcp._tool_manager.call_tool("investigation_recheck", {"investigation_id": _UUID.upper()})

    assert calls == [f"/api/v1/investigations/{_UUID}/recheck"]


async def test_investigation_id_schema_advertises_uuid_format() -> None:
    tools = {tool.name: tool for tool in await create_mcp_server().list_tools()}
    for name in ("investigation_get", "investigation_continue", "investigation_recheck"):
        prop = tools[name].inputSchema["properties"]["investigation_id"]
        assert prop["format"] == "uuid"


async def test_incident_summary_rejects_non_uuid_when_platform_is_configured(
    monkeypatch: pytest.MonkeyPatch, platform_settings, auth_context
) -> None:
    from incidentflow_mcp.mcp.registration import async_jobs

    calls: list[str] = []

    async def fake_get(self, incident_id: str) -> dict[str, Any]:
        calls.append(incident_id)
        return {}

    monkeypatch.setattr(async_jobs.PlatformIncidentsClient, "get", fake_get)
    mcp = create_mcp_server()
    envelope = _envelope(
        await mcp._tool_manager.call_tool("incident_summary", {"incident_id": "INC-001"})
    )

    assert envelope["error"]["code"] == "INVALID_ARGUMENT"
    assert "incident UUID" in envelope["error"]["message"]
    assert calls == []


async def test_incident_summary_points_knowledge_ids_to_knowledge_get(
    monkeypatch: pytest.MonkeyPatch, platform_settings, auth_context
) -> None:
    """Regression (DEV audit): qdrant-2026-05-30 from knowledge search gave a bare
    INVALID_ARGUMENT, and its ui_id a bare 'Incident not found'."""

    from incidentflow_mcp.mcp.registration import async_jobs

    async def fake_get(self, incident_id: str) -> dict[str, Any]:
        request = httpx.Request("GET", f"https://platform.example/incidents/{incident_id}")
        response = httpx.Response(404, json={"detail": "Incident not found"}, request=request)
        raise httpx.HTTPStatusError("404", request=request, response=response)

    monkeypatch.setattr(async_jobs.PlatformIncidentsClient, "get", fake_get)
    monkeypatch.setattr(async_jobs.PlatformIncidentsClient, "get_timeline", fake_get)
    mcp = create_mcp_server()

    label = _envelope(
        await mcp._tool_manager.call_tool("incident_summary", {"incident_id": "qdrant-2026-05-30"})
    )
    assert label["error"]["code"] == "INVALID_ARGUMENT"
    assert "knowledge_get" in label["error"]["message"]

    knowledge_uuid = _envelope(
        await mcp._tool_manager.call_tool(
            "incident_summary", {"incident_id": "d3540924-8e5a-4140-b424-c2b34d6344ab"}
        )
    )
    assert knowledge_uuid["error"]["code"] == "NOT_FOUND"
    assert "knowledge_get" in knowledge_uuid["error"]["message"]
    assert "incidentflow_incident_id" in knowledge_uuid["error"]["message"]


def test_knowledge_results_say_which_incident_id_incident_summary_accepts() -> None:
    from incidentflow_mcp.tools.knowledge_search_tools import normalize_knowledge_ids

    archive = normalize_knowledge_ids(
        {"sourceScope": "workspace", "metadata": {"incident_id": "qdrant-2026-05-30"}}
    )["metadata"]
    assert archive["incident_id"] == "qdrant-2026-05-30"  # the label is kept
    assert archive["incidentflow_incident_id"] is None
    assert archive["incident_summary_supported"] is False

    real = normalize_knowledge_ids(
        {
            "sourceScope": "workspace",
            "metadata": {"incident_id": "6A0542D0-7CCB-4733-BDC6-286F7BF9B88F"},
        }
    )["metadata"]
    assert real["incidentflow_incident_id"] == "6a0542d0-7ccb-4733-bdc6-286f7bf9b88f"
    assert real["incident_summary_supported"] is True


# --- MCP-007 -----------------------------------------------------------------


def test_validation_errors_are_json_safe_and_actionable() -> None:
    class Args(BaseModel):
        limit: int

    with pytest.raises(ValidationError) as exc_info:
        Args.model_validate({"limit": "many"})
    fields = map_exception(exc_info.value)

    assert fields["code"] == "INVALID_ARGUMENT"
    assert fields["message"].startswith("Invalid tool arguments: limit:")
    error = fields["details"]["errors"][0]
    assert "url" not in error
    json.dumps(fields["details"])  # no exception objects in ctx


def test_internal_errors_do_not_leak_exception_text() -> None:
    fields = map_exception(RuntimeError("password=hunter2 at /srv/app/secret.py"))

    assert fields["code"] == "INTERNAL_ERROR"
    assert "hunter2" not in fields["message"]
    assert fields["details"] == {"exception_type": "RuntimeError"}


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (
            httpx.ConnectError("connect to http://10.0.0.5:8080/internal failed"),
            "INTEGRATION_UNAVAILABLE",
        ),
        (httpx.ReadTimeout("timed out reading http://10.0.0.5:8080/internal"), "TIMEOUT"),
        (httpx.RemoteProtocolError("peer closed http://10.0.0.5:8080/internal"), "UPSTREAM_ERROR"),
    ],
)
def test_dependency_errors_do_not_expose_internal_urls(exc: Exception, code: str) -> None:
    fields = map_exception(exc)

    assert fields["code"] == code
    assert fields["retryable"] is True
    assert "10.0.0.5" not in json.dumps(fields, default=str)


def test_upstream_body_is_reduced_to_error_fields() -> None:
    request = httpx.Request("GET", "https://platform.internal.example/api/v1/x")
    response = httpx.Response(
        422,
        json={"detail": "bad id", "internal_trace": "x" * 5000, "sql": "select *"},
        request=request,
    )
    fields = map_exception(httpx.HTTPStatusError("422", request=request, response=response))

    assert fields["code"] == "INVALID_ARGUMENT"
    assert fields["details"]["upstream_response"] == {"detail": "bad id"}
    assert "platform.internal.example" not in fields["message"]


def test_tool_envelope_request_id_matches_the_http_request_id(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from incidentflow_mcp.app import create_app
    from incidentflow_mcp.auth.repository import InMemoryTokenRepository

    settings = Settings(
        _env_file=None,
        incidentflow_pat="test-secret-token",
        platform_api_base_url=None,
        environment="test",
        log_level="warning",
        redis_url="redis://test-only",
        tool_limit_authenticated_per_min=100,
    )
    monkeypatch.setattr("incidentflow_mcp.config.settings._settings", settings)
    monkeypatch.setattr("incidentflow_mcp.auth.repository._repo", InMemoryTokenRepository())
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        response = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer test-secret-token",
                "Accept": "application/json, text/event-stream",
                "x-workspace-id": "ws-1",
                "x-user-id": "u-1",
                "x-request-id": "trace-abc-123",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "incident_summary", "arguments": {}},
            },
        )

    assert response.headers["x-request-id"] == "trace-abc-123"
    data = [line for line in response.text.splitlines() if line.startswith("data: ")]
    result = json.loads(data[-1].removeprefix("data: "))["result"]
    assert result["isError"] is True
    envelope = result["structuredContent"]
    assert envelope["request_id"] == "req_trace-abc-123"
    # One structured object plus one plain-JSON text block; no nested wrappers.
    assert len(result["content"]) == 1
    assert json.loads(result["content"][0]["text"]) == envelope
