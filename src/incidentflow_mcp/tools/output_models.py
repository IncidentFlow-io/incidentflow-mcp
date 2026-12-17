"""Per-tool ``data`` payload models — the Pydantic-first source of truth.

Every operational (and meta) MCP tool maps to exactly one entry in
:data:`TOOL_OUTPUT_MODELS`. Response ``data`` JSON Schemas are generated from
these models via ``model_json_schema(mode="serialization")`` (see
``tools/contracts.py``), so there is no hand-maintained JSON-Schema drift.

Strictness policy for the top-level data object (or each response variant):
- **strict** (``extra="forbid"`` → ``additionalProperties: false``): payloads we
  fully own and whose fields are stable.
- **permissive** (``extra="allow"`` → ``additionalProperties: true``): payloads
  that pass an upstream platform-api / agent body through. Known/owned fields are
  still declared and typed; unknown upstream additions are tolerated so a live
  response never fails output validation.

A registry entry may also be a raw JSON-Schema ``dict`` for the one tool
(``external_status_check``) whose response is a genuine ``oneOf`` of variants that
a single Pydantic model cannot express cleanly.
"""

from __future__ import annotations

from datetime import datetime
from functools import lru_cache
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel

# Reused existing output models.
from incidentflow_mcp.tools.grafana import (
    GrafanaConnectionHealthOutput,
    ListDashboardsOutput,
)
from incidentflow_mcp.tools.integration_guide import IntegrationGuideOutput
from incidentflow_mcp.tools.investigations import (
    InvestigationGetOutput,
    InvestigationListOutput,
    InvestigationPassOutput,
)
from incidentflow_mcp.tools.schemas import CorrelateAlertsOutput, IncidentSummaryOutput
from incidentflow_mcp.tools.slack_alerts import SlackAlertsOutput, SlackAlertThreadOutput

_STRICT = ConfigDict(extra="forbid")
_PERMISSIVE = ConfigDict(extra="allow")

# k8s integration lifecycle values (widened per review #5).
K8sStatus = Literal["connected", "degraded", "offline", "not_configured", "unknown"]


# ---------------------------------------------------------------------------
# Shared submodels
# ---------------------------------------------------------------------------
class ClusterConnection(BaseModel):
    """Shared-dev connection context injected by _with_integration_context."""

    model_config = _PERMISSIVE
    source: str | None = None
    cluster: str | None = None
    environment: str | None = None


class ClusterSummary(BaseModel):
    model_config = _PERMISSIVE
    cluster_id: str | None = None
    name: str | None = None
    environment: str | None = None
    connected: bool | None = None


# ---------------------------------------------------------------------------
# Meta tools
# ---------------------------------------------------------------------------
class MCPVersionImage(BaseModel):
    model_config = _STRICT
    ref: str | None = None
    digest: str | None = None
    signed: bool
    signature_verified: bool
    signature_issuer: str | None = None
    signature_identity: str | None = None


class MCPVersionTools(BaseModel):
    model_config = _STRICT
    registered: int
    operational: int
    meta: int


class MCPVersionData(BaseModel):
    """`mcp_version` — fully owned, strict.

    Version fields are named distinctly from the envelope (`current_api_version`,
    `contract_version`) so `data` never duplicates `envelope.api_version` /
    `envelope.schema_version` (review #3, #4).
    """

    model_config = _STRICT
    service: str
    service_version: str
    current_api_version: str
    contract_version: str
    supported_api_versions: list[str]
    supported_schema_versions: list[str]
    deprecated_api_versions: list[str]
    environment: str
    build_environment: str | None = None
    build_environment_mismatch: bool | None = None
    tag: str | None = None
    commit: str | None = None
    built_at: str | None = None
    tools: MCPVersionTools
    image: MCPVersionImage


# ---------------------------------------------------------------------------
# Kubernetes — strict (fully owned)
# ---------------------------------------------------------------------------
class K8sAgentStatusData(BaseModel):
    """`k8s_agent_status` — strict. `status` is the integration lifecycle;
    `healthy` the aggregate boolean. `offline` is a valid observed result, not an
    error, so it stays in `data` (only action-tool failures are hoisted)."""

    model_config = _STRICT
    status: K8sStatus
    healthy: bool
    checked_at: datetime
    cluster_id: str | None = None
    cluster_name: str | None = None
    environment: str | None = None
    agent_id: str | None = None
    agent_version: str | None = None
    agent_status: str | None = None
    last_seen_at: str | None = None
    last_heartbeat_at: str | None = None
    # optional shared-dev context injected by _with_integration_context
    connection: ClusterConnection | None = None
    warnings: list[str] = Field(default_factory=list)


class K8sPermissionResult(BaseModel):
    model_config = _STRICT
    allowed: bool | None = None
    error_code: str | None = None
    message: str | None = None


class K8sRbacPermissions(BaseModel):
    model_config = _STRICT
    list_namespaces: K8sPermissionResult | None = None
    list_pods: K8sPermissionResult | None = None
    list_events: K8sPermissionResult | None = None
    list_deployments: K8sPermissionResult | None = None
    list_services: K8sPermissionResult | None = None
    get_logs: K8sPermissionResult | None = None


class K8sRbacCheckData(BaseModel):
    """`k8s_rbac_check` — strict."""

    model_config = _STRICT
    read_only: bool
    checked_at: datetime
    permissions: K8sRbacPermissions
    cluster_id: str | None = None
    # Includes bounded timing and cache hit/miss data from the owned probe.
    # Keeping it in the strict contract makes cache behaviour observable.
    meta: dict[str, Any] | None = None


class K8sConnectionHealthData(BaseModel):
    """Owned health fields, with optional diagnostics and integration context."""

    model_config = _STRICT
    status: K8sStatus
    healthy: bool
    checked_at: datetime
    read_only: bool | None = None
    latency_ms: float | None = None
    latency_interpretation: str | None = None
    latency_breakdown: dict[str, Any] | None = None
    meta: dict[str, Any] | None = None
    namespaces_visible: int | None = None
    namespaces: list[str] = Field(default_factory=list)
    permissions: dict[str, bool | None] = Field(default_factory=dict)
    cluster_id: str | None = None
    cluster_name: str | None = None
    environment: str | None = None
    agent_id: str | None = None
    agent_version: str | None = None
    agent_status: str | None = None
    last_seen_at: str | None = None
    last_heartbeat_at: str | None = None
    connection: ClusterConnection | None = None
    warnings: list[str] = Field(default_factory=list)
    # Present when requested with include_agent_status / include_rbac.
    agent: dict[str, Any] | None = None
    rbac: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Kubernetes — strict top level (agent items stay opaque)
#
# Resource fields sit at the top level of the response's data object.
# Unknown upstream keys are moved into `extensions` by the contract wrapper.
# ---------------------------------------------------------------------------
class _K8sCommandBase(BaseModel):
    model_config = _STRICT
    status: str | None = None
    error: dict[str, Any] | str | None = None
    command_id: str | None = None
    summary: str | None = None
    truncated: bool | None = None
    connection: ClusterConnection | None = None
    warnings: list[str] = Field(default_factory=list)
    extensions: dict[str, Any] | None = None


class _K8sCollection(_K8sCommandBase):
    count: int | None = None
    total: int | None = None
    cache_result: str | None = None


class K8sNamespacesData(_K8sCommandBase):
    """`k8s_list_namespaces`."""

    namespaces: list[Any] = Field(default_factory=list)
    complete: bool | None = None


class K8sPodsData(_K8sCollection):
    """`k8s_list_pods` (both the list and the only_unhealthy report)."""

    pods: list[Any] | None = None
    unhealthy_pods: list[Any] | None = None
    completed_jobs: list[Any] | None = None
    completed_count: int | None = None
    findings: list[Any] = Field(default_factory=list)
    recommendations: list[Any] = Field(default_factory=list)
    memory_context: dict[str, Any] | None = None


class K8sEventsData(_K8sCollection):
    """`k8s_list_events`."""

    events: list[Any] = Field(default_factory=list)
    warning_count: int | None = None


class K8sDeploymentsData(_K8sCollection):
    """`k8s_list_deployments`."""

    deployments: list[Any] = Field(default_factory=list)


class K8sServicesData(_K8sCollection):
    """`k8s_list_services`."""

    services: list[Any] = Field(default_factory=list)


class K8sPodLogCoverage(BaseModel):
    """Coverage of the Kubernetes response before MCP compaction."""

    model_config = _STRICT
    status: Literal["unknown", "bounded", "available_logs"]
    since_minutes: int | None = None
    container: str | None = None
    tail_lines: int | None = None
    returned_lines: int | None = None
    line_limit_reached: bool | None = None
    byte_truncated: bool | None = None
    first_timestamp: str | None = None
    last_timestamp: str | None = None


class K8sPodLogsData(_K8sCommandBase):
    """`k8s_get_pod_logs` — raw `logs` (compact=false) or filtered `lines`."""

    coverage: K8sPodLogCoverage | None = None
    logs: str | None = None
    lines: list[str] | None = None
    highlighted_line_indices: list[int] | None = None
    earlier_highlights: list[str] | None = None
    line_count: int | None = None
    returned_line_count: int | None = None
    skipped_debug_lines: int | None = None
    compact: bool | None = None


class _K8sDiagnosisBase(_K8sCommandBase):
    health: str | None = None
    severity: str | None = None
    findings: list[Any] = Field(default_factory=list)
    observations: list[Any] | None = None
    recommendations: list[Any] = Field(default_factory=list)
    next_actions: list[Any] | None = None
    memory_context: dict[str, Any] | None = None


class K8sInspectPodData(_K8sDiagnosisBase):
    """`k8s_inspect_pod` — detail=status | describe | debug."""

    pod: dict[str, Any] | None = None
    pod_status: dict[str, Any] | None = None
    containers: list[Any] | None = None
    events: list[Any] | None = None
    diagnosis: dict[str, Any] | None = None
    evidence: dict[str, Any] | None = None
    resources: dict[str, Any] | None = None
    probes: list[Any] | None = None
    description: dict[str, Any] | None = None


class K8sWorkloadData(_K8sDiagnosisBase):
    """`k8s_workload` — detail=rollout (agent `rollout`) | analyze."""

    namespace: str | None = None
    workload: str | None = None
    rollout: dict[str, Any] | None = None
    rollout_status: dict[str, Any] | None = None
    pods: list[Any] | None = None
    pods_total: int | None = None
    selected_pod: str | None = None
    log_analysis: dict[str, Any] | None = None
    raw_logs: Any | None = None
    hint: str | None = None
    tail_lines: int | None = None


class K8sOverviewData(BaseModel):
    """`k8s_overview` — cluster or namespace overview, or the agent failure it hit."""

    model_config = _STRICT
    status: str | None = None
    error: dict[str, Any] | str | None = None
    command_id: str | None = None
    agent_online: bool | None = None
    cluster_health: str | None = None
    cluster_id: str | None = None
    cluster_name: str | None = None
    namespace: str | None = None
    checked_at: datetime | None = None
    summary: str | None = None
    findings: list[Any] = Field(default_factory=list)
    recommendations: list[Any] = Field(default_factory=list)
    namespaces: int | None = None
    pods_total: int | None = None
    pods_running: int | None = None
    pods_unhealthy: int | None = None
    deployments: int | None = None
    services: int | None = None
    recent_warning_events: int | None = None
    top_restarts: list[Any] = Field(default_factory=list)
    unhealthy_pods: list[Any] = Field(default_factory=list)
    completed_jobs: list[Any] = Field(default_factory=list)
    warning_events: list[Any] = Field(default_factory=list)
    warning_event_summary: Any | None = None
    meta: dict[str, Any] | None = None
    connection: ClusterConnection | None = None
    warnings: list[str] = Field(default_factory=list)
    extensions: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Argo CD — strict top level over the platform-api read envelope
# ---------------------------------------------------------------------------
class ArgoCDCheck(BaseModel):
    model_config = _STRICT
    name: str
    status: Literal["ok", "failed", "skipped", "warning", "unknown"]
    message: str


class _ArgoCDBase(BaseModel):
    """Envelope every platform-api Argo CD read shares (strict top level)."""

    model_config = _STRICT
    ok: bool | None = None
    status: str | None = None
    source: dict[str, Any]
    truncated: bool = False
    warnings: list[str] = Field(default_factory=list)
    error: dict[str, Any] | None = None
    response_mode: str | None = None
    extensions: dict[str, Any] | None = None


class ArgoCDConnectionHealthData(_ArgoCDBase):
    """`argocd_connection_health` — owned `healthy` + typed `checks`."""

    healthy: bool
    message: str | None = None
    checks: list[ArgoCDCheck] = Field(default_factory=list)
    # Read-only capability metadata, e.g. capabilities.diff.available.
    capabilities: dict[str, Any] | None = None
    application_count: int | None = None
    argocd_version: str | None = None


class ArgoCDListApplicationsData(_ArgoCDBase):
    """`argocd_list_applications`."""

    applications: list[dict[str, Any]] = Field(default_factory=list)
    returned: int | None = None
    total: int | None = None
    limit: int | None = None
    summary: dict[str, Any] | None = None


class ArgoCDGetApplicationData(_ArgoCDBase):
    """`argocd_get_application` (+ optional sync_history / last_operation sections)."""

    application: dict[str, Any] | None = None
    resources: list[Any] | None = None
    returned: int | None = None
    total: int | None = None
    sync_history: dict[str, Any] | None = None
    last_operation: dict[str, Any] | None = None


class ArgoCDApplicationResourcesData(_ArgoCDBase):
    """`argocd_get_application_resources`."""

    application_name: str | None = None
    resources: list[Any] = Field(default_factory=list)
    returned: int | None = None
    total: int | None = None
    summary: dict[str, Any] | None = None


class ArgoCDRecentDeploymentsData(_ArgoCDBase):
    """`argocd_find_recent_deployments`."""

    deployments: list[Any] = Field(default_factory=list)
    returned: int | None = None
    total: int | None = None
    limit: int | None = None
    mode: Literal["latest", "history"] | None = None
    next_cursor: str | None = None
    filters: dict[str, Any] | None = None


class ArgoCDApplicationDiffData(_ArgoCDBase):
    """`argocd_get_application_diff` — Argo CD's normalized live vs desired comparison."""

    application: dict[str, Any] | None = None
    revisions: dict[str, Any] | None = None
    comparison: dict[str, Any] | None = None
    summary: dict[str, Any] | None = None
    resources: list[dict[str, Any]] = Field(default_factory=list)
    only_changed: bool | None = None
    limits: dict[str, Any] | None = None
    truncation: dict[str, Any] | None = None


class ArgoCDAnalyzeApplicationData(_ArgoCDBase):
    """`argocd_analyze_application`."""

    application: dict[str, Any] | None = None
    summary: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Grafana — strict top level; series / panels / dashboard JSON stay opaque
# ---------------------------------------------------------------------------
class _GrafanaBase(BaseModel):
    model_config = _STRICT
    truncated: bool | None = None
    warnings: list[str] = Field(default_factory=list)
    extensions: dict[str, Any] | None = None


class GrafanaDashboardData(_GrafanaBase):
    """`grafana_get_dashboard`."""

    uid: str = ""
    title: str = ""
    folder: str | None = None
    dashboard: dict[str, Any] | None = None
    meta: dict[str, Any] | None = None
    panel_queries: list[dict[str, Any]] | None = None
    panel_queries_total: int | None = None
    panel_queries_returned: int | None = None


class GrafanaMetricsQueryData(_GrafanaBase):
    """`grafana_metrics_query` — instant or range result."""

    datasource_uid: str = ""
    query: str = ""
    result_type: str = ""
    series: list[dict[str, Any]] = Field(default_factory=list)
    warning: str | None = None
    series_returned: int | None = None
    series_total: int | None = None
    series_with_samples: int | None = None
    empty_series: dict[str, Any] | None = None
    dataset: dict[str, int] | None = None
    no_data: bool | None = None


class GrafanaAnalyzeData(_GrafanaBase):
    """`analyze_dashboard_health`."""

    dashboard_uid: str
    dashboard_title: str = ""
    time_range: str = ""
    panels: list[dict[str, Any]] = Field(default_factory=list)
    summary_hints: list[str] = Field(default_factory=list)
    analysis_window: dict[str, Any] | None = None
    panels_returned: int | None = None
    panels_total: int | None = None


class GrafanaPanelViewData(_GrafanaBase):
    """`grafana_get_panel_view` — the GrafanaPanelView contract owned by platform-api."""

    version: Literal["1"] = "1"
    panel: dict[str, Any]
    dashboard: dict[str, Any]
    source: dict[str, Any]
    visualization: dict[str, Any]
    timeRange: dict[str, Any]
    variables: dict[str, str | list[str]] = Field(default_factory=dict)
    series: list[dict[str, Any]] = Field(default_factory=list)
    data: list[dict[str, Any]] = Field(default_factory=list)
    annotations: list[dict[str, Any]] = Field(default_factory=list)
    links: dict[str, str]
    query: dict[str, Any] | None = None
    series_returned: int | None = None
    series_total: int | None = None
    samples_returned: int | None = None
    samples_total: int | None = None


# ---------------------------------------------------------------------------
# Knowledge
# ---------------------------------------------------------------------------
class _KnowledgeSearchBase(BaseModel):
    """Normalized search response (review #9): strict top level, opaque results.

    ``results`` is the single canonical list. ``publicResults`` /
    ``workspaceResults`` are returned only in response_mode=full for older
    clients and named in ``deprecated_fields``. Each workspace result carries the
    knowledge id contract in ``metadata`` (document_id, knowledge_id, ui_id,
    entry_id, point_id).
    """

    model_config = _STRICT
    query: str | None = None
    results: list[dict[str, Any]] = Field(default_factory=list)
    total: int | None = Field(default=None, ge=0)
    next_cursor: str | None = None
    publicResults: list[dict[str, Any]] | None = None
    workspaceResults: list[dict[str, Any]] | None = None
    deprecated_fields: list[str] | None = None
    extensions: dict[str, Any] | None = None


class PublicKnowledgeSearchData(_KnowledgeSearchBase):
    scope: Literal["public"] | None = None


class PrivateKnowledgeSearchData(_KnowledgeSearchBase):
    scope: Literal["workspace"] | None = None


class KnowledgeGetData(BaseModel):
    """`knowledge_get` — found / not_found / ambiguous (``matches``)."""

    model_config = _STRICT
    found: bool | None = None
    status: Literal["found", "not_found", "ambiguous"] | None = None
    result: dict[str, Any] | None = None
    matches: list[dict[str, Any]] = Field(default_factory=list)
    extensions: dict[str, Any] | None = None


class KnowledgeUpsertTimings(BaseModel):
    model_config = _STRICT
    precheck: float
    persistence: float
    total: float
    embedding: float | None = None
    qdrant_snapshot: float | None = None
    qdrant_indexing: float | None = None


class KnowledgeUpsertData(BaseModel):
    """`knowledge_upsert` — strict; two variants (stored / dry_run) unified."""

    model_config = _STRICT
    stored: bool
    type: str
    id: str | None = None
    title: str | None = None
    operation: str | None = None
    created: bool | None = None
    updated: bool | None = None
    # Knowledge id contract (same keys as knowledge_get / search result metadata):
    # document_id is canonical; id and knowledge_id are v1 aliases of it;
    # entry_id is a v1 alias of ui_id (the web UI entry UUID).
    document_id: str | None = None
    knowledge_id: str | None = None
    ui_id: str | None = None
    entry_id: str | None = None
    point_id: str | None = None
    text_hash: str | None = None
    persistence_state: Literal["committed", "not_written"] | None = None
    indexing_state: Literal["indexed", "not_indexed"] | None = None
    timings_ms: KnowledgeUpsertTimings | None = None
    dry_run: bool | None = None
    validated: bool | None = None
    # dry-run echoes the document that *would* be written (a payload dict).
    would_write: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Incident / Slack (reuse existing models; add ad-hoc memory_context)
# ---------------------------------------------------------------------------
class IncidentSummaryData(IncidentSummaryOutput):
    model_config = _STRICT
    memory_context: dict[str, Any] | None = None


class CorrelateAlertsData(CorrelateAlertsOutput):
    model_config = _STRICT
    memory_context: dict[str, Any] | None = None


class IncidentThreadSummaryData(BaseModel):
    """`incident_thread_summary` — strict; stable owned dict."""

    model_config = _STRICT
    title: str
    status: Literal["unknown", "investigating", "mitigated"]
    summary: str
    what_engineers_said: list[str] = Field(default_factory=list)
    probable_root_cause: str | None = None
    actions_taken: list[str] = Field(default_factory=list)
    next_actions: list[str] = Field(default_factory=list)
    runbooks: list[dict[str, Any]] = Field(default_factory=list)
    commands: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Meta status tools (permissive — dynamic / evolving)
# ---------------------------------------------------------------------------
class AuthStatusData(BaseModel):
    model_config = _PERMISSIVE
    authenticated: bool
    environment: str | None = None


class CapabilitiesData(BaseModel):
    """`incidentflow_capabilities` — owned inventory (compact or full)."""

    model_config = _STRICT
    name: str | None = None
    source: str | None = None
    contract_coverage: dict[str, Any] | None = None
    summary: str | None = None
    total: int | None = None
    read_only: int | None = None
    write_memory_only: int | None = None
    incidentflow_write: int | None = None
    response_mode: Literal["compact", "full"] | None = None
    category_filter: str | None = None
    categories: list[dict[str, Any]] = Field(default_factory=list)
    schema_ids: dict[str, str] | None = None
    notes: list[str] = Field(default_factory=list)
    checked_at: datetime | None = None


class IntegrationsStatusData(BaseModel):
    """`incidentflow_integrations_status` — one entry per integration type."""

    model_config = _STRICT
    kubernetes: dict[str, Any] | None = None
    grafana: dict[str, Any] | None = None
    slack: dict[str, Any] | None = None
    argocd: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# async job tools — raw oneOf schemas (sync and async variants)
# ---------------------------------------------------------------------------
_ISO = {"type": "string", "format": "date-time"}
_JOB_STATUS = {
    "type": "string",
    # Platform API may return admitted/dispatched before queued.  These are
    # valid states and must remain representable by the published contract.
    "enum": [
        "admitted",
        "queued",
        "dispatched",
        "running",
        "succeeded",
        "failed",
        "cancelled",
        "canceled",
        "unknown",
    ],
}
_CHECK_STATUS = {
    "type": "string",
    "enum": ["success", "partial_success", "failed", "unknown"],
}

_ANY_JSON = {"type": ["object", "array", "string", "number", "boolean", "null"]}

# Strict variants (audit: strict coverage). Each branch lists every key the
# handler can emit; the branches are mutually exclusive by their required keys.
EXTERNAL_STATUS_CHECK_SCHEMA: dict[str, Any] = {
    "oneOf": [
        {  # async ack / in-flight poll
            "type": "object",
            "additionalProperties": False,
            "required": ["mode", "job_id", "job_status"],
            "properties": {
                "mode": {"const": "async"},
                "job_id": {"type": "string"},
                "job_status": _JOB_STATUS,
                "poll_after_seconds": {"type": ["integer", "null"], "minimum": 1},
                "providers": {"type": "array"},
            },
        },
        {  # completed compact result
            "type": "object",
            "additionalProperties": False,
            "required": ["mode", "check_status", "providers"],
            "properties": {
                "mode": {"const": "completed"},
                "check_status": _CHECK_STATUS,
                "checked_at": {"anyOf": [_ISO, {"type": "null"}]},
                "providers": {"type": "array"},
                "errors": {"type": "array"},
                "persistence": _ANY_JSON,
                "provenance": _ANY_JSON,
            },
        },
        {  # completed full job envelope, failed job, or operation mismatch
            "type": "object",
            "additionalProperties": False,
            "required": ["mode", "job_status"],
            "properties": {
                "mode": {"const": "completed"},
                "job_id": {"type": "string"},
                "job_status": _JOB_STATUS,
                "result": _ANY_JSON,
                "error": _ANY_JSON,
                "artifact_refs": {"type": "array", "items": {"type": "string"}},
                "usage": {"type": ["object", "null"]},
                "updated_at": {"type": ["string", "null"]},
                "response_mode": {"type": ["string", "null"]},
            },
        },
    ]
}

_INCIDENT_SUMMARY_SYNC_SCHEMA = IncidentSummaryData.model_json_schema(mode="serialization")
_INCIDENT_SUMMARY_DEFS = _INCIDENT_SUMMARY_SYNC_SCHEMA.pop("$defs", {})

INCIDENT_SUMMARY_SCHEMA: dict[str, Any] = {
    "$defs": _INCIDENT_SUMMARY_DEFS,
    "oneOf": [
        # Synchronous summary (the existing fully-typed payload).
        _INCIDENT_SUMMARY_SYNC_SCHEMA,
        # Accepted / in-flight summary job.
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["mode", "job_id", "job_status", "poll_after_seconds"],
            "properties": {
                "mode": {"const": "async"},
                "job_id": {"type": "string"},
                "job_status": _JOB_STATUS,
                "poll_after_seconds": {"type": "integer", "minimum": 1},
            },
        },
        # Terminal job result, including a failed job with an error payload.
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["mode", "job_id", "job_status"],
            "properties": {
                "mode": {"const": "completed"},
                "job_id": {"type": "string"},
                "job_status": _JOB_STATUS,
                "result": {"type": ["object", "array", "string", "number", "boolean", "null"]},
                "error": {"type": ["object", "array", "string", "number", "boolean", "null"]},
                "artifact_refs": {"type": "array", "items": {"type": "string"}},
                "usage": {"type": ["object", "null"]},
                "updated_at": {"type": ["string", "null"], "format": "date-time"},
            },
        },
    ],
}


class IncidentFlowStatusData(BaseModel):
    """`incidentflow_status` — server build plus authenticated session."""

    model_config = _STRICT
    server: MCPVersionData
    auth: AuthStatusData


class SlackAlertThreadData(RootModel[IncidentThreadSummaryData | SlackAlertThreadOutput]):
    """`slack_alert_thread` — summary (default) or raw parsed messages, by ``mode``."""


# ---------------------------------------------------------------------------
# Registry: tool name -> Pydantic model OR raw schema dict
# ---------------------------------------------------------------------------
TOOL_OUTPUT_MODELS: dict[str, type[BaseModel] | dict[str, Any]] = {
    # meta
    "incidentflow_status": IncidentFlowStatusData,
    "incidentflow_capabilities": CapabilitiesData,
    "incidentflow_integrations_status": IntegrationsStatusData,
    # kubernetes
    "k8s_connection_health": K8sConnectionHealthData,
    "k8s_overview": K8sOverviewData,
    "k8s_workload": K8sWorkloadData,
    "k8s_inspect_pod": K8sInspectPodData,
    "k8s_list_pods": K8sPodsData,
    "k8s_list_deployments": K8sDeploymentsData,
    "k8s_list_services": K8sServicesData,
    "k8s_list_events": K8sEventsData,
    "k8s_get_pod_logs": K8sPodLogsData,
    "k8s_list_namespaces": K8sNamespacesData,
    # argocd
    "argocd_connection_health": ArgoCDConnectionHealthData,
    "argocd_list_applications": ArgoCDListApplicationsData,
    "argocd_get_application": ArgoCDGetApplicationData,
    "argocd_get_application_resources": ArgoCDApplicationResourcesData,
    "argocd_get_application_diff": ArgoCDApplicationDiffData,
    "argocd_find_recent_deployments": ArgoCDRecentDeploymentsData,
    "argocd_analyze_application": ArgoCDAnalyzeApplicationData,
    # grafana
    "grafana_connection_health": GrafanaConnectionHealthOutput,
    "grafana_list_dashboards": ListDashboardsOutput,
    "grafana_get_dashboard": GrafanaDashboardData,
    "grafana_metrics_query": GrafanaMetricsQueryData,
    "analyze_dashboard_health": GrafanaAnalyzeData,
    "grafana_get_panel_view": GrafanaPanelViewData,
    # slack / incident
    "slack_alerts_list": SlackAlertsOutput,
    "slack_alert_thread": SlackAlertThreadData,
    "incident_summary": INCIDENT_SUMMARY_SCHEMA,
    "correlate_alerts": CorrelateAlertsData,
    "external_status_check": EXTERNAL_STATUS_CHECK_SCHEMA,
    # knowledge
    "public_knowledge_search": PublicKnowledgeSearchData,
    "private_knowledge_search": PrivateKnowledgeSearchData,
    "knowledge_get": KnowledgeGetData,
    "knowledge_upsert": KnowledgeUpsertData,
    "integration_guide": IntegrationGuideOutput,
    # investigation lifecycle control surface
    "investigation_list": InvestigationListOutput,
    "investigation_get": InvestigationGetOutput,
    "investigation_continue": InvestigationPassOutput,
    "investigation_recheck": InvestigationPassOutput,
}


@lru_cache(maxsize=128)
def schema_mode_for(tool_name: str) -> Literal["strict", "permissive"]:
    """Return whether a tool's data schema forbids unknown fields."""

    entry = TOOL_OUTPUT_MODELS.get(tool_name)
    if entry is None:
        return "permissive"
    if isinstance(entry, type) and not issubclass(entry, RootModel):
        return "strict" if entry.model_config.get("extra") == "forbid" else "permissive"

    schema = entry if isinstance(entry, dict) else entry.model_json_schema(mode="serialization")
    definitions = schema.get("$defs", {})
    branches = schema.get("oneOf") or schema.get("anyOf") or [schema]
    for branch in branches:
        ref = branch.get("$ref", "")
        if ref.startswith("#/$defs/"):
            branch = definitions.get(ref.removeprefix("#/$defs/"), {})
        if branch.get("additionalProperties") is not False:
            return "permissive"
    return "strict"


class LogsSourcesOutput(BaseModel):
    model_config = _STRICT

    sources: list[dict[str, Any]]


class LogsHealthOutput(BaseModel):
    healthy: bool
    status: str
    reason: str
    last_successful_test_at: datetime | None = None


class LogsTruncation(BaseModel):
    reason: Literal["line_limit", "byte_limit", "result_limit"]
    returned: int
    detail: str
    hint: str


class LogsQueryOutput(BaseModel):
    model_config = _STRICT

    entries: list[dict[str, Any]]
    truncated: bool
    truncation: LogsTruncation | None = None
    applied_limits: dict[str, int]
    warnings: list[str] = Field(default_factory=list)
    # Filters actually sent to the source, including preset additions (MCP-012).
    applied_filters: dict[str, Any] | None = None


TOOL_OUTPUT_MODELS.update(
    {
        "logs_list_sources": LogsSourcesOutput,
        "logs_query": LogsQueryOutput,
    }
)
