"""Smoke tests: Argo CD tools are declared in the registry and registered on the server."""

from __future__ import annotations

from incidentflow_mcp.mcp.server import create_mcp_server
from incidentflow_mcp.tools.registry import get_tool_specs

ARGOCD_TOOLS = {
    "argocd_connection_health",
    "argocd_list_applications",
    "argocd_get_application",
    "argocd_get_application_resources",
    "argocd_find_recent_deployments",
    "argocd_analyze_application",
}


def test_registry_declares_argocd_tools() -> None:
    specs = {s.name: s for s in get_tool_specs()}
    assert ARGOCD_TOOLS <= set(specs)
    for name in ARGOCD_TOOLS:
        spec = specs[name]
        assert spec.description
        assert spec.required_integration == "argocd"
        assert spec.input_schema["type"] == "object"
        assert "workspace_id" not in spec.input_schema["properties"]
        assert spec.annotations["readOnlyHint"] is True
        assert spec.annotations["openWorldHint"] is False
        assert spec.annotations["destructiveHint"] is False
        assert spec.structured_output is True


def test_required_inputs_declared() -> None:
    specs = {s.name: s for s in get_tool_specs()}
    assert specs["argocd_connection_health"].input_schema["required"] == []
    assert specs["argocd_list_applications"].input_schema["required"] == []
    assert specs["argocd_find_recent_deployments"].input_schema["required"] == []
    assert specs["argocd_get_application"].input_schema["required"] == ["name"]
    assert specs["argocd_get_application_resources"].input_schema["required"] == ["name"]
    app_props = specs["argocd_get_application"].input_schema["properties"]
    assert app_props["include"]["items"]["enum"] == ["sync_history", "last_operation"]
    assert app_props["sync_history_limit"]["maximum"] == 100
    assert app_props["resource_limit"]["maximum"] == 200
    assert specs["argocd_analyze_application"].input_schema["required"] == ["name"]


async def test_server_registers_argocd_tools() -> None:
    mcp = create_mcp_server()
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    names = set(tools)
    assert ARGOCD_TOOLS <= names

    for name in ARGOCD_TOOLS:
        assert tools[name].outputSchema["type"] == "object"

    assert tools["argocd_list_applications"].inputSchema["properties"]["limit"]["maximum"] == 200
    assert (
        tools["argocd_find_recent_deployments"].inputSchema["properties"]["limit"]["maximum"] == 200
    )
    assert (
        tools["argocd_get_application"].inputSchema["properties"]["sync_history_limit"]["maximum"]
        == 100
    )
    assert tools["argocd_get_application"].inputSchema["properties"]["name"]["minLength"] == 1
    assert tools["argocd_get_application"].inputSchema["properties"]["response_mode"]["enum"] == [
        "compact",
        "full",
    ]
    assert (
        tools["argocd_get_application"].inputSchema["properties"]["history_limit"]["maximum"] == 20
    )
    assert (
        tools["argocd_get_application_resources"].inputSchema["properties"]["limit"]["maximum"]
        == 200
    )
    assert (
        tools["argocd_analyze_application"].inputSchema["properties"]["history_limit"]["maximum"]
        == 20
    )


import pytest  # noqa: E402


@pytest.mark.parametrize(
    ("arguments", "expected_history_limit"),
    [
        ({"name": "checkout"}, 5),
        ({"name": "checkout", "include": ["sync_history"], "sync_history_limit": 3}, 3),
        ({"name": "checkout", "include": ["sync_history"], "sync_history_limit": 50}, 5),
        (
            {
                "name": "checkout",
                "include": ["sync_history"],
                "sync_history_limit": 3,
                "history_limit": 2,
            },
            2,
        ),
    ],
)
async def test_sync_history_limit_also_bounds_the_default_embedded_history(
    monkeypatch: pytest.MonkeyPatch, arguments: dict, expected_history_limit: int
) -> None:
    """MCP-014: sync_history_limit=3 must not return 5 embedded history entries."""
    from incidentflow_mcp.mcp.context import ToolRegistrationContext
    from incidentflow_mcp.mcp.registration import argocd as registration
    from incidentflow_mcp.tools.argocd import ArgoCDOutput

    seen: dict[str, int] = {}

    async def no_guard(self, tool_name: str):
        return None

    async def fake_get_application(client, *, history_limit: int, **_: object) -> ArgoCDOutput:
        seen["history_limit"] = history_limit
        return ArgoCDOutput.model_validate({"application": {"name": "checkout"}})

    async def fake_sync_history(client, *, limit: int, **_: object) -> ArgoCDOutput:
        seen["sync_history_limit"] = limit
        return ArgoCDOutput.model_validate({"history": []})

    monkeypatch.setattr(ToolRegistrationContext, "resolve_tool_guard", no_guard)
    monkeypatch.setattr(registration.argocd_tools, "argocd_get_application", fake_get_application)
    monkeypatch.setattr(registration.argocd_tools, "argocd_get_sync_history", fake_sync_history)
    monkeypatch.setattr(registration, "PlatformArgoCDClient", lambda *a, **k: object())

    from incidentflow_mcp.auth.context import (
        clear_current_auth_context,
        set_current_auth_context,
    )

    set_current_auth_context(
        {"authenticated": True, "auth_method": "oauth", "bearer_token": "t", "workspace_id": "ws"}
    )
    try:
        mcp = create_mcp_server()
        result = await mcp._tool_manager.call_tool("argocd_get_application", arguments)
    finally:
        clear_current_auth_context()

    assert seen.get("history_limit") == expected_history_limit, result
