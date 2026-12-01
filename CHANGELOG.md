# Changelog

All notable changes to IncidentFlow MCP are documented here.

This file follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed (reliability audit 2026-11-30, MCP-001…MCP-014)

- **Concurrency and timeouts are enforced where the tool runs (MCP-002/003).**
  In stateless Streamable HTTP the SDK runs a tool in its own task group, so the
  old HTTP/SSE-level guard released the slot and "timed out" while the tool kept
  running. The slot and deadline now wrap the tool coroutine itself
  (`rate_limit/execution.py`): the tool is cancelled at the deadline, the slot is
  released exactly once on success, failure, timeout or cancellation, and a
  client disconnect cancels the running tool. Over-limit calls are rejected
  immediately (`RATE_LIMITED`, `details.reason=concurrency_limit`); there is no
  queue. The HTTP stream keeps a backstop deadline of timeout + 5 s.
- Timeout errors keep `code=TIMEOUT` and now carry
  `details.error_kind=TOOL_TIMEOUT` and `details.timeout_seconds`; the message is
  "Tool execution exceeded its configured deadline."
- Prometheus `category` labels come from the same table as
  `incidentflow_capabilities`; investigations, logs, `grafana_connection_health`
  and `integration_guide` are no longer `uncategorized` (MCP-004).
- Slack failures carry a granular code in `error.details.slack_error_code`
  (`SLACK_CHANNEL_NOT_FOUND`, `SLACK_CHANNEL_NOT_APPROVED`, `SLACK_BOT_NOT_IN_CHANNEL`,
  `SLACK_MISSING_SCOPE`, `SLACK_AUTH_EXPIRED`, `SLACK_RATE_LIMITED`,
  `SLACK_CHANNEL_ID_INVALID`) plus `remediation`; only rate limits are retryable.
  A channel outside the allowlist is now `PERMISSION_DENIED` (was an internal
  error) (MCP-001).
- `investigation_get`/`continue`/`recheck` reject a malformed id before calling
  platform-api and advertise `format: uuid`; `incident_summary` does the same for
  platform-backed incidents (MCP-008).
- Error envelopes no longer echo raw exception text, internal URLs, pydantic doc
  links or whole upstream bodies; validation errors name the failing field. The
  envelope `request_id` is `req_<X-Request-ID>` so it matches the response
  header and logs (MCP-007).
- `argocd_get_application` with `include=sync_history` caps the embedded
  `application.history` at `sync_history_limit`; the trim warning names the
  parameter (MCP-014).
- `grafana_get_dashboard include_queries=true` returns only the queries of the
  panels it returned, with `panel_queries_total`/`panel_queries_returned` (MCP-014).
- `grafana_get_panel_view` reports real sample and series totals from
  platform-api, and `truncated` no longer flips on any warning (MCP-005).

### Added

- `incidentflow_integrations_status` adds a `health` block per integration
  (`healthy`/`degraded`/`unavailable`/`unknown`, last success/attempt, age,
  staleness, failure reason, remediation), learned from recent tool outcomes
  without live checks. `status` keeps its old meaning (MCP-009).
- Argo CD `resourceCount` is labelled `resourceCountKind:
  applications_visible_at_last_check` with `countIsCached`/`countUpdatedAt`
  (MCP-011).
- `logs_query preset` (`none` default, `exclude_probes`, `app_errors`) and
  `applied_filters` in the result (MCP-012).
- Capabilities report `side_effects`, `side_effects_note` and
  `mutates_customer_infrastructure` per tool, and an `incidentflow_write` count.
- Metrics `mcp_tool_active_executions` (gauge) and `mcp_tool_cancellations_total`.

### Changed

- **Breaking for run-only grants:** `investigation_continue` and
  `investigation_recheck` store an investigation pass and dispatch a job, so they
  are now write tools (`readOnlyHint: false`, `idempotentHint: false`) and need
  `mcp:tools:write`. Clients that hold only `mcp:tools:run` must re-authorize
  (MCP-010).
- A concurrency rejection is now returned as the tool result (same envelope);
  it no longer sets an HTTP `Retry-After` header — use
  `details.retry_after_seconds`.
- `X-Request-ID` values are sanitized to `[A-Za-z0-9_.:-]`, max 64 chars.

### Added

- Read-only Logs tools for source discovery, connection health, bounded queries,
  and contextual log retrieval.
- A Logs capability category and tool metadata for AI-client discovery.
- Platform-backed incident summary retrieval for MCP investigations.

### Changed

- Read-only MCP tools remain available when a workspace has diagnostic read
  access but write actions are restricted.
- **Breaking:** merged overlapping tools; the tool list drops from 57 to 41.
  The removed names are no longer registered.
  - `k8s_get_pod`, `k8s_describe_pod`, `k8s_debug_pod` → `k8s_inspect_pod`
    (`detail=status|describe|debug`).
  - `k8s_cluster_overview`, `k8s_namespace_overview` → `k8s_overview`
    (optional `namespace`).
  - `k8s_get_rollout_status`, `k8s_analyze_workload` → `k8s_workload`
    (`detail=rollout|analyze`).
  - `k8s_show_unhealthy_pods` → `k8s_list_pods only_unhealthy=true`.
  - `k8s_agent_status`, `k8s_rbac_check` → `k8s_connection_health`
    (`include_agent_status`, `include_rbac`).
  - `grafana_metrics_query_range` → `grafana_metrics_query` with `start`,
    `end`, `step`.
  - `grafana_extract_panel_queries` → `grafana_get_dashboard include_queries=true`.
  - `argocd_get_sync_history`, `argocd_get_last_operation` →
    `argocd_get_application include=[sync_history, last_operation]`.
  - `slack_alert_thread_get`, `incident_thread_summary` → `slack_alert_thread`
    (`mode=summary|raw`, `thread_ts`).
  - `guide_me` → `integration_guide question=...`.
  - `logs_get_context` → `logs_query around=...`; `logs_connection_health` →
    `logs_list_sources include_health=true`.
  - `mcp_version`, `incidentflow_auth_status` → `incidentflow_status`
    (`server` and `auth`).

### Fixed

- Logs queries at the configured time-window limit no longer fail because of
  request transit time.

## [1.0.42] - 2026-11-06

### Added

- Investigation tools can return linked incident evidence for a requested
  investigation.

### Changed

- OAuth authorization responses include the configured authorization endpoint
  metadata.

## [1.0.41] - 2026-10-28

### Changed

- Tool actions report a machine-readable `POLICY_DENIED` result when workspace
  policy prevents execution.
- CI workflows use the current GitHub Actions runtime configuration.

## [1.0.40] - 2026-10-27

### Added

- Integration guidance provides generated, schema-backed responses for MCP
  clients.

### Changed

- Knowledge-tool discovery and its metadata were refreshed for AI clients.

## [1.0.39] - 2026-10-22

### Added

- Grafana investigation tools, Kubernetes pod-health context, Argo CD tools,
  incident capabilities, and ChatGPT widgets.
- Workspace isolation for token-authenticated MCP requests.

### Fixed

- Platform Slack errors retain their original error codes.
- Grafana panel views support stat panels.

## [1.0.27] - 2026-07-21

### Added

- Grafana integration tools, Kubernetes connection health, and platform
  integration-status discovery.

### Changed

- MCP response schemas and tool metrics were expanded for client compatibility.

## [1.0.3] - 2026-05-27

### Added

- Initial MCP server, OAuth flow, Slack, Kubernetes, Docker, incident graph,
  alert, and external-status toolsets.
