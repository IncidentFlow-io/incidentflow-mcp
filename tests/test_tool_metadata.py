import json
from pathlib import Path

import pytest

from incidentflow_mcp.auth.context import clear_current_auth_context, set_current_auth_context
from incidentflow_mcp.config import Settings
from incidentflow_mcp.mcp.registration.meta import _CAPABILITY_CATEGORIES
from incidentflow_mcp.mcp.server import create_mcp_server
from incidentflow_mcp.tools.registry import get_tool_specs

EXPECTED_TOOL_NAMES = {
    "incidentflow_capabilities",
    "incidentflow_status",
    "slack_alert_thread",
    "k8s_overview",
    "k8s_inspect_pod",
    "k8s_workload",
    "incidentflow_integrations_status",
    "public_knowledge_search",
    "private_knowledge_search",
    "knowledge_get",
    "incident_summary",
    "correlate_alerts",
    "external_status_check",
    "slack_alerts_list",
    "k8s_connection_health",
    "k8s_list_namespaces",
    "k8s_list_pods",
    "k8s_get_pod_logs",
    "k8s_list_events",
    "k8s_list_deployments",
    "k8s_list_services",
    "grafana_connection_health",
    "grafana_list_dashboards",
    "grafana_get_dashboard",
    "grafana_metrics_query",
    "analyze_dashboard_health",
    "grafana_get_panel_view",
    "argocd_connection_health",
    "argocd_list_applications",
    "argocd_get_application",
    "argocd_get_application_resources",
    "argocd_get_application_diff",
    "argocd_find_recent_deployments",
    "argocd_analyze_application",
    "knowledge_upsert",
    "integration_guide",
    "investigation_list",
    "investigation_get",
    "investigation_continue",
    "investigation_recheck",
    "logs_list_sources",
    "logs_query",
}

# Write tools legitimately set readOnlyHint=False; everything else must be read-only.
WRITE_TOOL_NAMES = {"knowledge_upsert", "investigation_continue", "investigation_recheck"}

REQUIRED_BOOLEAN_ANNOTATIONS = {
    "readOnlyHint",
    "openWorldHint",
    "destructiveHint",
}

REQUIRED_SUBMISSION_JUSTIFICATIONS = {
    "read_only_justification",
    "open_world_justification",
    "destructive_justification",
}

EXPECTED_CAPABILITY_CATEGORY_TOTALS = {
    "kubernetes": 10,
    "argocd": 7,
    "grafana_prometheus": 6,
    "slack_incidents": 5,
    "knowledge": 5,
    "investigations": 4,
    "logs": 2,
}


def _load_submission_tools() -> dict:
    submission_path = Path(__file__).resolve().parents[1] / "apps/chatgpt/submission.json"
    payload = json.loads(submission_path.read_text())
    return payload["tools"]


async def _call_status(tool_manager) -> dict:
    set_current_auth_context(
        {
            "authenticated": True,
            "auth_method": "oauth",
            "bearer_token": "token",
            "client_id": "oauth-client",
            "workspace_id": "ws_123",
            "workspace_role": "owner",
            "user_id": "user_123",
        }
    )
    try:
        return _payload(await tool_manager.call_tool("incidentflow_status", {}))
    finally:
        clear_current_auth_context()


def _payload(result: object) -> dict:
    data = result if isinstance(result, dict) else json.loads(result)
    # Unwrap the canonical response envelope to the tool-specific data payload.
    if isinstance(data, dict) and "schema_id" in data and "data" in data:
        return data["data"]
    return data


def test_all_registry_tools_have_submission_metadata() -> None:
    specs = get_tool_specs()

    assert {spec.name for spec in specs} == EXPECTED_TOOL_NAMES

    for spec in specs:
        assert spec.title.strip(), f"{spec.name} is missing a title"
        assert spec.description.strip(), f"{spec.name} is missing a description"
        assert spec.input_schema.get("type") == "object", f"{spec.name} is missing inputSchema"

        for annotation_name in REQUIRED_BOOLEAN_ANNOTATIONS:
            value = spec.annotations.get(annotation_name)
            assert isinstance(value, bool), f"{spec.name} {annotation_name} must be a boolean"

        if spec.name not in WRITE_TOOL_NAMES:
            assert spec.annotations["readOnlyHint"] is True, f"{spec.name} should be read-only"
        assert spec.annotations["openWorldHint"] is False
        assert spec.annotations["destructiveHint"] is False


def test_chatgpt_app_submission_tools_match_registry() -> None:
    specs = {spec.name: spec for spec in get_tool_specs()}
    submission_tools = _load_submission_tools()

    assert set(submission_tools) == EXPECTED_TOOL_NAMES
    assert set(submission_tools) == set(specs)

    for name, submission_tool in submission_tools.items():
        annotations = submission_tool["annotations"]
        for annotation_name in REQUIRED_BOOLEAN_ANNOTATIONS:
            assert annotations[annotation_name] == specs[name].annotations[annotation_name]

        justifications = submission_tool["justifications"]
        for justification_name in REQUIRED_SUBMISSION_JUSTIFICATIONS:
            assert justifications[justification_name].strip(), (
                f"{name} is missing {justification_name}"
            )


def test_capability_categories_reference_only_registry_tools() -> None:
    specs = {spec.name for spec in get_tool_specs()}
    meta_tools = {
        "incidentflow_capabilities",
        "mcp_version",
        "incidentflow_auth_status",
        "incidentflow_integrations_status",
    }
    operational_specs = specs - meta_tools
    categorized = {name for _, _, names in _CAPABILITY_CATEGORIES for name in names}

    assert categorized <= operational_specs


@pytest.mark.asyncio
async def test_fastmcp_tools_publish_submission_metadata() -> None:
    mcp = create_mcp_server()
    tools = await mcp.list_tools()

    assert {tool.name for tool in tools} == EXPECTED_TOOL_NAMES

    for tool in tools:
        assert tool.title and tool.title.strip(), f"{tool.name} is missing a title"
        assert tool.description and tool.description.strip(), (
            f"{tool.name} is missing a description"
        )
        assert tool.inputSchema.get("type") == "object", f"{tool.name} is missing inputSchema"
        assert tool.annotations is not None, f"{tool.name} is missing annotations"

        for annotation_name in REQUIRED_BOOLEAN_ANNOTATIONS:
            value = getattr(tool.annotations, annotation_name)
            assert isinstance(value, bool), f"{tool.name} {annotation_name} must be a boolean"

        if tool.name not in WRITE_TOOL_NAMES:
            assert tool.annotations.readOnlyHint is True, f"{tool.name} should be read-only"
        assert tool.annotations.openWorldHint is False
        assert tool.annotations.destructiveHint is False


@pytest.mark.asyncio
async def test_incidentflow_capabilities_returns_canonical_inventory() -> None:
    mcp = create_mcp_server()
    tool_manager = mcp._tool_manager
    result = await tool_manager.call_tool("incidentflow_capabilities", {})
    payload = _payload(result)

    operational_names = EXPECTED_TOOL_NAMES - {
        "incidentflow_capabilities",
        "incidentflow_status",
        "incidentflow_integrations_status",
    }
    assert payload["total"] == 39
    assert payload["total"] == len(operational_names)
    assert payload["read_only"] == 36
    assert payload["write_memory_only"] == 1
    assert payload["incidentflow_write"] == 3
    assert "canonical" in payload["summary"]
    assert "authoritative runtime tool list" in payload["summary"]
    assert any("cached docs" in note for note in payload["notes"])

    categories = {category["id"]: category for category in payload["categories"]}
    assert set(categories) == set(EXPECTED_CAPABILITY_CATEGORY_TOTALS)
    for category_id, expected_total in EXPECTED_CAPABILITY_CATEGORY_TOTALS.items():
        assert categories[category_id]["total"] == expected_total

    returned_names = {
        tool["canonical_name"] for category in payload["categories"] for tool in category["tools"]
    }
    assert returned_names == operational_names
    assert "incidentflow_capabilities" not in returned_names
    assert "incidentflow_status" not in returned_names
    assert "incidentflow_integrations_status" not in returned_names

    knowledge_tools = categories["knowledge"]["tools"]
    write_tools = [tool for tool in knowledge_tools if tool.get("write_memory_only")]
    assert [tool["canonical_name"] for tool in write_tools] == ["knowledge_upsert"]
    assert write_tools[0]["read_only"] is False
    assert all("description" not in tool for tool in knowledge_tools)

    assert [tool["canonical_name"] for tool in categories["logs"]["tools"]] == [
        "logs_list_sources",
        "logs_query",
    ]

    full_result = await tool_manager.call_tool(
        "incidentflow_capabilities", {"response_mode": "full", "category": "knowledge"}
    )
    full_payload = _payload(full_result)
    assert [category["id"] for category in full_payload["categories"]] == ["knowledge"]
    assert "description" in full_payload["categories"][0]["tools"][0]
    assert "input_schema_id" in full_payload["categories"][0]["tools"][0]


@pytest.mark.asyncio
async def test_incidentflow_capabilities_compact_is_compact() -> None:
    """Audit: compact returned ~23 KB; it must stay a small inventory."""
    import json

    tool_manager = create_mcp_server()._tool_manager
    compact = _payload(await tool_manager.call_tool("incidentflow_capabilities", {}))
    full = _payload(
        await tool_manager.call_tool("incidentflow_capabilities", {"response_mode": "full"})
    )
    compact_bytes = len(json.dumps(compact, separators=(",", ":")))
    full_bytes = len(json.dumps(full, separators=(",", ":")))

    assert compact_bytes < 8_000, compact_bytes
    assert compact_bytes * 3 < full_bytes
    tool = compact["categories"][0]["tools"][0]
    assert "input_schema_id" not in tool and "description" not in tool
    assert compact["schema_ids"]["output"] == "incidentflow.{tool}.response"
    assert {t["canonical_name"] for c in compact["categories"] for t in c["tools"]} == {
        t["canonical_name"] for c in full["categories"] for t in c["tools"]
    }


def test_knowledge_tool_schemas_do_not_expose_workspace_id() -> None:
    for spec in get_tool_specs():
        if not spec.name.endswith("knowledge_search") and spec.name not in {
            "knowledge_get",
            "knowledge_upsert",
        }:
            continue
        assert "workspace_id" not in spec.input_schema.get("properties", {})


def test_knowledge_tools_are_the_unified_contract() -> None:
    specs = {spec.name: spec for spec in get_tool_specs()}

    private_search = specs["private_knowledge_search"]
    public_search = specs["public_knowledge_search"]

    assert "workspace_id" not in private_search.input_schema.get("properties", {})
    assert "workspace_id" not in public_search.input_schema.get("properties", {})
    assert "document_type" in private_search.input_schema["properties"]
    assert "document_type" in public_search.input_schema["properties"]
    assert "rca" in private_search.input_schema["properties"]["document_type"]["enum"]
    assert "api_reference" in public_search.input_schema["properties"]["document_type"]["enum"]
    assert "memory_find_knowledge" not in specs
    assert "memory_find_rca" not in specs
    assert "incidentflow_knowledge_search" not in specs
    assert "incidentflow_docs_search" not in specs


@pytest.mark.asyncio
async def test_incidentflow_status_returns_build_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "incidentflow_mcp.config.settings._settings",
        Settings(
            _env_file=None,
            incidentflow_pat="test-secret-token",
            environment="production",
            mcp_build_service="incidentflow-mcp",
            mcp_build_version="dev-v1.0.0",
            mcp_build_tag="dev-v1.0.0",
            mcp_build_commit="8b2e7f1",
            mcp_build_built_at="2026-07-13T12:40:18Z",
            mcp_build_environment="dev",
            mcp_image_ref="ghcr.io/incidentflow-io/incidentflow-mcp:dev-v1.0.0",
            mcp_image_digest="sha256:abc123",
            mcp_image_signed=True,
            mcp_image_signature_verified=True,
            mcp_image_signature_issuer="https://token.actions.githubusercontent.com",
            mcp_image_signature_identity=(
                "https://github.com/IncidentFlow-io/IncidentFlow/.github/workflows/"
                "docker-build-push.yml@refs/tags/incidentflow-mcp/dev-v1.0.0"
            ),
            redis_url="redis://test-only",
        ),
    )
    mcp = create_mcp_server()
    tool_manager = mcp._tool_manager
    payload = (await _call_status(tool_manager))["server"]

    assert payload["service"] == "incidentflow-mcp"
    assert payload["service_version"] == "1.0.0"
    assert payload["current_api_version"] == "v1"
    assert payload["contract_version"] == "1.0"
    assert payload["supported_api_versions"] == ["v1"]
    assert payload["supported_schema_versions"] == ["1.0"]
    assert payload["deprecated_api_versions"] == []
    assert payload["tag"] == "dev-v1.0.0"
    assert payload["commit"] == "8b2e7f1"
    assert payload["built_at"] == "2026-07-13T12:40:18Z"
    assert payload["environment"] == "production"
    assert payload["build_environment"] == "dev"
    assert payload["build_environment_mismatch"] is True
    assert payload["tools"] == {
        "registered": len(EXPECTED_TOOL_NAMES),
        "operational": 39,
        "meta": 3,
    }
    assert payload["image"] == {
        "ref": "ghcr.io/incidentflow-io/incidentflow-mcp:dev-v1.0.0",
        "digest": "sha256:abc123",
        "signed": True,
        "signature_verified": True,
        "signature_issuer": "https://token.actions.githubusercontent.com",
        "signature_identity": (
            "https://github.com/IncidentFlow-io/IncidentFlow/.github/workflows/"
            "docker-build-push.yml@refs/tags/incidentflow-mcp/dev-v1.0.0"
        ),
    }


@pytest.mark.asyncio
async def test_incidentflow_status_normalizes_prod_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "incidentflow_mcp.config.settings._settings",
        Settings(
            _env_file=None,
            incidentflow_pat="test-secret-token",
            environment="production",
            mcp_build_version="v1.0.0",
            mcp_build_tag="v1.0.0",
            redis_url="redis://test-only",
        ),
    )
    mcp = create_mcp_server()
    tool_manager = mcp._tool_manager
    payload = (await _call_status(tool_manager))["server"]

    assert payload["service_version"] == "1.0.0"
    # Canonical lane is production (not the old "prod"), matching GET /version.
    assert payload["environment"] == "production"


@pytest.mark.asyncio
async def test_submission_risky_tool_inputs_are_structured() -> None:
    mcp = create_mcp_server()
    tools = {tool.name: tool for tool in await mcp.list_tools()}

    correlate_schema = tools["correlate_alerts"].inputSchema
    alerts_field = correlate_schema["properties"]["alerts"]
    alerts_types = alerts_field.get("anyOf", [alerts_field])
    array_type = next((t for t in alerts_types if t.get("type") == "array"), None)
    assert array_type is not None, "alerts field must have an array type variant"
    assert array_type["items"]["$ref"] == "#/$defs/Alert"

    thread_schema = tools["slack_alert_thread"].inputSchema
    alert_context = thread_schema["properties"]["alert_context"]["anyOf"][0]
    assert alert_context["$ref"] == "#/$defs/IncidentThreadAlertContext"

    pods_schema = tools["k8s_list_pods"].inputSchema
    assert "namespace" in pods_schema["properties"]
    assert tools["k8s_list_pods"].outputSchema["type"] == "object"

    pod_schema = tools["k8s_inspect_pod"].inputSchema
    assert pod_schema["properties"]["detail"]["enum"] == ["status", "describe", "debug"]
    assert pod_schema["properties"]["detail"]["default"] == "describe"
    assert pod_schema["properties"]["tail_lines"]["maximum"] == 500
    assert pod_schema["properties"]["include_details"]["default"] is False
    assert pod_schema["properties"]["include_memory_context"]["default"] is False
    assert pod_schema["additionalProperties"] is False
    assert tools["k8s_inspect_pod"].outputSchema["type"] == "object"

    deployments_schema = tools["k8s_list_deployments"].inputSchema
    assert deployments_schema["properties"]["limit"]["maximum"] == 200
    assert tools["k8s_list_deployments"].outputSchema["type"] == "object"

    services_schema = tools["k8s_list_services"].inputSchema
    assert services_schema["properties"]["limit"]["maximum"] == 200
    assert tools["k8s_list_services"].outputSchema["type"] == "object"

    logs_schema = tools["k8s_get_pod_logs"].inputSchema
    assert "namespace" in logs_schema["required"]
    assert "pod" in logs_schema["required"]
    assert logs_schema["properties"]["tail_lines"]["maximum"] == 1000
    assert logs_schema["additionalProperties"] is False
    assert tools["k8s_get_pod_logs"].outputSchema["type"] == "object"

    assert pods_schema["properties"]["only_unhealthy"]["default"] is False

    analyze_schema = tools["k8s_workload"].inputSchema
    assert analyze_schema["properties"]["detail"]["enum"] == ["rollout", "analyze"]
    assert analyze_schema["properties"]["tail_lines"]["maximum"] == 1000
    assert analyze_schema["properties"]["include_memory_context"]["default"] is True
    assert analyze_schema["properties"]["include_raw_logs"]["default"] is False
    exclude_loggers_field = analyze_schema["properties"]["exclude_loggers"]
    exclude_loggers_variants = exclude_loggers_field.get("anyOf", [exclude_loggers_field])
    exclude_loggers_array = next(
        variant for variant in exclude_loggers_variants if variant.get("type") == "array"
    )
    assert exclude_loggers_array["items"]["type"] == "string"
    assert tools["k8s_workload"].outputSchema["type"] == "object"

    workload_schema = tools["k8s_workload"].inputSchema
    assert workload_schema["properties"]["workload"]["type"] == "string"
    assert workload_schema["properties"]["namespace"]["type"] == "string"
    assert workload_schema["required"] == ["workload", "namespace"]


def test_registry_k8s_schemas_reject_unknown_arguments() -> None:
    specs = {spec.name: spec for spec in get_tool_specs()}

    assert specs["k8s_inspect_pod"].input_schema["additionalProperties"] is False
    assert specs["k8s_get_pod_logs"].input_schema["additionalProperties"] is False
    assert specs["k8s_get_pod_logs"].input_schema["properties"]["level"]["enum"] == [
        "trace",
        "debug",
        "info",
        "warn",
        "warning",
        "error",
        "critical",
        "fatal",
    ]


@pytest.mark.asyncio
async def test_grafana_panel_view_publishes_apps_sdk_metadata() -> None:
    mcp = create_mcp_server()
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    panel_tool = tools["grafana_get_panel_view"]

    assert panel_tool.meta["openai/outputTemplate"] == "ui://incidentflow/grafana-panel.html"
    assert panel_tool.meta["ui"]["resourceUri"] == "ui://incidentflow/grafana-panel.html"


@pytest.mark.asyncio
async def test_grafana_panel_view_description_guides_chart_requests() -> None:
    mcp = create_mcp_server()
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    description = tools["grafana_get_panel_view"].description or ""

    # Chart-in-chat intents must route here, including without known ids.
    for phrase in ("graph", "chart", "Grafana UI", "inside the chat"):
        assert phrase in description
    # Discovery workflow, in order, when dashboard_uid / panel_id are unknown.
    list_pos = description.index("grafana_list_dashboards")
    get_pos = description.index("grafana_get_dashboard")
    assert list_pos < get_pos
    # Real limits enforced by platform-api.
    assert "allow-listed" in description
    assert "one panel per call" in description
    assert "several calls" in description
    assert "whole dashboard cannot be rendered" in description

    params = tools["grafana_get_panel_view"].inputSchema["properties"]
    assert "grafana_list_dashboards" in params["dashboard_uid"]["description"]
    assert "grafana_get_dashboard" in params["panel_id"]["description"]
    assert tools["grafana_get_panel_view"].inputSchema["required"] == [
        "dashboard_uid",
        "panel_id",
    ]


def test_similar_tool_descriptions_point_to_each_other() -> None:
    specs = {spec.name: spec.description for spec in get_tool_specs()}
    pairs = [
        ("k8s_inspect_pod", ["k8s_workload"]),
        ("k8s_workload", ["k8s_inspect_pod"]),
        ("k8s_get_pod_logs", ["logs_query", "logs_list_sources"]),
        ("logs_query", ["k8s_get_pod_logs", "logs_list_sources"]),
        ("investigation_continue", ["investigation_recheck"]),
        ("investigation_recheck", ["investigation_continue"]),
    ]
    for name, references in pairs:
        for reference in references:
            assert reference in specs[name], f"{name} should mention {reference}"
    assert "first" in specs["logs_list_sources"].lower()


def test_kubernetes_safety_note_is_short_and_positive() -> None:
    from incidentflow_mcp.tools.registry import _K8S_READ_ONLY_JUSTIFICATION

    assert len(_K8S_READ_ONLY_JUSTIFICATION) <= 100
    assert "read-only" in _K8S_READ_ONLY_JUSTIFICATION.lower()
    for word in ("exec", "escalate", "delete"):
        assert word not in _K8S_READ_ONLY_JUSTIFICATION


def test_side_effect_metadata_matches_actual_behavior() -> None:
    """MCP-010: persistent IncidentFlow writes are never advertised as read-only."""
    from incidentflow_mcp.auth.scopes import write_tool_names
    from incidentflow_mcp.tools.registry import side_effect_profile

    specs = {spec.name: spec for spec in get_tool_specs()}
    writers = {
        name
        for name, spec in specs.items()
        if side_effect_profile(spec)["side_effects"] == "incidentflow_write"
    }
    assert writers == WRITE_TOOL_NAMES
    for name, spec in specs.items():
        profile = side_effect_profile(spec)
        assert profile["mutates_customer_infrastructure"] is False
        assert profile["side_effects"] not in {
            "external_infrastructure_mutation",
            "external_side_effect",
        }
        # A writer is never readOnlyHint=true, so it always needs mcp:tools:write.
        assert (spec.annotations["readOnlyHint"] is False) == (name in writers)
    assert write_tool_names() == frozenset(WRITE_TOOL_NAMES)
    for name in ("investigation_continue", "investigation_recheck"):
        assert specs[name].annotations["idempotentHint"] is False
        assert "Side effects:" in specs[name].description
    assert side_effect_profile(specs["knowledge_upsert"])["conditional_write"] is True
