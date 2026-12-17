"""Guard: every operational tool has a per-tool data schema (no silent fallback).

Fails when a new tool is added without registering an output model, or when a
tool's strictness regresses. This is the coverage gate the review asked for so
generic-fallback schemas can never hide missing contracts.
"""

from __future__ import annotations

import jsonschema

from incidentflow_mcp.tools.contracts import (
    all_schema_ids,
    build_output_schema,
    get_schema,
    schema_mode,
)
from incidentflow_mcp.tools.output_models import TOOL_OUTPUT_MODELS
from incidentflow_mcp.tools.registry import get_tool_specs

_ENVELOPE_KEYS = {
    "api_version",
    "schema_version",
    "schema_id",
    "status",
    "request_id",
    "data",
    "error",
    "meta",
}

# Meta tools are excluded from operational coverage accounting.
_META_TOOLS = {
    "incidentflow_capabilities",
    "incidentflow_status",
    "incidentflow_integrations_status",
}

# Operational tools whose data schema is intentionally strict (extra="forbid").
# Adding/removing a tool here is a deliberate contract decision, not an accident.
EXPECTED_STRICT_TOOLS = {
    "analyze_dashboard_health",
    "argocd_analyze_application",
    "argocd_connection_health",
    "argocd_find_recent_deployments",
    "argocd_get_application",
    "argocd_get_application_resources",
    "argocd_get_application_diff",
    "argocd_list_applications",
    "correlate_alerts",
    "external_status_check",
    "grafana_connection_health",
    "grafana_get_dashboard",
    "grafana_get_panel_view",
    "grafana_list_dashboards",
    "grafana_metrics_query",
    "incident_summary",
    "integration_guide",
    "investigation_continue",
    "investigation_get",
    "investigation_list",
    "investigation_recheck",
    "k8s_connection_health",
    "k8s_get_pod_logs",
    "k8s_inspect_pod",
    "k8s_list_deployments",
    "k8s_list_events",
    "k8s_list_namespaces",
    "k8s_list_pods",
    "k8s_list_services",
    "k8s_overview",
    "k8s_workload",
    "knowledge_get",
    "knowledge_upsert",
    "logs_list_sources",
    "logs_query",
    "private_knowledge_search",
    "public_knowledge_search",
    "slack_alert_thread",
    "slack_alerts_list",
}


def _operational_tools() -> set[str]:
    return {spec.name for spec in get_tool_specs()} - _META_TOOLS


def test_every_operational_tool_has_a_registered_model() -> None:
    """100% coverage: no operational tool may rely on the generic fallback."""
    missing = _operational_tools() - set(TOOL_OUTPUT_MODELS)
    assert not missing, f"Operational tools without a registered output model: {sorted(missing)}"


def test_every_meta_tool_has_a_registered_model() -> None:
    missing = _META_TOOLS - set(TOOL_OUTPUT_MODELS)
    assert not missing, f"Meta tools without a registered output model: {sorted(missing)}"


def test_registry_has_no_unknown_tools() -> None:
    known = {spec.name for spec in get_tool_specs()}
    unknown = set(TOOL_OUTPUT_MODELS) - known
    assert not unknown, f"Registry references tools not in the tool registry: {sorted(unknown)}"


def test_strict_tool_set_is_locked() -> None:
    """Catch both strict→permissive regressions and unannounced new strict tools."""
    strict = {name for name in _operational_tools() if schema_mode(name) == "strict"}
    assert strict == EXPECTED_STRICT_TOOLS, (
        f"Strict operational tools changed. expected={sorted(EXPECTED_STRICT_TOOLS)} "
        f"actual={sorted(strict)}"
    )


def test_every_tool_output_schema_is_valid_and_enveloped() -> None:
    """Every published output schema is Draft 2020-12 valid and requires the 8 keys."""
    for name in TOOL_OUTPUT_MODELS:
        schema = build_output_schema(name)
        jsonschema.Draft202012Validator.check_schema(schema)
        required = set(schema.get("required", []))
        assert _ENVELOPE_KEYS.issubset(required), (
            f"{name}: missing {sorted(_ENVELOPE_KEYS - required)}"
        )
        assert (
            schema["properties"]["schema_id"]["const"]
            == f"incidentflow.{name.replace('_', '-')}.response"
        )


def test_schema_catalog_resolves_every_id() -> None:
    for sid in all_schema_ids():
        assert get_schema(sid) is not None, f"catalog id has no schema: {sid}"


def test_every_tool_is_strict() -> None:
    """Audit item 2: 100% strict data schemas, meta tools included."""
    permissive = sorted(name for name in TOOL_OUTPUT_MODELS if schema_mode(name) != "strict")
    assert not permissive, f"Permissive data schemas left: {permissive}"
