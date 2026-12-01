"""Registration and payload builders for IncidentFlow MCP meta tools."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from incidentflow_mcp import integration_health
from incidentflow_mcp.auth.context import get_current_auth_context
from incidentflow_mcp.auth.principal import IncidentFlowPrincipal
from incidentflow_mcp.config import Settings
from incidentflow_mcp.integrations import IntegrationStatusService, integration_actions
from incidentflow_mcp.mcp.context import ToolRegistrationContext
from incidentflow_mcp.mcp.input_types import ResponseMode
from incidentflow_mcp.tools.categories import CAPABILITY_CATEGORIES, META_TOOL_NAMES
from incidentflow_mcp.tools.contracts import (
    API_VERSION,
    CONTRACT_VERSION,
    DEPRECATED_API_VERSIONS,
    ERROR_SCHEMA_ID,
    SCHEMA_VERSION,
    SUPPORTED_API_VERSIONS,
    SUPPORTED_SCHEMA_VERSIONS,
    capability_schema_metadata,
)
from incidentflow_mcp.tools.output_models import schema_mode_for
from incidentflow_mcp.tools.registry import get_tool_specs, side_effect_profile
from incidentflow_mcp.version import resolve_service_version

_CAPABILITIES_TOOL_NAME = "incidentflow_capabilities"
_STATUS_TOOL_NAME = "incidentflow_status"
_INTEGRATIONS_STATUS_TOOL_NAME = "incidentflow_integrations_status"
_META_TOOL_NAMES = set(META_TOOL_NAMES)
_SERVER_DESCRIPTION = "HTTP-based MCP server for IncidentFlow AI-powered incident management."
_CAPABILITY_CATEGORIES = CAPABILITY_CATEGORIES


def _checked_at() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _capability_tool_entry(spec: Any, *, response_mode: str) -> dict[str, Any]:
    read_only = bool(spec.annotations.get("readOnlyHint"))
    if response_mode != "full":
        return _compact_capability_tool_entry(spec, read_only=read_only)
    entry = {
        "canonical_name": spec.name,
        "title": spec.title,
        "required_integration": getattr(spec, "required_integration", None),
        "supports_shared_dev_fallback": bool(getattr(spec, "supports_shared_dev_fallback", False)),
        "read_only": read_only,
        "write_memory_only": spec.name == "knowledge_upsert",
        # What the tool changes (MCP-010); annotations are hints, not authorization.
        **side_effect_profile(spec),
        # Whether this tool's data schema forbids unknown fields (req #13).
        "schema_mode": schema_mode_for(spec.name),
        # Per-tool schema metadata (req #8): input/output/error schema ids + versions.
        **capability_schema_metadata(spec.name),
    }
    entry["description"] = spec.description
    entry["annotations"] = {
        "readOnlyHint": read_only,
        "openWorldHint": bool(spec.annotations.get("openWorldHint")),
        "destructiveHint": bool(spec.annotations.get("destructiveHint")),
        "idempotentHint": bool(spec.annotations.get("idempotentHint")),
    }
    return entry


def _compact_capability_tool_entry(spec: Any, *, read_only: bool) -> dict[str, Any]:
    """Only what a client needs to pick a tool; flags appear only when they are true.

    Schema ids follow one pattern (see the payload's ``schema_ids``), so they are
    not repeated per tool; ``response_mode=full`` returns every field.
    """

    profile = side_effect_profile(spec)
    entry: dict[str, Any] = {
        "canonical_name": spec.name,
        "title": spec.title,
        "read_only": read_only,
        "side_effects": profile["side_effects"],
        "schema_mode": schema_mode_for(spec.name),
    }
    integration = getattr(spec, "required_integration", None)
    if integration:
        entry["required_integration"] = integration
    if spec.name == "knowledge_upsert":
        entry["write_memory_only"] = True
    for flag in ("conditional_write", "mutates_customer_infrastructure"):
        if profile.get(flag):
            entry[flag] = True
    if getattr(spec, "supports_shared_dev_fallback", False):
        entry["supports_shared_dev_fallback"] = True
    return entry


_HOISTABLE_TOOL_FIELDS = ("required_integration", "side_effects", "supports_shared_dev_fallback")


def _hoist_shared_tool_fields(category: dict[str, Any]) -> None:
    """Move a field every tool in the category shares onto the category (compact only)."""

    tools = category.get("tools") or []
    if not tools:
        return
    for field in _HOISTABLE_TOOL_FIELDS:
        values = {_json_key(tool.get(field)) for tool in tools}
        if len(values) == 1 and field in tools[0]:
            category[field] = tools[0][field]
            for tool in tools:
                tool.pop(field, None)


def _json_key(value: Any) -> str:
    return repr(value)


def registered_tool_metric_rows() -> tuple[tuple[str, str, bool], ...]:
    """Return tool/category/read-only rows for mcp_registered_tools."""
    category_by_name = {
        name: category_id for category_id, _, names in _CAPABILITY_CATEGORIES for name in names
    }
    rows: list[tuple[str, str, bool]] = []
    for spec in sorted(get_tool_specs(), key=lambda item: item.name):
        if spec.name in _META_TOOL_NAMES:
            category = "meta"
        else:
            category = category_by_name.get(spec.name, "uncategorized")
        rows.append((spec.name, category, bool(spec.annotations.get("readOnlyHint"))))
    return tuple(rows)


def _incidentflow_capabilities_payload(
    *, response_mode: str = "compact", category: str | None = None
) -> dict[str, Any]:
    resolved_response_mode = response_mode if response_mode in {"compact", "full"} else "compact"
    specs_by_name = {spec.name: spec for spec in get_tool_specs()}
    operational_specs = {
        name: spec for name, spec in specs_by_name.items() if name not in _META_TOOL_NAMES
    }
    categorized_names = {name for _, _, names in _CAPABILITY_CATEGORIES for name in names}
    unknown_tools = sorted(categorized_names - set(operational_specs))
    if unknown_tools:
        raise RuntimeError(f"Capability categories reference unknown tools: {unknown_tools}")

    categories = []
    emitted_categorized_names: set[str] = set()
    for category_id, label, names in _CAPABILITY_CATEGORIES:
        if category and category != category_id:
            emitted_categorized_names.update(names)
            continue
        tools = [
            _capability_tool_entry(operational_specs[name], response_mode=resolved_response_mode)
            for name in names
        ]
        emitted_categorized_names.update(names)
        categories.append(
            {
                "id": category_id,
                "label": label,
                "total": len(tools),
                "tools": tools,
            }
        )

    uncategorized = sorted(set(operational_specs) - emitted_categorized_names)
    if uncategorized and category in (None, "uncategorized"):
        categories.append(
            {
                "id": "uncategorized",
                "label": "Uncategorized",
                "total": len(uncategorized),
                "tools": [
                    _capability_tool_entry(
                        operational_specs[name], response_mode=resolved_response_mode
                    )
                    for name in uncategorized
                ],
            }
        )

    read_only_count = sum(
        1 for spec in operational_specs.values() if spec.annotations.get("readOnlyHint") is True
    )
    write_memory_only_count = sum(1 for name in operational_specs if name == "knowledge_upsert")
    incidentflow_write_count = sum(
        1
        for spec in operational_specs.values()
        if side_effect_profile(spec)["side_effects"] == "incidentflow_write"
    )
    total_operational = len(operational_specs)
    strict_count = sum(1 for name in operational_specs if schema_mode_for(name) == "strict")
    permissive_count = total_operational - strict_count
    contract_coverage = {
        "total_operational_tools": total_operational,
        "strict_schema_tools": strict_count,
        "permissive_schema_tools": permissive_count,
        "coverage_percent": (
            round(100.0 * strict_count / total_operational, 1) if total_operational else 0.0
        ),
    }
    payload: dict[str, Any] = {
        "name": "incidentflow",
        "source": "incidentflow-mcp",
        "contract_coverage": contract_coverage,
        "summary": (
            "This inventory is canonical for this IncidentFlow MCP server. Use these "
            "canonical_name values and categories as the authoritative runtime tool list."
        ),
        "total": len(operational_specs),
        "read_only": read_only_count,
        "write_memory_only": write_memory_only_count,
        "incidentflow_write": incidentflow_write_count,
        "response_mode": resolved_response_mode,
        "category_filter": category,
        "categories": categories,
        "notes": [
            "This inventory is generated from the MCP tool registry.",
            (
                "Use this inventory instead of cached docs, stale submission metadata, "
                "or search-ranked discovery when a complete tool list is needed."
            ),
            "IncidentFlow meta-tools are excluded from total and categories.",
        ],
        "checked_at": _checked_at(),
    }
    if resolved_response_mode != "full":
        # One schema-id pattern instead of five ids per tool; `{tool}` is the
        # canonical_name with "_" replaced by "-".
        payload["schema_ids"] = {
            "api_version": API_VERSION,
            "schema_version": SCHEMA_VERSION,
            "input": "incidentflow.{tool}.request",
            "output": "incidentflow.{tool}.response",
            "error": ERROR_SCHEMA_ID,
        }
        payload["notes"] = [
            "Canonical inventory from the MCP registry; prefer it over cached docs. "
            "Meta-tools are excluded. Category-level fields apply to every tool in it. "
            "response_mode=full adds descriptions, annotations and per-tool schema ids."
        ]
        for category_payload in categories:
            _hoist_shared_tool_fields(category_payload)
    return payload


def _mcp_version_payload(settings: Settings) -> dict[str, Any]:
    specs = get_tool_specs()
    meta_count = sum(1 for spec in specs if spec.name in _META_TOOL_NAMES)
    tag = (settings.mcp_build_tag or "").strip() or None
    # Single source of truth shared with GET /version and GET /healthz so the
    # reported lane can never disagree across HTTP and MCP (review: dev vs development).
    environment = settings.resolved_environment()
    return {
        "service": settings.mcp_build_service or settings.mcp_server_name,
        # Single source of truth: same value in logs, OTEL resource and image metadata.
        "service_version": resolve_service_version(settings),
        # Named distinctly from the envelope's api_version/schema_version so `data`
        # never duplicates (and cannot drift from) the envelope (review #3, #4).
        "current_api_version": API_VERSION,
        "contract_version": CONTRACT_VERSION,
        "supported_api_versions": list(SUPPORTED_API_VERSIONS),
        "supported_schema_versions": list(SUPPORTED_SCHEMA_VERSIONS),
        "deprecated_api_versions": list(DEPRECATED_API_VERSIONS),
        "environment": environment,
        "build_environment": settings.build_environment(),
        "build_environment_mismatch": settings.build_environment_mismatch(),
        "tag": tag,
        "commit": (settings.mcp_build_commit or "").strip() or None,
        "built_at": (settings.mcp_build_built_at or "").strip() or None,
        "tools": {
            "registered": len(specs),
            "operational": len(specs) - meta_count,
            "meta": meta_count,
        },
        "image": {
            "ref": (settings.mcp_image_ref or "").strip() or None,
            "digest": (settings.mcp_image_digest or "").strip() or None,
            "signed": settings.mcp_image_signed,
            "signature_verified": settings.mcp_image_signature_verified,
            "signature_issuer": (settings.mcp_image_signature_issuer or "").strip() or None,
            "signature_identity": (settings.mcp_image_signature_identity or "").strip() or None,
        },
    }


def _client_payload() -> dict[str, str]:
    auth_context: Mapping[str, object] = get_current_auth_context() or {}
    client_id = str(auth_context.get("client_id") or "").strip()
    client_name = client_id or "MCP client"
    lowered = client_name.lower()
    if "claude" in lowered:
        client_name = "Claude Code"
    elif "codex" in lowered:
        client_name = "Codex"
    elif client_id == "oauth-client":
        client_name = "OAuth MCP client"
    elif _looks_like_secret_identifier(client_id):
        client_name = "OAuth MCP client"
    return {"name": client_name, "type": "mcp"}


def _looks_like_secret_identifier(value: str) -> bool:
    lowered = value.lower().strip()
    if lowered.startswith(("if_oac_", "if_pat_", "sk-", "xoxb-", "xoxp-")):
        return True
    return bool(re.search(r"(access[_-]?token|refresh[_-]?token|api[_-]?key|secret)", lowered))


def _principal_permissions(principal: IncidentFlowPrincipal) -> list[str]:
    permissions = ["workspace.read", "integrations.read"]
    if principal.workspace.role.lower() in {"owner", "admin"}:
        permissions.append("integrations.manage")
    return permissions


async def _incidentflow_auth_status_payload(
    *,
    settings: Settings,
    principal: IncidentFlowPrincipal,
) -> dict[str, Any]:
    statuses = await IntegrationStatusService(settings).get_statuses(principal)
    connected_integrations = [
        name
        for name, status in statuses.items()
        if status.status == "connected" and status.source == "workspace"
    ]
    available_tool_groups = ["platform"]
    available_tool_groups.extend(
        name for name, status in statuses.items() if status.status == "connected"
    )

    return {
        "authenticated": principal.authenticated,
        "authMethod": principal.auth_method,
        "client": _client_payload(),
        "user": {
            "email": principal.user.email,
        },
        "workspace": {
            "id": principal.workspace.id,
            "slug": principal.workspace.slug,
            "name": principal.workspace.name,
            "role": principal.workspace.role,
        },
        "permissions": _principal_permissions(principal),
        "connectedIntegrations": connected_integrations,
        "availableToolGroups": available_tool_groups,
        "environment": principal.runtime.environment,
    }


async def _incidentflow_integrations_status_payload(
    *,
    settings: Settings,
    principal: IncidentFlowPrincipal,
) -> dict[str, Any]:
    statuses = await IntegrationStatusService(settings).get_statuses(principal)
    payload: dict[str, Any] = {}
    workspace_id = str(principal.workspace.id or "")
    for name, status in statuses.items():
        item = status.public_dict()
        # `status` keeps its meaning (configured/connected). `health` says whether
        # the integration actually worked for recent tool calls (MCP-009).
        item["health"] = integration_health.health_for(
            workspace_id, name, configured=status.status != "not_connected"
        )
        if status.status == "not_connected":
            item["actions"] = integration_actions(name, settings)
        payload[name] = item

    kubernetes = statuses["kubernetes"]
    if kubernetes.source == "shared_dev":
        payload["kubernetes"].update(
            {
                "workspaceIntegration": "not_connected",
                "warning": "Using the shared IncidentFlow development Kubernetes agent.",
                "workspaceActions": integration_actions("kubernetes", settings),
                "effectiveConnection": {
                    "type": "shared_dev_agent",
                    "cluster": settings.shared_dev_kubernetes_cluster_name,
                    "environment": principal.runtime.environment,
                },
            }
        )
    return payload


def register_meta_tools(ctx: ToolRegistrationContext) -> None:
    @ctx.mcp.tool(**ctx.metadata("incidentflow_capabilities"))
    async def incidentflow_capabilities(
        response_mode: ResponseMode = "compact",
        category: str | None = None,
    ) -> dict[str, Any]:
        return _incidentflow_capabilities_payload(response_mode=response_mode, category=category)

    @ctx.mcp.tool(**ctx.metadata("incidentflow_status"))
    async def incidentflow_status() -> dict[str, Any]:
        return {
            "server": _mcp_version_payload(ctx.settings),
            "auth": await _incidentflow_auth_status_payload(
                settings=ctx.settings,
                principal=ctx.principal(),
            ),
        }

    @ctx.mcp.tool(**ctx.metadata("incidentflow_integrations_status"))
    async def incidentflow_integrations_status() -> dict[str, Any]:
        return await _incidentflow_integrations_status_payload(
            settings=ctx.settings,
            principal=ctx.principal(),
        )
