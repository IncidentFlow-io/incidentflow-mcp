"""
Single source of truth for all MCP tool metadata.

Both the MCP server (mcp/server.py) and the CLI (cli/main.py) read from this
module so that tool names, descriptions, input schemas, and annotations are
never duplicated.

To add a new tool:
  1. Append a ToolSpec entry to _TOOL_SPECS.
  2. Register the implementation in mcp/server.py using the same name.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from incidentflow_mcp.integrations import IntegrationType


@dataclass
class ToolSpec:
    name: str
    title: str
    description: str
    input_schema: dict[str, Any]
    annotations: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    structured_output: bool | None = None
    required_integration: IntegrationType | None = None
    supports_shared_dev_fallback: bool = False
    expensive: bool = False
    expensive_if: Callable[[dict[str, Any]], bool] | None = None

    def __post_init__(self) -> None:
        if self.required_integration is None:
            if self.name.startswith("k8s_"):
                self.required_integration = "kubernetes"
                self.supports_shared_dev_fallback = True
            elif self.name.startswith("grafana_") or self.name == "analyze_dashboard_health":
                self.required_integration = "grafana"
            elif self.name.startswith("slack_"):
                self.required_integration = "slack"
            elif self.name.startswith("argocd_"):
                self.required_integration = "argocd"


_READ_ONLY_LOCAL_ANNOTATIONS = {
    "readOnlyHint": True,
    "openWorldHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
}


# These justifications are written in positive, capability-free language on purpose.
# Enumerating what a tool "does not do" (exec, shell, escalate privileges, delete, ...)
# reads as a list of dangerous capabilities to content-safety classifiers, which handle
# negation poorly and can raise a read-only tool's risk score. Describe only what the
# tool retrieves and that it is read-only.
_READ_ONLY_LOCAL_JUSTIFICATION = (
    "Read-only tool: it retrieves or computes operational information and returns it as "
    "structured data. It is limited to reading and cannot make any changes."
)

_K8S_READ_ONLY_JUSTIFICATION = (
    "Read-only: reads Kubernetes status and metadata through the IncidentFlow agent."
)

_SLACK_READ_ONLY_JUSTIFICATION = (
    "Read-only tool: it reads Slack alert messages and threads for incident analysis and "
    "returns them as structured data. It is limited to reading and cannot make any changes."
)

_STATUS_READ_ONLY_JUSTIFICATION = (
    "Read-only tool: it reads public provider status information and returns it as "
    "structured data. It is limited to reading and cannot make any changes."
)


def _read_only_annotations() -> dict[str, Any]:
    return dict(_READ_ONLY_LOCAL_ANNOTATIONS)


def build_tool_description(spec: ToolSpec, *, environment: str = "development") -> str:
    if not spec.required_integration:
        return spec.description

    label = {
        "kubernetes": "Kubernetes",
        "grafana": "Grafana",
        "slack": "Slack",
        "argocd": "Argo CD",
    }[spec.required_integration]
    description = (
        f"{spec.description} Requires an active {label} integration in the current workspace."
    )
    if (
        spec.required_integration == "kubernetes"
        and spec.supports_shared_dev_fallback
        and environment in {"dev", "development", "test", "local"}
    ):
        description += (
            " In development environments, a shared sandbox cluster may be used when "
            "explicitly enabled."
        )
    return description


def _k8s_cluster_properties() -> dict[str, Any]:
    return {
        "environment": {
            "type": "string",
            "description": "Optional environment selector, e.g. production, staging, or dev.",
        },
        "cluster_name": {
            "type": "string",
            "description": "Optional cluster name or alias selector.",
        },
        "cluster_id": {
            "type": "string",
            "description": "Internal/debug override. Usually omit this.",
        },
    }


def _timeout_property() -> dict[str, Any]:
    return {"type": "integer", "default": 30, "minimum": 1, "maximum": 60}


def _alert_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "alert_id": {"type": "string", "description": "Stable alert identifier."},
            "name": {"type": "string", "description": "Alert name, for example InstanceDown."},
            "service": {"type": "string", "description": "Affected service name."},
            "severity": {
                "type": "string",
                "enum": ["critical", "high", "medium", "warning", "low", "info"],
            },
            "status": {"type": "string", "enum": ["firing", "resolved", "pending"]},
            "fired_at": {
                "type": "string",
                "format": "date-time",
                "description": "Time the alert fired, as an ISO 8601 timestamp.",
            },
            "labels": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": "Optional alert labels such as env, namespace, pod, or deployment.",
            },
            "slack": {
                "type": "object",
                "description": "Optional Slack message metadata for the alert.",
            },
            "thread": {
                "type": "object",
                "description": "Optional Slack thread metadata for the alert.",
            },
        },
        "required": ["alert_id", "name", "service", "severity", "status", "fired_at"],
    }


def _alert_context_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "alert_name": {
                "type": "string",
                "description": "Alert name from the root Slack alert.",
            },
            "name": {"type": "string", "description": "Alternative alert name field."},
            "summary": {"type": "string", "description": "Short alert or incident summary."},
            "service": {"type": "string", "description": "Affected service name."},
            "severity": {"type": "string", "description": "Alert severity."},
            "status": {"type": "string", "description": "Alert status."},
            "labels": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": "Alert labels copied from Grafana, Alertmanager, or IncidentFlow.",
            },
        },
    }


def _k8s_agent_params_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "namespace": {
                "type": "string",
                "description": "Namespace for namespaced Kubernetes inspection actions.",
            },
            "pod": {"type": "string", "description": "Pod name for get_pod or get_pod_logs."},
            "container": {"type": "string", "description": "Optional container for pod logs."},
            "deployment": {
                "type": "string",
                "description": "Deployment name for get_rollout_status.",
            },
            "tail_lines": {
                "type": "integer",
                "minimum": 1,
                "maximum": 1000,
                "description": "Maximum recent log lines for get_pod_logs.",
            },
        },
    }


def _k8s_schema(
    properties: dict[str, Any] | None = None,
    required: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            **_k8s_cluster_properties(),
            **(properties or {}),
            "timeout_seconds": _timeout_property(),
        },
        "required": required or [],
        "additionalProperties": False,
    }


_TOOL_SPECS: list[ToolSpec] = [
    ToolSpec(
        name="incidentflow_capabilities",
        title="List IncidentFlow Capabilities",
        description=(
            "Returns the canonical IncidentFlow MCP capability inventory from the tool "
            "registry, grouped by operational category with tool names, descriptions, and "
            "safety metadata. Use this for deterministic tool discovery without search "
            f"ranking or result limits. {_READ_ONLY_LOCAL_JUSTIFICATION}"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "response_mode": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "compact",
                    "description": "compact omits long descriptions; full includes full metadata.",
                },
                "category": {
                    "type": "string",
                    "description": (
                        "Optional category id filter, e.g. kubernetes, grafana_prometheus, "
                        "slack_incidents, or knowledge."
                    ),
                },
            },
            "required": [],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="incidentflow_integrations_status",
        title="Show IncidentFlow Integrations Status",
        description=(
            "Show which IncidentFlow integrations are connected for the active workspace "
            "and whether a development fallback is being used. "
            f"{_READ_ONLY_LOCAL_JUSTIFICATION}"
        ),
        input_schema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="integration_guide",
        title="Integration Setup Guide",
        description=(
            "Returns a structured, documentation-backed guide for connecting, configuring, "
            "verifying, upgrading, troubleshooting, or removing an IncidentFlow integration "
            "(Kubernetes, Slack, Grafana, or Argo CD). Pass integration and goal when they "
            "are known, or a free-text question (e.g. 'how do I connect my cluster?') to "
            "route it to the matching guide; installation questions use curated guidance "
            "first. Provides ordered steps, requirements, "
            "verification checks, and doc sources. Read-only: it never accepts, returns, or "
            "stores real secrets — commands are templates and required secrets are listed as "
            "sensitive_inputs to be supplied by the user in the IncidentFlow application."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "integration": {
                    "type": "string",
                    "enum": ["kubernetes", "slack", "grafana", "argocd"],
                    "description": "Which integration the guide is for.",
                },
                "goal": {
                    "type": "string",
                    "enum": [
                        "install",
                        "configure",
                        "verify",
                        "upgrade",
                        "troubleshoot",
                        "uninstall",
                    ],
                    "description": "What the user is trying to do.",
                },
                "question": {
                    "type": "string",
                    "description": (
                        "Free-text integration question, used when integration or goal "
                        "is not yet clear."
                    ),
                },
                "method": {
                    "type": "string",
                    "description": (
                        "Optional installation or connection method. Available values depend "
                        "on the integration (e.g. helm/argocd/terraform/flux/raw_yaml for "
                        "Kubernetes; oauth for Slack; service_account for Grafana; api_token "
                        "for Argo CD)."
                    ),
                },
                "environment": {
                    "type": "string",
                    "description": "Optional environment label such as production or staging.",
                },
                "version": {
                    "type": "string",
                    "description": "Optional product version to scope documentation sources.",
                },
                "problem": {
                    "type": "string",
                    "description": "Optional problem description for troubleshoot goals.",
                    "maxLength": 2000,
                },
                "context": {
                    "type": "object",
                    "description": (
                        "Optional non-secret integration parameters (e.g. cluster_identifier, "
                        "namespace). For Kubernetes verify, set helm_install_completed=true "
                        "only after the user selected Verify or confirmed Helm completed. "
                        "Never include tokens or credentials."
                    ),
                    "additionalProperties": {
                        "type": ["string", "number", "boolean", "null"],
                    },
                },
                "response_mode": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "compact",
                    "description": "full returns more documentation sources.",
                },
            },
            "required": [],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="public_knowledge_search",
        title="Search Public Knowledge",
        description=(
            "Search public IncidentFlow documentation and product knowledge. Use this for "
            "setup, integrations, MCP usage, API references, tool guidance, runbooks, "
            "security docs, and troubleshooting content that is not workspace-private. "
            f"{_READ_ONLY_LOCAL_JUSTIFICATION}"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural language public knowledge query.",
                },
                "document_type": {
                    "type": "string",
                    "enum": [
                        "documentation",
                        "integration_guide",
                        "tool_reference",
                        "runbook",
                        "troubleshooting",
                        "best_practice",
                        "security_documentation",
                        "faq",
                        "api_reference",
                    ],
                    "description": "Optional public document type filter.",
                },
                "integration": {
                    "type": "string",
                    "enum": ["kubernetes", "slack", "grafana", "argocd"],
                    "description": "Restrict results to one integration's documentation.",
                },
                "component": {
                    "type": "string",
                    "description": "Optional component filter, for example k8s-agent.",
                },
                "response_mode": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "compact",
                    "description": "compact returns excerpts only; full includes complete content.",
                },
                "limit": {
                    "type": "integer",
                    "default": 8,
                    "minimum": 1,
                    "maximum": 20,
                },
            },
            "required": ["query"],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="private_knowledge_search",
        title="Search Private Knowledge",
        description=(
            "Search authenticated workspace knowledge and memory, including incidents, RCA, "
            "postmortems, runbooks, service context, deployment notes, and operational "
            "knowledge. Workspace scope is resolved from the authenticated user or the "
            f"configured development workspace. {_READ_ONLY_LOCAL_JUSTIFICATION}"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Natural language private query."},
                "document_type": {
                    "type": "string",
                    "enum": [
                        "incident",
                        "rca",
                        "postmortem",
                        "runbook",
                        "knowledge",
                        "service_context",
                        "deployment_note",
                    ],
                    "description": "Optional workspace document type filter.",
                },
                "service": {"type": "string", "description": "Optional service filter."},
                "environment": {
                    "type": "string",
                    "description": "Optional workspace environment filter.",
                },
                "response_mode": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "compact",
                    "description": "compact returns excerpts only; full includes complete content.",
                },
                "limit": {"type": "integer", "default": 8, "minimum": 1, "maximum": 20},
            },
            "required": ["query"],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="knowledge_get",
        title="Get Knowledge Document",
        description=(
            "Retrieve one private workspace knowledge document deterministically by UI UUID, "
            "database entry id, semantic point id, exact title, or stable document/knowledge "
            f"id. Use this after a search result or browser URL identifies a document. "
            f"{_READ_ONLY_LOCAL_JUSTIFICATION}"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "description": (
                        "UI UUID, entry id, point id, exact title, or stable document id."
                    ),
                },
                "id_type": {
                    "type": "string",
                    "enum": [
                        "auto",
                        "entry_id",
                        "ui_id",
                        "knowledge_id",
                        "document_id",
                        "point_id",
                        "title",
                    ],
                    "default": "auto",
                    "description": "Identifier type. auto tries deterministic exact lookups.",
                },
                "document_type": {
                    "type": "string",
                    "enum": ["incident", "rca", "postmortem", "runbook", "knowledge"],
                    "description": "Optional type hint for stable document ids or title matches.",
                },
                "response_mode": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "full",
                    "description": "compact omits document body; full includes complete content.",
                },
            },
            "required": ["id"],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="incident_summary",
        title="Summarize Incident",
        description=(
            "Reads IncidentFlow incident data and returns a structured summary with title, "
            "severity, status, affected services, event timeline, and remediation "
            f"recommendations. {_READ_ONLY_LOCAL_JUSTIFICATION}"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "incident_id": {
                    "type": "string",
                    "description": (
                        "IncidentFlow incident UUID. Required unless check_id is provided "
                        "to poll an existing async job. Offline demo mode (no platform-api) "
                        "also accepts identifiers like INC-001."
                    ),
                },
                "include_timeline": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include event timeline in the response",
                },
                "include_affected_services": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include impacted service list in the response",
                },
                "execution_mode": {
                    "type": "string",
                    "enum": ["auto", "sync", "async"],
                    "default": "auto",
                    "description": (
                        "Execution strategy. sync runs the read-only correlator inline and "
                        "returns the summary immediately; async dispatches a runner job and "
                        "returns a job_id to poll via check_id; auto picks async when async "
                        "tools are enabled, else sync."
                    ),
                },
                "wait_for_result": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "When polling with check_id: if true (default), polls until the job "
                        "completes; if false, returns the current job status immediately."
                    ),
                },
                "check_id": {
                    "type": "string",
                    "description": (
                        "Existing async job_id to poll. When provided, MCP fetches this job's "
                        "result instead of creating a new summary (incident_id not required)."
                    ),
                },
                "workspace_id": {
                    "type": "string",
                    "description": (
                        "Workspace scope for async orchestration. Optional when the token has "
                        "workspace scope or MCP_DEFAULT_WORKSPACE_ID is configured."
                    ),
                },
            },
            "required": [],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="correlate_alerts",
        title="Correlate Alerts",
        description=(
            "Computes read-only alert correlation from the provided alert payload, grouping "
            "alerts by shared service, label affinity, and time proximity. Returns cluster "
            "assignments, dominant severity, likely root cause, and confidence score without "
            f"modifying any source system. {_READ_ONLY_LOCAL_JUSTIFICATION}"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "alerts": {
                    "type": "array",
                    "items": _alert_schema(),
                    "minItems": 1,
                    "maxItems": 500,
                    "description": (
                        "Alert objects to correlate. Each alert requires alert_id, name, "
                        "service, severity, status, and fired_at."
                    ),
                },
                "alerts_json": {
                    "type": "string",
                    "description": (
                        "Legacy JSON string containing the same array accepted by alerts. "
                        "Prefer alerts for new calls."
                    ),
                },
                "window_minutes": {
                    "type": "integer",
                    "default": 60,
                    "description": "Correlation time window in minutes (1-1440)",
                },
                "min_cluster_size": {
                    "type": "integer",
                    "default": 2,
                    "description": "Minimum number of alerts required to form a cluster",
                },
                "execution_mode": {
                    "type": "string",
                    "enum": ["auto", "sync", "async"],
                    "default": "auto",
                    "description": (
                        "Execution strategy. auto and sync run inline. async is reserved "
                        "for a future dedicated correlation runner."
                    ),
                },
                "workspace_id": {
                    "type": "string",
                    "description": (
                        "Reserved for future async orchestration; ignored for inline correlation."
                    ),
                },
            },
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="external_status_check",
        title="Check External Service Status",
        description=(
            "Checks recent public service status for supported external providers such as "
            "GitHub or AWS and returns current status, incidents, and historical summaries. "
            "Default response_mode=compact returns a chat-safe summary; response_mode=full "
            f"returns the complete provider payload. {_STATUS_READ_ONLY_JUSTIFICATION}"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "providers": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["aws", "github"]},
                    "default": ["aws", "github"],
                    "description": "External status providers to query",
                },
                "days_back": {
                    "type": "integer",
                    "default": 30,
                    "minimum": 1,
                    "maximum": 365,
                    "description": "How many days of incident history to fetch (default: 30)",
                },
                "wait_for_result": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "If true (default), polls until the job completes. If false, returns "
                        "job_id immediately for manual polling."
                    ),
                },
                "execution_mode": {
                    "type": "string",
                    "enum": ["auto", "sync", "async"],
                    "default": "async",
                    "description": "Runner orchestration mode. auto/sync are coerced to async.",
                },
                "workspace_id": {
                    "type": "string",
                    "description": (
                        "Workspace scope for async orchestration. Optional when token has "
                        "workspace scope or MCP_DEFAULT_WORKSPACE_ID is configured."
                    ),
                },
                "job_id": {
                    "type": "string",
                    "description": (
                        "UUID of an existing async job to poll. When provided, MCP polls this "
                        "job and does not create a new one."
                    ),
                },
                "check_id": {
                    "type": "string",
                    "description": (
                        "Deprecated alias for job_id. Use job_id for polling an existing async job."
                    ),
                },
                "response_mode": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "compact",
                    "description": (
                        "compact returns chat-safe summary; full returns raw job result payload."
                    ),
                },
            },
            "required": [],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="slack_alerts_list",
        title="Review Slack Alerts",
        description=(
            "Reads recent alert messages from the workspace's approved Slack alert channels "
            "(all of them unless one is named) and parses Grafana or Alertmanager-style "
            "payloads into structured incident context with status, labels, summaries, "
            "alert start/end times, Slack permalinks, stable fingerprints, and occurrence "
            "counts. Repeated notifications are deduplicated by default; status is taken "
            "from the newest notification, so a resolved alert reads as resolved. "
            f"{_SLACK_READ_ONLY_JUSTIFICATION}"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "channel": {
                    "type": "string",
                    "description": (
                        "Slack channel name (#alerts or alerts) or channel ID. Omit to read "
                        "every alert channel approved for the workspace."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "minimum": 1,
                    "maximum": 200,
                    "description": "Number of recent messages to inspect in each channel read.",
                },
                "include_raw": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include extracted raw Slack text in each parsed alert.",
                },
                "include_threads": {
                    "type": "boolean",
                    "default": False,
                    "description": "Enable Slack thread metadata or full thread enrichment.",
                },
                "thread_mode": {
                    "type": "string",
                    "enum": ["none", "metadata", "full"],
                    "default": "none",
                    "description": (
                        "none returns alert messages only; metadata returns thread "
                        "counts/users; full fetches replies and analysis."
                    ),
                },
                "max_thread_replies": {
                    "type": "integer",
                    "default": 20,
                    "minimum": 0,
                    "maximum": 200,
                    "description": "Maximum thread replies to fetch when thread_mode=full.",
                },
                "include_system_messages": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include Slack channel join/leave and other system messages.",
                },
                "deduplicate": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "Group repeated notifications for the same alert fingerprint and "
                        "return first_seen, last_seen, and occurrences."
                    ),
                },
                "workspace_id": {
                    "type": "string",
                    "description": (
                        "Workspace scope for platform Slack mode. Optional when "
                        "INCIDENTFLOW_WORKSPACE_ID is configured."
                    ),
                },
            },
            "required": [],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="k8s_connection_health",
        title="Check Kubernetes Connection",
        description=(
            "Checks whether the IncidentFlow Kubernetes Agent is online, the cluster is "
            "reachable, and core read-only permissions work. Set include_agent_status for "
            "the agent registry record (version, heartbeat) without dispatching a command, "
            "and include_rbac for the full list of allowed inspection permissions. "
            f"{_K8S_READ_ONLY_JUSTIFICATION}"
        ),
        input_schema=_k8s_schema(
            {
                "include_agent_status": {
                    "type": "boolean",
                    "default": False,
                    "description": "Add the agent registry status under agent.",
                },
                "include_rbac": {
                    "type": "boolean",
                    "default": False,
                    "description": "Add the read-only permission check under rbac.",
                },
            }
        ),
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="k8s_list_namespaces",
        title="List Kubernetes Namespaces",
        description=(
            "Lists namespaces visible to an online IncidentFlow Kubernetes Agent using "
            f"read-only Kubernetes API access. {_K8S_READ_ONLY_JUSTIFICATION}"
        ),
        input_schema=_k8s_schema(),
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="k8s_list_pods",
        title="Show Pod Health Status",
        description=(
            "Returns health and readiness status for running workload pods in a Kubernetes "
            "namespace — name, phase, container readiness, restart count, and age. "
            "Use during incident triage to check whether pods are Running, Pending, or "
            "CrashLooping. Set only_unhealthy=true to return only pods that are not running, "
            "not ready, crash looping, pending, failed, or restarting often, each with its "
            "likely cause and recommended next action; namespace is optional then. "
            f"{_K8S_READ_ONLY_JUSTIFICATION}"
        ),
        input_schema=_k8s_schema(
            {
                "namespace": {"type": "string"},
                "only_unhealthy": {
                    "type": "boolean",
                    "default": False,
                    "description": "Return only unhealthy pods with a diagnosis for each.",
                },
                "consistency": {
                    "type": "string",
                    "enum": ["cached", "fresh"],
                    "default": "cached",
                    "description": "Use a recent cache snapshot or force a live Kubernetes LIST.",
                },
                "max_staleness_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5,
                    "description": "Maximum confirmed cache age for cached reads.",
                },
                "include_labels": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include Kubernetes labels in the response. Off by default.",
                },
                "include_images": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include container image name:tag in the response.",
                },
                "include_node": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include the node name the pod is scheduled on.",
                },
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "minimum": 1,
                    "maximum": 200,
                    "description": "Maximum number of pods to return. Defaults to 50.",
                },
            }
        ),
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="k8s_get_pod_logs",
        title="Read Application Logs",
        description=(
            "Recent log lines of one known pod/container, read directly from Kubernetes "
            "(like kubectl logs), filtered and redacted. Use when you already know the pod. "
            "To search logs across services, time ranges, or text filters use logs_query "
            "against a configured log source (see logs_list_sources). "
            f"{_K8S_READ_ONLY_JUSTIFICATION}"
        ),
        input_schema={
            "type": "object",
            "properties": {
                **_k8s_cluster_properties(),
                "namespace": {"type": "string"},
                "pod": {"type": "string"},
                "container": {"type": "string"},
                "tail_lines": {"type": "integer", "default": 200, "minimum": 1, "maximum": 1000},
                "level": {
                    "type": "string",
                    "enum": [
                        "trace",
                        "debug",
                        "info",
                        "warn",
                        "warning",
                        "error",
                        "critical",
                        "fatal",
                    ],
                    "description": "Optional case-insensitive level filter.",
                },
                "contains": {
                    "type": "string",
                    "description": "Only return log lines containing this text.",
                },
                "exclude": {
                    "type": "string",
                    "description": "Drop log lines containing this text.",
                },
                "since_minutes": {"type": "integer", "minimum": 1, "maximum": 10080},
                "compact": {
                    "type": "boolean",
                    "default": True,
                    "description": "Return compact highlighted logs instead of raw logs.",
                },
                "json_parse": {
                    "type": "boolean",
                    "default": False,
                    "description": "Ask the agent to parse JSON log lines when supported.",
                },
                "timeout_seconds": _timeout_property(),
            },
            "required": ["namespace", "pod"],
            "additionalProperties": False,
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="k8s_list_events",
        title="List Kubernetes Events",
        description=(
            "Lists Kubernetes Events in a namespace — warnings first, newest first. "
            "Repeated events are automatically deduplicated with occurrence counts. "
            "Useful for spotting CrashLoopBackOff, ImagePullBackOff, readiness failures, "
            f"and scheduling issues. {_K8S_READ_ONLY_JUSTIFICATION}"
        ),
        input_schema=_k8s_schema(
            {
                "namespace": {"type": "string"},
                "pod": {
                    "type": "string",
                    "description": "Optional pod name to filter events to a specific pod.",
                },
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "minimum": 1,
                    "maximum": 200,
                    "description": "Maximum number of deduplicated events to return.",
                },
            }
        ),
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="k8s_list_deployments",
        title="List Kubernetes Deployments",
        description=(
            "Lists Deployments in an allowed namespace through an online IncidentFlow "
            "Kubernetes Agent and returns current rollout and availability metadata. "
            f"{_K8S_READ_ONLY_JUSTIFICATION}"
        ),
        input_schema=_k8s_schema(
            {
                "namespace": {"type": "string"},
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "minimum": 1,
                    "maximum": 200,
                    "description": "Maximum number of deployments to return.",
                },
            }
        ),
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="k8s_list_services",
        title="List Kubernetes Services",
        description=(
            "Lists Services in an allowed namespace through an online IncidentFlow "
            "Kubernetes Agent and returns service type, ports, selectors, and metadata. "
            f"{_K8S_READ_ONLY_JUSTIFICATION}"
        ),
        input_schema=_k8s_schema(
            {
                "namespace": {"type": "string"},
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "minimum": 1,
                    "maximum": 200,
                    "description": "Maximum number of services to return.",
                },
            }
        ),
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="grafana_connection_health",
        title="Check Grafana Connection",
        description=(
            "Checks the connected Grafana integration for the current workspace and returns "
            "read-only connection health, a normalized status, the number of configured "
            "datasources, and any warnings. Access is mediated by platform-api; Grafana "
            "credentials are never exposed."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workspace_id": {
                    "type": "string",
                    "description": (
                        "Workspace scope. Optional when the token has workspace scope "
                        "or INCIDENTFLOW_WORKSPACE_ID is configured."
                    ),
                },
            },
            "required": [],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="grafana_list_dashboards",
        title="List Grafana Dashboards",
        description=(
            "Use this when you need to discover which Grafana dashboards are approved for "
            "the current workspace before reading panels or running dashboard analysis. "
            "Returns allow-listed dashboard uid, title, folder, and tags. Also the first "
            "step before grafana_get_panel_view when the user wants a chart in the chat "
            "but no dashboard uid is known. Read-only; access is mediated by platform-api "
            "workspace policy."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workspace_id": {
                    "type": "string",
                    "description": (
                        "Workspace scope. Optional when the token has workspace scope "
                        "or INCIDENTFLOW_WORKSPACE_ID is configured."
                    ),
                },
            },
            "required": [],
        },
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        structured_output=True,
    ),
    ToolSpec(
        name="grafana_get_dashboard",
        title="Get Grafana Dashboard",
        description=(
            "Use this when you already have an allow-listed Grafana dashboard uid and need "
            "its dashboard metadata, panels, and datasource references. Defaults to "
            "response_mode=compact to keep panel payloads bounded. Use it to find the "
            "panel id for grafana_get_panel_view. Set include_queries=true to also get "
            "the PromQL expression of each panel (panel title, refId, datasource uid) "
            "before deciding which metrics to query. Read-only; the dashboard must be "
            "approved for the workspace in platform-api."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "dashboard_uid": {
                    "type": "string",
                    "description": "Grafana dashboard UID, URL slug, or exact allow-listed title.",
                },
                "workspace_id": {"type": "string", "description": "Optional workspace scope."},
                "response_mode": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "compact",
                    "description": "compact trims dashboard panels; full returns API payload.",
                },
                "panel_limit": {
                    "type": "integer",
                    "default": 20,
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum panels returned in compact mode.",
                },
                "include_queries": {
                    "type": "boolean",
                    "default": False,
                    "description": "Add the PromQL expressions of the panels as panel_queries.",
                },
            },
            "required": ["dashboard_uid"],
        },
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        structured_output=True,
    ),
    ToolSpec(
        name="grafana_metrics_query",
        expensive_if=lambda args: all(args.get(key) for key in ("start", "end", "step")),
        title="Query Grafana Metrics",
        description=(
            "Runs a PromQL query against an approved Grafana datasource. Without start, end "
            "and step it is an instant (point-in-time) query; with all three it returns a "
            "time series over that bounded window. Runs through platform-api, where PromQL "
            "guardrails, query limits, workspace policy, and label sanitization are enforced "
            "server-side. Defaults to response_mode=compact with bounded series and samples."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "datasource_uid": {"type": "string", "description": "Grafana datasource uid."},
                "query": {"type": "string", "description": "PromQL expression."},
                "time": {
                    "type": "string",
                    "description": "Optional evaluation time (RFC3339 or unix seconds).",
                },
                "start": {
                    "type": "string",
                    "description": "Range start (RFC3339, unix seconds, or now-1h). Range only.",
                },
                "end": {
                    "type": "string",
                    "description": "Range end (RFC3339, unix seconds, or now). Range only.",
                },
                "step": {
                    "type": "string",
                    "description": "Range resolution step, for example 30s or 1m. Range only.",
                },
                "workspace_id": {"type": "string", "description": "Optional workspace scope."},
                "response_mode": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "compact",
                    "description": "compact trims series/samples; full returns API payload.",
                },
                "max_series": {
                    "type": "integer",
                    "default": 20,
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum metric series in compact mode.",
                },
                "max_points": {
                    "type": "integer",
                    "default": 120,
                    "minimum": 1,
                    "maximum": 1000,
                    "description": "Maximum samples per series in compact mode.",
                },
            },
            "required": ["datasource_uid", "query"],
        },
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        structured_output=True,
    ),
    ToolSpec(
        name="analyze_dashboard_health",
        expensive=True,
        title="Analyze Dashboard Health",
        description=(
            "Use this when you need a read-only health summary for an allow-listed Grafana "
            "dashboard over a time window. Extracts panel PromQL, runs guarded range queries, "
            "and returns per-panel series, anomaly flags, and a concise summary. Defaults "
            "to response_mode=compact with bounded panels, series, and samples: the whole "
            "window is kept, about 600 samples in total, flat series as first and last "
            "sample, others reduced to the largest value per time bucket. Anomalies are "
            "computed on every point first."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "dashboard_uid": {
                    "type": "string",
                    "description": "Grafana dashboard UID, URL slug, or exact allow-listed title.",
                },
                "start": {
                    "type": "string",
                    "default": "now-6h",
                    "description": "Window start (default now-6h).",
                },
                "end": {
                    "type": "string",
                    "default": "now",
                    "description": "Window end (default now).",
                },
                "step": {"type": "string", "description": "Optional step; server picks a default."},
                "workspace_id": {"type": "string", "description": "Optional workspace scope."},
                "response_mode": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "compact",
                    "description": "compact trims panel series; full returns API payload.",
                },
                "panel_limit": {
                    "type": "integer",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 50,
                    "description": "Maximum panels returned in compact mode.",
                },
                "max_series": {
                    "type": "integer",
                    "default": 20,
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum series per panel in compact mode.",
                },
                "max_points": {
                    "type": "integer",
                    "default": 120,
                    "minimum": 1,
                    "maximum": 1000,
                    "description": "Maximum samples per series in compact mode.",
                },
            },
            "required": ["dashboard_uid"],
        },
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        structured_output=True,
    ),
    ToolSpec(
        name="grafana_get_panel_view",
        title="Get Grafana Panel View",
        description=(
            "Use this whenever the user wants to SEE a graph, chart, metric over time, or "
            "Grafana UI inside the chat, e.g. 'show the Grafana panel here', 'display the "
            "K3s API request graph', 'show Platform API errors on a chart', 'покажи график "
            "в чате', 'покажи Grafana UI'. Renders one allow-listed Grafana timeseries "
            "panel as an interactive chart (GrafanaPanelView structuredContent) instead of "
            "describing numbers in text. "
            "If dashboard_uid or panel_id is unknown, do not ask first: call "
            "grafana_list_dashboards to find the matching dashboard, then "
            "grafana_get_dashboard to pick the timeseries panel whose title matches the "
            "request, then call this tool. If several panels fit equally well, pick the "
            "best match from context or ask the user. "
            "Limits: only dashboards allow-listed for the workspace; exactly one panel per "
            "call (timeseries or stat panels with Prometheus queries, up to 20 series); "
            "for several panels make several calls; a whole dashboard cannot be rendered. "
            "Queries run read-only through platform-api with workspace policy and "
            "query guards."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "dashboard_uid": {
                    "type": "string",
                    "description": (
                        "Grafana dashboard UID, URL slug, or exact allow-listed title. "
                        "Find it with grafana_list_dashboards when unknown."
                    ),
                },
                "panel_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": (
                        "Grafana panel id of one timeseries panel. Find it with "
                        "grafana_get_dashboard when unknown."
                    ),
                },
                "start": {
                    "type": "string",
                    "default": "now-1h",
                    "description": "Window start (default now-1h).",
                },
                "end": {
                    "type": "string",
                    "default": "now",
                    "description": "Window end (default now).",
                },
                "variables": {
                    "type": "object",
                    "additionalProperties": {
                        "anyOf": [
                            {"type": "string"},
                            {"type": "array", "items": {"type": "string"}},
                        ]
                    },
                    "description": "Grafana dashboard variables to apply.",
                },
                "max_points": {
                    "type": "integer",
                    "default": 300,
                    "minimum": 1,
                    "maximum": 500,
                    "description": "Maximum points per rendered series.",
                },
                "workspace_id": {"type": "string", "description": "Optional workspace scope."},
            },
            "required": ["dashboard_uid", "panel_id"],
        },
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        meta={
            "ui": {"resourceUri": "ui://incidentflow/grafana-panel.html"},
            "openai/outputTemplate": "ui://incidentflow/grafana-panel.html",
            "openai/widgetAccessible": True,
            "openai/toolInvocation/invoking": "Loading Grafana panel...",
            "openai/toolInvocation/invoked": "Grafana panel loaded",
        },
        structured_output=True,
    ),
    ToolSpec(
        name="argocd_connection_health",
        title="Check Argo CD Connection",
        description=(
            "Checks the connected Argo CD integration for the current workspace: reachability, "
            "authentication, TLS, and the read permissions each tool needs (application list, "
            "application get, resource tree, diff via managed-resources, projects). Every check "
            "reports ok, failed, skipped, warning or unknown and only claims what actually ran; a "
            "missing optional permission (diff, projects) is a warning and other tools keep "
            "working. capabilities.diff says whether argocd_get_application_diff can be used. "
            "Access is mediated by platform-api; Argo CD tokens are never exposed."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "integration_id": {
                    "type": "string",
                    "description": (
                        "Optional Argo CD integration id. Omit when only one is connected."
                    ),
                },
            },
            "required": [],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="argocd_list_applications",
        title="List Argo CD Applications",
        description=(
            "Lists Argo CD applications visible to the current workspace's connected "
            "read-only integration, sorted by name. Filters combine with AND: project, "
            "namespace (the application's destination namespace, not the Argo CD namespace), "
            "destination cluster, health, sync status, and search text. summary counts "
            "Healthy/Degraded/Synced/OutOfSync over every matching application before limit. "
            "Use it for questions like 'which apps are Degraded' or 'what is OutOfSync'."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "integration_id": {"type": "string", "description": "Optional integration id."},
                "search": {"type": "string", "description": "Case-insensitive app search text."},
                "project": {"type": "string", "description": "Argo CD project filter."},
                "namespace": {
                    "type": "string",
                    "description": (
                        "Destination namespace filter: the namespace the application deploys "
                        "to (spec.destination.namespace), exact match."
                    ),
                },
                "destination_cluster": {
                    "type": "string",
                    "description": "Destination cluster name or server URL, exact match.",
                },
                "health_status": {
                    "type": "string",
                    "description": "Exact health status, e.g. Healthy, Degraded, Progressing.",
                },
                "sync_status": {
                    "type": "string",
                    "description": "Exact sync status, e.g. Synced, OutOfSync, Unknown.",
                },
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "minimum": 1,
                    "maximum": 200,
                    "description": "Maximum applications returned; total and summary count all.",
                },
            },
            "required": [],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="argocd_get_application",
        title="Get Argo CD Application",
        description=(
            "Returns normalized read-only Argo CD application details: project, destination, "
            "sources (multi-source too), health, current sync status, revisions (compared, "
            "target, last deployed and whether they match), sync policy (automated, selfHeal, "
            "prune, syncOptions), recent history and the last operation. The last operation is "
            "history: it can have Succeeded while the application is OutOfSync now. "
            'Add include=["sync_history"] for the deployment history with revision, time and '
            'source, and include=["last_operation"] for the latest operation with per-status '
            "resource counts and the resources that did not sync; both come from the same single "
            "read. Defaults to response_mode=compact; with include sections the embedded "
            "application.history/operation keep only their newest entry and point to the "
            "section (history_ref/operation_ref). response_mode=full returns everything."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Argo CD application name."},
                "integration_id": {"type": "string", "description": "Optional integration id."},
                "response_mode": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "compact",
                    "description": "compact trims large nested lists; full returns API payload.",
                },
                "history_limit": {
                    "type": "integer",
                    "default": 5,
                    "minimum": 1,
                    "maximum": 20,
                    "description": (
                        "Compact mode: maximum entries in application.history (newest first). "
                        "Capped at sync_history_limit with include=sync_history, where the "
                        "embedded copy keeps 1 entry. Ignored with response_mode=full."
                    ),
                },
                "include": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["sync_history", "last_operation"]},
                    "description": "Extra sections to add to the application details.",
                },
                "sync_history_limit": {
                    "type": "integer",
                    "default": 20,
                    "minimum": 1,
                    "maximum": 100,
                    "description": (
                        "Maximum entries in the separate sync_history section (only with "
                        "include=sync_history); application.history uses history_limit."
                    ),
                },
                "resource_limit": {
                    "type": "integer",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 200,
                    "description": (
                        "Compact mode with include=last_operation: maximum problem resources "
                        "(not Synced/Pruned) listed in last_operation.operation.resource_errors."
                    ),
                },
            },
            "required": ["name"],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="argocd_get_application_resources",
        title="Get Argo CD Application Resources",
        description=(
            "Returns the resources of an Argo CD application: the live resource tree merged "
            "with Argo CD's per-resource sync status. management tells Git-managed resources "
            "(sync_status Synced/OutOfSync) from controller children such as ReplicaSets and "
            "Pods (NotApplicable, with a parent link) and orphaned resources (NotApplicable). "
            "Managed resources missing in the cluster are included (live=false). Problem "
            "resources come first; summary counts every resource before limit. Full Kubernetes "
            "manifests and Secret data are intentionally omitted. Defaults to "
            "response_mode=compact with a bounded resource list."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Argo CD application name."},
                "integration_id": {"type": "string", "description": "Optional integration id."},
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "minimum": 1,
                    "maximum": 200,
                    "description": "Maximum resources returned in compact mode.",
                },
                "response_mode": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "compact",
                    "description": "compact trims large resource trees; full returns API payload.",
                },
            },
            "required": ["name"],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="argocd_find_recent_deployments",
        title="Find Recent Argo CD Deployments",
        description=(
            "Returns deployments across visible Argo CD applications, newest first. "
            "mode=latest (default) gives the latest deployment per application. mode=history "
            "lists every deployment Argo CD keeps in each application's history (Argo CD keeps "
            "the last 10 by default), filterable by since/until (ISO 8601), application, "
            "project and destination namespace, paginated with next_cursor. Deployment entries "
            "are historical; current_application_state is the application's health and sync "
            "now, not at deploy time. Use it for 'what was deployed before the incident'. One "
            "Argo CD list call per request."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "integration_id": {"type": "string", "description": "Optional integration id."},
                "project": {"type": "string", "description": "Argo CD project filter."},
                "namespace": {
                    "type": "string",
                    "description": "Destination namespace filter (spec.destination.namespace).",
                },
                "application": {
                    "type": "string",
                    "description": "Only this application (exact name).",
                },
                "mode": {
                    "type": "string",
                    "enum": ["latest", "history"],
                    "default": "latest",
                    "description": "latest: one entry per application; history: every entry.",
                },
                "since": {
                    "type": "string",
                    "description": "Only deployments at or after this ISO 8601 time.",
                },
                "until": {
                    "type": "string",
                    "description": "Only deployments at or before this ISO 8601 time.",
                },
                "cursor": {
                    "type": "string",
                    "description": "next_cursor from the previous page of the same query.",
                },
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200},
            },
            "required": [],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="argocd_get_application_diff",
        title="Get Argo CD Application Diff",
        description=(
            "Shows what differs between the live cluster and the desired state of one Argo CD "
            "application, using Argo CD's own comparison (managed-resources: normalized live vs "
            "predicted state). Differences Argo CD ignores (ignoreDifferences, defaults, "
            "server-side apply, controller-managed fields) are never reported. Returns app "
            "status, compared and last deployed revisions, comparison time, a summary "
            "(changed/missing/extra counts over every analyzed resource), and per resource the "
            "kind/namespace/name, sync status, change_type (modified/missing/extra) and field "
            "changes as path/live/desired. Secret, ConfigMap and CRD values, tokens, passwords, "
            "keys, sensitive env values and annotations are redacted in both modes. compact "
            "(default): at most 20 resources x 20 fields and a 48 KB budget, problems first; "
            "full: at most 200 x 100 and 256 KB. Use it for 'which fields changed' or 'what "
            "does a sync change'. Needs only the read permission applications/get."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Argo CD application name."},
                "integration_id": {"type": "string", "description": "Optional integration id."},
                "resource_kind": {
                    "type": "string",
                    "description": "Only resources of this kind, e.g. Deployment.",
                },
                "resource_name": {
                    "type": "string",
                    "description": "Only resources with this exact name.",
                },
                "namespace": {
                    "type": "string",
                    "description": "Only resources in this namespace.",
                },
                "only_changed": {
                    "type": "boolean",
                    "default": True,
                    "description": "false also lists resources without differences.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "description": (
                        "Maximum resources returned (capped at 20 in compact, 200 in full)."
                    ),
                },
                "response_mode": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "compact",
                    "description": "compact: bounded for chat; full: larger, still redacted.",
                },
            },
            "required": ["name"],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="argocd_analyze_application",
        title="Analyze Argo CD Application",
        description=(
            "Explains one Argo CD application's sync and health state: what happened, which "
            "resources are OutOfSync and which fields changed (Argo CD's own diff), missing "
            "and extra resources, prune-required resources, comparison and sync errors, health "
            "impact and next steps. The cause (runtime drift vs desired-state change) is named "
            "only when Argo CD's data proves it; otherwise summary.cause.established is false. "
            "Use it for 'why is this app OutOfSync'. Defaults to compact response mode to bound "
            "embedded history and operation results."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Argo CD application name."},
                "integration_id": {"type": "string", "description": "Optional integration id."},
                "response_mode": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "compact",
                    "description": "compact trims large nested lists; full returns API payload.",
                },
                "history_limit": {
                    "type": "integer",
                    "default": 5,
                    "minimum": 1,
                    "maximum": 20,
                    "description": "Maximum history entries in compact mode.",
                },
            },
            "required": ["name"],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="incidentflow_status",
        title="Show IncidentFlow Status",
        description=(
            "Returns the MCP server build (version, release tag, commit, image provenance, "
            "environment, registered tool counts) and the authenticated user, active "
            "workspace, role, and connected integrations. Use it to verify which build is "
            "serving tools and which workspace the session uses. "
            f"{_READ_ONLY_LOCAL_JUSTIFICATION}"
        ),
        input_schema={"type": "object", "properties": {}, "required": []},
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="k8s_overview",
        title="Inspect Kubernetes Health",
        description=(
            "Read-only SRE overview of the cluster, or of one allowed namespace when "
            "namespace is set: pod health, unhealthy pods, deployments, services, warning "
            "events, and top restarts, with an automatic Healthy, Degraded, or Unknown "
            f"assessment, findings and recommendations. {_K8S_READ_ONLY_JUSTIFICATION}"
        ),
        input_schema=_k8s_schema({"namespace": {"type": "string"}}),
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="k8s_inspect_pod",
        title="Inspect Pod",
        description=(
            "Inspects one known pod at the chosen depth. detail=status: phase, container "
            "readiness, restart count and node only. detail=describe (default): structured "
            "diagnosis with containers, relevant events and automatic detection of "
            "CrashLoopBackOff, ImagePullBackOff, probe failures, OOMKilled, FailedScheduling "
            "and high restarts, without logs. detail=debug: describe plus recent logs and "
            "the owner Deployment rollout, with findings and recommendations. For a whole "
            f"Deployment use k8s_workload. {_K8S_READ_ONLY_JUSTIFICATION}"
        ),
        input_schema=_k8s_schema(
            {
                "namespace": {"type": "string"},
                "pod": {"type": "string"},
                "detail": {
                    "type": "string",
                    "enum": ["status", "describe", "debug"],
                    "default": "describe",
                    "description": "Depth of the inspection.",
                },
                "include_details": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "status: include this pod's events. describe: include node, pod IP, "
                        "probes and resources. debug: include the full evidence instead of "
                        "counts."
                    ),
                },
                "tail_lines": {
                    "type": "integer",
                    "default": 100,
                    "minimum": 1,
                    "maximum": 500,
                    "description": "debug only: log lines to fetch for diagnosis.",
                },
                "include_memory_context": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "describe and debug: attach relevant runbook/RCA/postmortem context "
                        "when current pod issues are detected."
                    ),
                },
            },
            required=["namespace", "pod"],
        ),
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="k8s_workload",
        expensive_if=lambda args: args.get("detail", "analyze") == "analyze",
        title="Inspect Kubernetes Workload",
        description=(
            "Inspects one Deployment. detail=rollout: readiness, availability and rollout "
            "progress only. detail=analyze (default): rollout state, its Pods, unhealthy "
            "status and redacted recent logs. Use when the problem is a service or rollout "
            f"rather than a single pod; for one pod use k8s_inspect_pod. "
            f"{_K8S_READ_ONLY_JUSTIFICATION}"
        ),
        input_schema=_k8s_schema(
            {
                "namespace": {"type": "string"},
                "workload": {
                    "type": "string",
                    "description": (
                        "Deployment or Pod name to inspect, for example checkout-api or "
                        "checkout-api-7f9c6d7d8b-abcde. Do not include kind/ prefixes."
                    ),
                },
                "detail": {
                    "type": "string",
                    "enum": ["rollout", "analyze"],
                    "default": "analyze",
                    "description": "Depth of the inspection.",
                },
                "tail_lines": {"type": "integer", "default": 100, "minimum": 1, "maximum": 1000},
                "include_memory_context": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "analyze: attach relevant runbook/RCA/postmortem context when the "
                        "workload looks unhealthy."
                    ),
                },
                "include_raw_logs": {
                    "type": "boolean",
                    "default": False,
                    "description": "analyze: include compact raw log lines under data.raw_logs.",
                },
                "exclude_loggers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "analyze: logger or substring patterns to classify as internal_debug "
                        "and hide from top application patterns, for example httpcore.*."
                    ),
                },
            },
            required=["namespace", "workload"],
        ),
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
    ToolSpec(
        name="slack_alert_thread",
        title="Read Slack Alert Thread",
        description=(
            "Reads the Slack thread of one alert. mode=summary (default): condensed SRE "
            "summary of what people observed, tried and decided. mode=raw: the individual "
            "parsed replies, commands, links, hypotheses, decisions and resolution signals. "
            f"Suggested commands are reported, never executed. {_SLACK_READ_ONLY_JUSTIFICATION}"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "channel_id": {
                    "type": "string",
                    "description": "Slack channel ID containing the alert message.",
                },
                "thread_ts": {
                    "type": "string",
                    "description": "Slack root message timestamp (thread_ts).",
                },
                "mode": {
                    "type": "string",
                    "enum": ["summary", "raw"],
                    "default": "summary",
                    "description": "summary for an overview, raw for the parsed messages.",
                },
                "alert_context": {
                    **_alert_context_schema(),
                    "description": (
                        "summary: optional alert or incident context to shape the "
                        "title/root-cause hints."
                    ),
                },
                "include_root": {
                    "type": "boolean",
                    "default": True,
                    "description": "raw: include parsed root alert details.",
                },
                "include_raw": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "raw: include unfiltered root message text. Default false redacts IPs "
                        "and extracts commands into extracted_commands."
                    ),
                },
                "max_replies": {
                    "type": "integer",
                    "default": 50,
                    "minimum": 0,
                    "maximum": 200,
                    "description": "raw: maximum Slack thread replies to fetch.",
                },
                "workspace_id": {
                    "type": "string",
                    "description": (
                        "Workspace scope for platform Slack mode. Optional when "
                        "INCIDENTFLOW_WORKSPACE_ID is configured."
                    ),
                },
            },
            "required": ["channel_id", "thread_ts"],
        },
        annotations=_read_only_annotations(),
        structured_output=True,
    ),
]


_MEMORY_WRITE_JUSTIFICATION = (
    "This tool writes a knowledge document into IncidentFlow's semantic memory layer "
    "(Qdrant vector database) so future searches can retrieve it. It does not modify "
    "Kubernetes resources, Slack messages, or any external system."
)


# ──────────────────────────────────────────────
# Typed knowledge-memory tools (runbook / rca / postmortem / knowledge / incident)
# ──────────────────────────────────────────────

_KNOWLEDGE_WRITE_ANNOTATIONS = {
    "readOnlyHint": False,
    "openWorldHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
}

# investigation_continue / investigation_recheck store an InvestigationPass row,
# a timeline event and dispatch a background job: a persistent IncidentFlow
# write (never a customer-infrastructure change). Each call queues a new pass
# unless one is already running, so they are not idempotent.
_INVESTIGATION_PASS_ANNOTATIONS = {
    "readOnlyHint": False,
    "openWorldHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
}

_INVESTIGATION_PASS_SIDE_EFFECTS = (
    " Side effects: stores a new investigation pass and timeline event in IncidentFlow "
    "and starts a background read-only evidence job. It does not change Kubernetes or "
    "any external system. Requires the mcp:tools:write permission and a workspace "
    "member role."
)

_DRY_RUN_PROP = {
    "type": "boolean",
    "default": False,
    "description": (
        "If true, validate and return what would be stored without writing. "
        "Still requires write permission (mcp:tools:write)."
    ),
}
_TAGS_PROP = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Keyword tags for filtering, e.g. ['kubernetes', 'startupProbe'].",
}

_TOOL_SPECS.extend(
    [
        ToolSpec(
            name="investigation_list",
            title="List Investigations",
            description=(
                "Lists compact, workspace-scoped automated investigations requiring attention "
                "or recent review."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "needs_attention": {"type": "boolean"},
                    "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
                },
                "required": [],
            },
            annotations=_read_only_annotations(),
            structured_output=True,
        ),
        ToolSpec(
            name="investigation_get",
            title="Get Investigation",
            description=(
                "Returns the bounded current state, assessments, evidence summary, and recent "
                "timeline for one investigation."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "investigation_id": {
                        "type": "string",
                        "format": "uuid",
                        "minLength": 1,
                        "maxLength": 64,
                    }
                },
                "required": ["investigation_id"],
            },
            annotations=_read_only_annotations(),
            structured_output=True,
        ),
        ToolSpec(
            name="investigation_continue",
            title="Continue Investigation",
            description=(
                "Queues another investigation pass over the saved scope that collects new "
                "evidence and may update the investigation's assessment. Use when the current "
                "assessment is incomplete. To only see the current state without changing "
                "the assessment (e.g. has it recovered?) use investigation_recheck. Reason "
                "is audit context only and cannot select checks."
                f"{_INVESTIGATION_PASS_SIDE_EFFECTS}"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "investigation_id": {
                        "type": "string",
                        "format": "uuid",
                        "minLength": 1,
                        "maxLength": 64,
                    },
                    "reason": {"type": "string", "maxLength": 1000},
                },
                "required": ["investigation_id"],
            },
            annotations=dict(_INVESTIGATION_PASS_ANNOTATIONS),
            structured_output=True,
        ),
        ToolSpec(
            name="investigation_recheck",
            title="Recheck Investigation",
            description=(
                "Queues a fresh read-only Kubernetes snapshot for the saved investigation scope "
                "without changing its assessment or closing it. Use to check whether the "
                "situation changed or recovered; to gather more evidence and refine the "
                "assessment use investigation_continue."
                f"{_INVESTIGATION_PASS_SIDE_EFFECTS}"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "investigation_id": {
                        "type": "string",
                        "format": "uuid",
                        "minLength": 1,
                        "maxLength": 64,
                    }
                },
                "required": ["investigation_id"],
            },
            annotations=dict(_INVESTIGATION_PASS_ANNOTATIONS),
            structured_output=True,
        ),
        ToolSpec(
            name="knowledge_upsert",
            title="Save Knowledge Document",
            description=(
                "Create or update one private workspace knowledge document. Use "
                "document_type to save general knowledge, incidents, RCAs, postmortems, "
                "or runbooks through one stable write contract. Re-saving the same id "
                "updates the existing record."
                f"{_MEMORY_WRITE_JUSTIFICATION}"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "document_type": {
                        "type": "string",
                        "enum": ["incident", "rca", "postmortem", "runbook", "knowledge"],
                        "description": "Kind of private knowledge document to save.",
                    },
                    "title": {"type": "string"},
                    "text": {
                        "type": "string",
                        "description": "Markdown or plain text body to store.",
                    },
                    "id": {
                        "type": "string",
                        "description": (
                            "Stable document id. Required for incidents; generated from title "
                            "for other document types when omitted."
                        ),
                    },
                    "service": {"type": "string", "description": "Optional service name."},
                    "cluster": {"type": "string", "description": "Optional cluster name."},
                    "namespace": {"type": "string", "description": "Optional namespace."},
                    "severity": {
                        "type": "string",
                        "enum": ["critical", "high", "medium", "low", "info", "warning"],
                    },
                    "status": {
                        "type": "string",
                        "description": "Optional status, e.g. active, draft, open, or resolved.",
                    },
                    "started_at": {"type": "string", "format": "date-time"},
                    "tags": _TAGS_PROP,
                    "dry_run": _DRY_RUN_PROP,
                },
                "required": ["document_type", "title", "text"],
            },
            annotations=_KNOWLEDGE_WRITE_ANNOTATIONS,
            structured_output=True,
        ),
    ]
)


SideEffectClass = Literal[
    "read_customer_infrastructure",
    "read_incidentflow_data",
    "incidentflow_write",
    "external_infrastructure_mutation",
    "external_side_effect",
]

# Tools that persist IncidentFlow application data, with when they do so.
_INCIDENTFLOW_WRITE_TOOLS: dict[str, str] = {
    "knowledge_upsert": "Persists a knowledge document unless dry_run=true.",
    "investigation_continue": "Stores an investigation pass and dispatches a background job.",
    "investigation_recheck": "Stores an investigation pass and dispatches a background job.",
}
# Reads that also record transient job bookkeeping in IncidentFlow (no business data).
_JOB_BACKED_READS = frozenset({"incident_summary", "correlate_alerts", "external_status_check"})
_CUSTOMER_INFRA_INTEGRATIONS = frozenset({"kubernetes", "grafana", "argocd", "slack"})


def side_effect_profile(spec: ToolSpec) -> dict[str, Any]:
    """Classify what a tool changes. No tool mutates customer infrastructure."""

    note = _INCIDENTFLOW_WRITE_TOOLS.get(spec.name)
    if note is not None:
        side_effects: SideEffectClass = "incidentflow_write"
    elif spec.required_integration in _CUSTOMER_INFRA_INTEGRATIONS or spec.name.startswith("logs_"):
        side_effects = "read_customer_infrastructure"
    else:
        side_effects = "read_incidentflow_data"
        if spec.name in _JOB_BACKED_READS:
            note = "Records a transient analysis job in IncidentFlow; no business data changes."
    return {
        "side_effects": side_effects,
        "side_effects_note": note,
        "mutates_customer_infrastructure": False,
        "conditional_write": spec.name == "knowledge_upsert",
    }


def get_tool_specs() -> list[ToolSpec]:
    """Return all registered tool specifications."""
    return list(_TOOL_SPECS)


_LOGS_SCOPE_SCHEMA = {
    "type": "object",
    "properties": {
        key: {"type": "string"}
        for key in (
            "cluster",
            "environment",
            "namespace",
            "service",
            "workload",
            "pod",
            "container",
        )
    },
    "additionalProperties": False,
}
_LOGS_FILTER_SCHEMA = {
    "type": "object",
    "properties": {
        "contains": {"type": "array", "items": {"type": "string"}},
        "excludes": {"type": "array", "items": {"type": "string"}},
        "levels": {"type": "array", "items": {"type": "string"}},
        "labels": {"type": "object", "additionalProperties": {"type": "string"}},
    },
    "additionalProperties": False,
}
_TOOL_SPECS.extend(
    [
        ToolSpec(
            name="logs_list_sources",
            title="List Logs Sources",
            description=(
                "Read-only list of configured log sources in the active workspace. "
                "Call this first, before logs_query, to get the source_id and the source "
                "limits (max_lines, max_bytes, max_lookback_seconds). Set include_health=true "
                "to also check each source's connection. Returns no credentials."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "include_health": {
                        "type": "boolean",
                        "default": False,
                        "description": "Run a health check for each source and add it as health.",
                    }
                },
                "required": [],
            },
            annotations=_read_only_annotations(),
            structured_output=True,
        ),
        ToolSpec(
            name="logs_query",
            title="Query Logs",
            description=(
                "Read-only bounded and redacted log query for a configured workspace "
                "source (get source_id from logs_list_sources). Searches across services "
                "by scope and filters; for one known pod's container output use "
                "k8s_get_pod_logs. Results are single-shot with no pagination: when "
                "truncated is true, truncation.reason says whether the line limit or the "
                "byte budget was hit, and you should narrow time_range, scope, or "
                "filters instead of requesting a next page. Provide exactly one of "
                "time_range for a search interval or around for lines near a timestamp. "
                "applied_filters in the result lists the filters actually used."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "source_id": {"type": "string"},
                    "time_range": {
                        "type": "object",
                        "properties": {
                            "start": {"type": "string", "format": "date-time"},
                            "end": {"type": "string", "format": "date-time"},
                        },
                        "required": ["start", "end"],
                        "additionalProperties": False,
                    },
                    "around": {
                        "type": "string",
                        "format": "date-time",
                        "description": "Return bounded lines around this timestamp.",
                    },
                    "scope": _LOGS_SCOPE_SCHEMA,
                    "filters": _LOGS_FILTER_SCHEMA,
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
                    "direction": {
                        "type": "string",
                        "enum": ["forward", "backward"],
                        "default": "backward",
                    },
                    "preset": {
                        "type": "string",
                        "enum": ["none", "exclude_probes", "app_errors"],
                        "default": "none",
                        "description": (
                            "Opt-in noise reduction. exclude_probes drops lines containing "
                            "/healthz, /livez, /readyz or kube-probe/ (counts toward the 5 "
                            "excludes). app_errors also selects levels error, fatal and "
                            "critical when no levels are given. none (default) filters "
                            "nothing extra; scope by container (e.g. istio-proxy) to read "
                            "sidecar logs."
                        ),
                    },
                },
                "required": ["source_id"],
            },
            annotations=_read_only_annotations(),
            structured_output=True,
        ),
    ]
)
