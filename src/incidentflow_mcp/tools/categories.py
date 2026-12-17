"""Single source of truth for MCP tool categories.

Both the ``incidentflow_capabilities`` payload and the Prometheus ``category``
label resolve categories from this table, so they cannot drift apart. Category
ids are stable metric label values: renaming one breaks historical queries.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

META_CATEGORY = "meta"
UNCATEGORIZED = "uncategorized"

META_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "incidentflow_capabilities",
        "incidentflow_status",
        "incidentflow_integrations_status",
    }
)

# (category id, human label, canonical tool names) — order is the display order.
CAPABILITY_CATEGORIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "kubernetes",
        "Kubernetes",
        (
            "k8s_connection_health",
            "k8s_overview",
            "k8s_list_namespaces",
            "k8s_list_pods",
            "k8s_inspect_pod",
            "k8s_get_pod_logs",
            "k8s_list_events",
            "k8s_list_deployments",
            "k8s_workload",
            "k8s_list_services",
        ),
    ),
    (
        "argocd",
        "Argo CD",
        (
            "argocd_connection_health",
            "argocd_list_applications",
            "argocd_get_application",
            "argocd_get_application_resources",
            "argocd_get_application_diff",
            "argocd_find_recent_deployments",
            "argocd_analyze_application",
        ),
    ),
    (
        "grafana_prometheus",
        "Grafana / Prometheus",
        (
            "grafana_connection_health",
            "grafana_list_dashboards",
            "grafana_get_dashboard",
            "grafana_metrics_query",
            "analyze_dashboard_health",
            "grafana_get_panel_view",
        ),
    ),
    (
        "slack_incidents",
        "Slack / Incidents",
        (
            "slack_alerts_list",
            "slack_alert_thread",
            "incident_summary",
            "correlate_alerts",
            "external_status_check",
        ),
    ),
    (
        "investigations",
        "Investigations",
        (
            "investigation_list",
            "investigation_get",
            "investigation_continue",
            "investigation_recheck",
        ),
    ),
    (
        "knowledge",
        "Knowledge",
        (
            "integration_guide",
            "public_knowledge_search",
            "private_knowledge_search",
            "knowledge_get",
            "knowledge_upsert",
        ),
    ),
    (
        "logs",
        "Logs",
        (
            "logs_list_sources",
            "logs_query",
        ),
    ),
)

_CATEGORY_BY_TOOL: dict[str, str] = {
    **{name: META_CATEGORY for name in META_TOOL_NAMES},
    **{name: category for category, _, names in CAPABILITY_CATEGORIES for name in names},
}
_WARNED_UNKNOWN: set[str] = set()
_MAX_WARNED_UNKNOWN = 100


def category_for_tool(tool_name: str) -> str:
    """Return the canonical category id, or ``uncategorized`` for an unknown name.

    An unknown name is logged once (bounded) so a registry/metrics drift is
    visible without turning arbitrary client-supplied names into label values.
    """

    category = _CATEGORY_BY_TOOL.get(tool_name)
    if category is not None:
        return category
    if tool_name not in _WARNED_UNKNOWN and len(_WARNED_UNKNOWN) < _MAX_WARNED_UNKNOWN:
        _WARNED_UNKNOWN.add(tool_name)
        logger.warning("tool_category_unknown", extra={"tool_name": tool_name[:64]})
    return UNCATEGORIZED


def categorized_tool_names() -> frozenset[str]:
    return frozenset(_CATEGORY_BY_TOOL)
