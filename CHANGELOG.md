# Changelog

All notable changes to IncidentFlow MCP are documented here.

This file follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
