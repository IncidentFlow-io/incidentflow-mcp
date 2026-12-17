# IncidentFlow MCP Tool Response Contracts

Every IncidentFlow MCP tool returns the **same canonical response envelope**. The
tool-specific payload always lives inside `data`; versioning, status, correlation
and metadata live in fixed envelope fields.

> See [api-versioning.md](./api-versioning.md) for the versioning model, the
> schema-ID catalog and the deprecation policy.

## Common Envelope

Every tool response — success and error — has exactly these eight keys:

```json
{
  "api_version": "v1",
  "schema_version": "1.0",
  "schema_id": "incidentflow.external-status-check.response",
  "status": "success",
  "request_id": "req_123",
  "data": {},
  "error": null,
  "meta": {
    "generated_at": "2026-08-07T09:29:30Z",
    "truncated": false,
    "warnings": []
  }
}
```

| Field | Meaning |
|---|---|
| `api_version` | HTTP/MCP API version (`v1`). |
| `schema_version` | Response-structure version (`1.0`). Independent of `service_version`. |
| `schema_id` | Stable response schema id for this tool (`incidentflow.<tool>.response`). |
| `status` | The overall call result: `success` or `error`. |
| `request_id` | Correlation id (`req_...`), also usable in logs/traces. |
| `data` | Tool-specific payload on success; `null` on error. |
| `error` | `null` on success; the error object on error. |
| `meta` | `generated_at`, `truncated`, and `warnings[]`. |

## Error Object

```json
{
  "status": "error",
  "data": null,
  "error": {
    "code": "INVALID_ARGUMENT",
    "message": "Invalid job_id format",
    "retryable": false,
    "details": { "field": "job_id", "expected": "uuid" }
  }
}
```

Every error uses one of the ten canonical [error codes](#canonical-error-codes).
The **same code** appears in:

- `structuredContent.error.code`;
- the MCP `isError` outcome (`isError=true` for every tool error);
- application logs (`record_tool_failure`);
- metrics / traces.

There is never a case where the client sees `INVALID_ARGUMENT` while middleware
records `TOOL_ERROR`.

## Canonical Error Codes

| Code | Default `retryable` | Typical cause |
|---|---|---|
| `INVALID_ARGUMENT` | false | bad/rejected tool arguments (incl. schema validation) |
| `UNAUTHENTICATED` | false | missing/invalid credentials (401) |
| `PERMISSION_DENIED` | false | authenticated but not allowed (403) |
| `NOT_FOUND` | false | resource does not exist (404) |
| `CONFLICT` | false | state conflict (409) |
| `RATE_LIMITED` | true | upstream/gateway rate limit (429) |
| `INTEGRATION_UNAVAILABLE` | true | integration not connected / unreachable |
| `UPSTREAM_ERROR` | true | upstream 5xx or transport error |
| `TIMEOUT` | true | upstream timeout |
| `INTERNAL_ERROR` | false | unexpected server-side failure |

Codes are defined once in `incidentflow_mcp.tools.contracts.ErrorCode`. Exception
→ code mapping lives in `incidentflow_mcp.mcp.errors.map_exception`.

## Where the contract is enforced

- **Builders** — `success_envelope` / `error_envelope` in `tools/contracts.py`.
- **Wrapper** — `mcp/compatibility/fastmcp_contracts.py` wraps every tool result
  (a raw handler dict becomes `data`; exceptions and inline `tool_error` signals
  become error envelopes with `isError=true`).
- **Output schemas** — each tool publishes a precise inline JSON Schema
  (`build_output_schema`) instead of a generic `{additionalProperties: true}`
  object. The low-level MCP server validates success `structuredContent` against it.

## Field-naming rules (normalization)

- The **call result** is always `status` (`success` / `error`) at the envelope level.
- **Integration state** is `healthy: bool` inside `data` (e.g. `k8s_connection_health`,
  `argocd_connection_health`) — never a second `ok` / `agent_online` field.
- Domain-specific outcomes (e.g. the external-status provider check) use a distinct
  name such as `check_status`, never `execution_status` overloaded against `status`.
- Tool-specific payload is always inside `data`, never at the top level.

## Data schemas — Pydantic-first, 100% coverage

Every operational and meta tool has its **own** `data` schema; there is no shared
blanket schema and no silent generic fallback (a coverage test,
`tests/test_schema_coverage.py`, fails if a tool is added without a model).

Schemas are generated from Pydantic v2 models in
`incidentflow_mcp.tools.output_models` via `model_json_schema(mode="serialization")`
— so `format: date-time`, `additionalProperties: false`, nullable `anyOf`, and
`required` are derived from the model, never hand-maintained. `TOOL_OUTPUT_MODELS`
is the registry; a raw `oneOf` schema is used for `external_status_check`, and
`slack_alert_thread` is a union of its summary and raw shapes.

Every tool's `data` schema is **strict** (`extra="forbid"` →
`additionalProperties: false`), reported per tool as `schema_mode` in
`incidentflow_capabilities` and aggregated there as `contract_coverage` (41/41,
38/38 operational, since 2026-12-01).

Tools that pass a platform-api or Kubernetes agent body through (Kubernetes, Argo
CD, Grafana, knowledge search/get) declare every top-level field they can emit
**and** an `extensions` object. The MCP SDK validates `structuredContent` against
`outputSchema` in every environment, so an unknown upstream field would fail the
call; the contract wrapper (`quarantine_unknown_fields`) moves such a field under
`extensions` and logs `mcp_output_contract_drift tool=… field=…` once per tool and
field. An `extensions` key in a response means the contract needs a new field.
Nested items (pods, applications, series, dashboard JSON) stay opaque objects.

`tests/test_live_contract_fixtures.py` replays trimmed DEV payloads
(`tests/fixtures/live_dev_responses_2026-12-01.json`) through that post-processing
and requires each one to validate with nothing left in `extensions`.

`incidentflow_status.data.server` names its versions distinctly from the envelope
(`current_api_version`, `contract_version`, `supported_api_versions`,
`supported_schema_versions`) so `data` never duplicates or drifts from the
envelope's `api_version` / `schema_version`. `external_status_check.data` uses
`job_status` (job lifecycle) and `check_status` (provider outcome) with a `mode`
discriminator — never a bare `status` colliding with the envelope.

### Strictness and envelope inventory (2026-12-01)

Strict data schemas: **38 of 38** operational tools (100 %), meta tools included. The table lists the
fields of each data model that overlap with envelope concepts, which is where an
AI client can misread a response.

| Tool | Category | Schema | Envelope-like fields in `data` |
|---|---|---|---|
| `argocd_analyze_application` | argocd | strict | truncated, warnings |
| `argocd_connection_health` | argocd | strict | truncated, warnings |
| `argocd_find_recent_deployments` | argocd | strict | truncated, warnings |
| `argocd_get_application` | argocd | strict | truncated, warnings |
| `argocd_get_application_diff` | argocd | strict | truncated, warnings |
| `argocd_get_application_resources` | argocd | strict | truncated, warnings |
| `argocd_list_applications` | argocd | strict | truncated, warnings |
| `analyze_dashboard_health` | grafana_prometheus | strict | — |
| `grafana_connection_health` | grafana_prometheus | strict | ok, status, truncated, warnings |
| `grafana_get_dashboard` | grafana_prometheus | strict | — |
| `grafana_get_panel_view` | grafana_prometheus | strict | data, warnings |
| `grafana_list_dashboards` | grafana_prometheus | strict | returned |
| `grafana_metrics_query` | grafana_prometheus | strict | — |
| `investigation_continue` | investigations | strict | — |
| `investigation_get` | investigations | strict | status |
| `investigation_list` | investigations | strict | items |
| `investigation_recheck` | investigations | strict | — |
| `integration_guide` | knowledge | strict | status, warnings |
| `knowledge_get` | knowledge | strict | — |
| `knowledge_upsert` | knowledge | strict | — |
| `private_knowledge_search` | knowledge | strict | results, total |
| `public_knowledge_search` | knowledge | strict | results, total |
| `k8s_connection_health` | kubernetes | strict | status, warnings |
| `k8s_get_pod_logs` | kubernetes | strict | count/total, error, status, truncated, warnings, data (v1 alias) |
| `k8s_inspect_pod` | kubernetes | strict | data, status |
| `k8s_list_deployments` | kubernetes | strict | count/total, error, status, truncated, warnings, data (v1 alias) |
| `k8s_list_events` | kubernetes | strict | count/total, error, status, truncated, warnings, data (v1 alias) |
| `k8s_list_namespaces` | kubernetes | strict | error, status, data (v1 alias) |
| `k8s_list_pods` | kubernetes | strict | count/total, error, status, truncated, warnings, data (v1 alias) |
| `k8s_list_services` | kubernetes | strict | count/total, error, status, truncated, warnings, data (v1 alias) |
| `k8s_overview` | kubernetes | strict | status |
| `k8s_workload` | kubernetes | strict | data, status |
| `logs_list_sources` | logs | strict | — |
| `logs_query` | logs | strict | truncated, warnings |
| `incidentflow_capabilities` | meta | strict | total |
| `incidentflow_integrations_status` | meta | strict | — |
| `incidentflow_status` | meta | strict | — |
| `correlate_alerts` | slack_incidents | strict | — |
| `external_status_check` | slack_incidents | strict | errors |
| `incident_summary` | slack_incidents | strict | error, status |
| `slack_alert_thread` | slack_incidents | strict | — |
| `slack_alerts_list` | slack_incidents | strict | returned |

How to read the overlapping fields:

- The envelope `status` is the outcome of the **tool call**. A failed call is
  always `status: "error"` with `isError: true`; failures are never returned as
  success data.
- In the direct Kubernetes agent tools (`k8s_list_*`, `k8s_get_pod_logs`,
  `k8s_list_namespaces`) `data.status` is the **agent command** state and is
  always `succeeded` on a success envelope (a failed command is hoisted into an
  error envelope); `data.error` is then `null`. The observed health of a
  workload lives in resource fields (`phase`, `ready`, `cluster_health`), never in
  `status`. These fields stay for API v1 compatibility.
- **Kubernetes resource fields are top level** (2026-12-01): `data.namespaces`,
  `data.pods`, `data.events`, `data.lines`, `data.rollout`, … for
  `k8s_list_*`, `k8s_get_pod_logs`, `k8s_inspect_pod` and `k8s_workload`. v1
  returned them one level deeper (`data.data.namespaces`). Update consumers to
  the canonical fields. Pod health status is now `data.pod_status` and the
  command status remains `data.status`. Compact logs use zero-based
  `highlighted_line_indices` into `lines`. Highlights outside the returned tail
  are in `earlier_highlights`.
- `grafana_connection_health.ok` / `status` and `k8s_connection_health.status`
  describe the integration's health, not the call.
- Collections use `returned` for the size of the list in this response and
  `total` for the size before limits (`argocd_list_applications`,
  `grafana_list_dashboards`, knowledge search). `results` (knowledge search) and
  `items` (investigations) are kept as published names.

### Knowledge document ids (2026-12-01)

`knowledge_get`, `private_knowledge_search` (each result's `metadata`) and
`knowledge_upsert` use one id contract:

| Field | Meaning |
|---|---|
| `document_id` | **Canonical.** Stable id given to (or derived by) `knowledge_upsert`, e.g. `knowledge-my-title`. Use it for `knowledge_get` and re-saves. |
| `knowledge_id` | v1 alias of `document_id`; always the same value. |
| `ui_id` | UUID of the entry in the web UI (`null` when not known). |
| `entry_id` | v1 alias of `ui_id`; always the same value. |
| `point_id` | Vector point id. |

A point written by an old Platform API version may have no entry row: then
`ui_id`/`entry_id` are `null`, `knowledge_get` still finds it by `document_id`,
`point_id` or title (read from the vector store), but the web UI and
`incidentflow knowledge get` cannot open it. Platform API
`scripts.backfill_knowledge_entries` gives such points entry rows
(incidentflow-platform `services/platform-api/docs/knowledge-backfill.ru.md`).
The public `GET /api/v1/knowledge/{entry_id}` (CLI `knowledge get`) accepts the
UUID, the `document_id` or the exact title; an ambiguous id or title is a 409
listing the candidate UUIDs.

`knowledge_upsert` also keeps `id` (v1 name of `document_id`). A successful
write or unchanged re-save returns `persistence_state: "committed"` and
`indexing_state: "indexed"` after PostgreSQL commits and Qdrant acknowledges the
current point. Dry runs return `not_written` and `not_indexed` after local
validation. Older Platform API versions can omit these states and the UI UUID.

### Knowledge search scores and write timings

Each search hit can include `match_type`, `matched_fields`, and `score_type`.
For example, an exact document ID match returns
`{"score": 2.5, "match_type": "exact", "matched_fields": ["document_id"], "score_type": "ranking"}`.
Exact and keyword scores are ranking weights. Semantic hits use
`score_type: "cosine_similarity"` and have no matched fields. Neither score is
a probability. Older Platform API versions may omit the metadata.

When available, `knowledge_upsert` returns Platform API timings in
`timings_ms`. `persistence` covers PostgreSQL write and commit or rollback,
`embedding` covers vector generation, and `qdrant_indexing` covers index
preparation and the point write. `qdrant_snapshot` describes the previous
point read on update. `precheck` covers the initial document lookup, and
`total` includes the remaining Platform API work. Skipped phases are omitted.
Prometheus records the same phases in `incidentflow_platform_api_knowledge_upsert_phase_duration_seconds`.

### Grafana

- Metrics and dashboard analysis expose `dataset` for queried source series,
  numeric samples, explicit nulls, invalid values and invalid timestamps.
  `series_returned` counts the returned collection. Compact mode summarizes
  series without numeric samples in `empty_series`. Successful queries with
  zero numeric samples set `no_data: true`, including queries with zero source series.
- Panel views report source counts in `query.dataset` and numeric display
  points in `query.numericSamplesReturned`. `samplesReturned` counts timestamp
  rows. `seriesTruncated`, `targetsSkipped` and `downsampled` identify display
  and query limits. Nulls and invalid values at valid timestamps render as gaps.
  `inferredGaps` counts breaks inserted when the source skipped expected steps.
  Sampling can reduce the number of displayed gaps.
- With `include_queries=true` each PromQL expression is returned once, in
  `panel_queries`; the matching panel target keeps its `refId` and
  `expr_ref: "panel_queries"` instead of a second copy of `expr`.
- Compact `analyze_dashboard_health` keeps the whole analyzed window: each
  series is reduced to `max_points` by largest |value| per time bucket, with
  its first and last sample (2026-12-16; before, it kept the latest 120 samples
  and a 6h window lost its first ~4 hours). It also keeps about 600 samples in
  the whole response (before, 5 panels returned ~100 KB). A series whose
  values are all equal always keeps only its first and last sample and gets
  `flat: true`, also when the response is under budget.
- Compact mode sends `panel_limit` to platform-api, which runs only those panel
  queries and reports `panel_queries_total`; MCP returns it as `panels_total`
  (2026-12-16: all 62 queries of a dashboard ran to return 5, hitting the 30 s
  tool deadline). Full mode still analyzes every panel.
- A dashboard that Grafana cannot serve in time is a 503
  (`grafana_unavailable`, reason `timeout` / `http_<status>`) and a missing one
  a 404, not an HTTP 500. Panel query failures name the cause even when the
  exception has no text (`query failed: ReadTimeout`).
- Anomalies say `spike:` for rises and `dip:` for drops. Panel views annotate
  rises only (a 0 at the start of a busy series is not a spike).
  Other series are reduced to an equal share by largest |value| per time
  bucket, so spikes and the time span survive. Reduced series carry
  `samples_total` / `samples_returned` / `samples_truncated`, and
  `analysis_window.point_reduction.samples` says "bucket max". Anomalies are
  still computed by platform-api on every point before any reduction.
- Panel views never apply the dashboard's saved `namespace` (2026-12-16; a DEV
  workspace got an empty view for the saved `incidentflow-prod`). It is
  replaced by the single allowed namespace, or every namespace is shown with a
  warning "dashboard default namespace=… was not applied". A
  `variables.namespace` passed by the caller always wins (and is still
  guarded).

### Argo CD (2026-12-16)

All Argo CD tools are read-only and call platform-api `/internal/mcp/argocd/*`.

- `argocd_get_application_diff` (new): changed resources and fields from Argo
  CD's own comparison (`managed-resources`: normalized live vs predicted/target
  state). `data.summary` counts every analyzed resource (`analyzed`, `changed`,
  `modified`, `missing`, `extra`, `prune_required`, `hooks_skipped`,
  `changed_by_kind`) before limits; `data.resources[]` is sorted problems first
  (missing, modified, extra) and each item has `change_type`, `sync_status`,
  `health_status`, `requires_pruning` and `field_changes[{path, change, live,
  desired, redacted}]`. Compact: 20 resources, 20 fields each, 48 KB; full:
  200 / 100 / 256 KB. `data.truncation` says what was cut. Values are redacted
  in platform-api (Secret/ConfigMap data, sensitive keys/env/annotations,
  tokens, PEM, JWT). Against a platform-api without the route the tool returns
  `INTEGRATION_UNAVAILABLE` ("platform-api must be upgraded first").
- `argocd_get_application_resources`: `sync_status` comes from
  `status.resources` (the resource tree has none): `Synced` / `OutOfSync` for
  managed resources, `NotApplicable` for children and orphans, `Unknown` when
  Argo CD did not say. New `management` (managed / child / orphaned / unknown),
  `parent`, `live`. `data.summary` covers all resources before the limit;
  problems are returned first. `status` is the v1 alias of `sync_status`.
- `argocd_analyze_application`: `out_of_sync_resources`, `missing_resources`,
  `prune_required`, `changed_resources` (from the compact diff), `revisions`
  (`compared` vs `last_deployed`), `cause{established, category, explanation,
  evidence}` — `established` is true only for proven runtime drift or a
  desired-state change; `data_gaps` lists reads that failed.
- `argocd_get_application`: `revisions`, `sync_policy`, `reconciled_at`,
  `multi_source`; `include` sections come from one read; `last_operation`
  carries `current_sync_status` so a Succeeded operation is never read as
  "in sync now"; compact mode references the history entry instead of
  repeating it.
- `argocd_find_recent_deployments`: `mode` `latest` (default) or `history`
  with `since`, `until`, `application`, `cursor`; `data.next_cursor`. Against
  an older platform-api, history filters are ignored with a warning.
- `argocd_connection_health`: checks are `ok` / `failed` / `skipped` /
  `warning` / `unknown`; adds `resource_tree_permission`, `diff_permission`,
  `projects_permission` and `capabilities.diff.available`.
- Errors: 401 → `INTEGRATION_UNAVAILABLE`, 403 (also nonexistent app, kept
  ambiguous) → `PERMISSION_DENIED`, 404 → `NOT_FOUND`, 429 → `RATE_LIMITED`,
  timeout → `TIMEOUT`, 5xx / malformed / too large → `UPSTREAM_ERROR`.
  A malformed platform-api response is `UPSTREAM_ERROR`, never
  `INVALID_ARGUMENT`. `error.code` and the recorded failure code are the same.
- Metric `incidentflow_mcp_tool_response_bytes{tool}`; platform-api adds
  `incidentflow_platform_api_argocd_upstream_duration_seconds{operation,outcome}`,
  `incidentflow_platform_api_argocd_upstream_response_bytes{operation}` and
  `incidentflow_platform_api_argocd_mcp_resources_analyzed{operation}`.

### Logs

- `INVALID_ARGUMENT` for a time range names the cause after the colon: no
  UTC offset, `start` not before `end`, `end` in the future (with the server's
  current time), or a range beyond the source lookback (with the allowed
  seconds).

## Production rollout checks

Deploy Platform API first so knowledge writes return both identifiers and
persistence states. Verify a write in a test workspace, an unchanged re-save, a
get by document ID and UI UUID, and retrieval by an identifier in the Markdown.
Check the returned text hash against the saved Markdown. Run the identifier
backfill for one workspace at a time from the Platform API directory. The first
command previews eligible points and the second applies the scoped update.

```bash
uv run python scripts/backfill_memory_types.py --identifier-workspace "$WORKSPACE_ID"
uv run python scripts/backfill_memory_types.py --identifier-workspace "$WORKSPACE_ID" --apply
uv run python scripts/benchmark_knowledge_retrieval.py
```

Roll the MCP replicas as a group or drain old replicas before admitting traffic
through the new ones. The old Redis counters and the new per-call leases use
different key formats. Mixed builds enforce separate slot limits. Verify the
registered tool count and strict schemas, then verify consumers read canonical
Kubernetes fields. Remove `MCP_K8S_LEGACY_NESTED_DATA` from deployment overrides
and local dotenv files. Verify a Grafana zero-value series, an all-gap series,
and a capped panel. Roll back to the previous MCP image if a consumer cannot
migrate. Reverting the Platform API build leaves the added keyword payloads inert.

An optional `HTTP_CONCURRENCY_LIMIT` caps transport connections and tasks per
Uvicorn process. The Redis admission limit is per tool and per configured
identity bucket (principal by default, workspace when the authenticated bucket
scope is `workspace`). The queue limit covers admission, and the execution
deadline starts after admission. Transport adds a five-second response grace
period. Upstream client timeouts continue to apply inside execution. A
distributed admission failure returns retryable `INTEGRATION_UNAVAILABLE`.
Monitor `incidentflow_mcp_tool_execution_seconds`, the existing request
duration, queue wait, cancellation, and Redis error metrics.

A stateless `notifications/cancelled` sent in a separate HTTP request has no
session in which to find the running request. Disconnecting the original SSE
stream cancels its polling or synchronous execution. Once a durable job is
admitted, expiry of the MCP polling budget returns its ID and latest known state.
The worker uses the runner role's execution ceiling per attempt and applies the
existing retry and dead-letter policy. Redis stream reclaim waits beyond the
handler ceiling to leave time for result writeback. This is a per-attempt limit.

Verify lease recovery and timing against an isolated Redis with:

```bash
INCIDENTFLOW_TEST_REDIS_URL=redis://127.0.0.1:6379 \
  uv run pytest -qs tests/test_tool_execution_budget.py::test_two_replicas_share_redis_leases
uv run python scripts/benchmark_kubernetes_payloads.py
```

## Configuration policy

| Settings | Current behavior |
|---|---|
| `MCP_OUTPUT_VALIDATION_MODE` | `enforce` in dev/staging and `observe` in production by default. |
| `MCP_STRICT_OUTPUT_VALIDATION` | Compatibility fallback. `true` maps to `enforce`, `false` maps to `off`. The new setting takes precedence. |
| `EXPENSIVE_TOOLS` | Unset uses the registry. A comma-separated value replaces the classification. An empty value disables the extra bucket. |
| `TOOL_TIMEOUT_OVERRIDES` | Comma-separated `tool=seconds` entries. Unknown tool names, duplicate overrides and values outside 1–3,600 seconds fail validation. |
| `TOOL_CONCURRENCY_AUTHENTICATED` / `TOOL_CONCURRENCY_FREE` | Two concurrent executions per tool and authenticated bucket by default. The former alias takes precedence. |
| `TOOL_CONCURRENCY_QUEUE_TIMEOUT_SECONDS` / `TOOL_CONCURRENCY_MAX_QUEUED` | Up to five seconds and eight Redis queue leases per tool and identity bucket. Zero for either setting disables waiting. |
| `RATE_LIMIT_AUTHENTICATED_PER_MIN` / `RATE_LIMIT_FREE_PER_MIN`, `TOOL_LIMIT_AUTHENTICATED_PER_MIN` / `TOOL_LIMIT_FREE_PER_MIN` | Each first alias takes precedence. Rate-limit scopes are `principal`, `workspace` and `ip`. |
| `METRICS_TRUSTED_CIDRS` / `METRICS_TRUSTED_PROXY_CIDRS` | Networks must be valid CIDRs. Forwarded source addresses are used only from configured proxy peers. |

Full validation uses the published Draft 2020-12 response schema, including the
date-time format checker. `observe` records a structured event and increments
`incidentflow_mcp_output_schema_violations_total` with tool and mode. `enforce`
also replaces the invalid response with a structured error. `off` skips the
extra checker. The SDK's structural output check, strict inputs, authorization
and credential redaction apply in every mode.

The registry applies the extra bucket to dashboard analysis, range metrics,
and workload analysis. The same workload tool's rollout-only mode uses the
standard bucket. These buckets govern MCP invocations. Runner timeouts and
durable job deadlines are owned by the worker.

Use the Helm `env` keys for managed settings and keep `extraEnv` for
deployment-specific overrides. Helm already references the existing Redis,
Platform API and OAuth exchange Secret keys. Remove obsolete workspace and
Kubernetes response overrides before rolling the new image. Exercise dev
OAuth, managed PAT, and consumer parsing before production promotion. To
roll back, restore the previous image and its matching configuration together.

## Publication + verification

Schemas and the version/contract block are served over HTTP (unauthenticated,
no secrets):

- `GET /version` — service/contract version block.
- `GET /schemas` — catalog of `{schema_id, url}`.
- `GET /schemas/{schema_id}` — one Draft 2020-12 schema.

Verify a build three ways (version → schemas → real responses validate):

```bash
uv run python scripts/contract_check.py     # in-process, CI-friendly
MCP_URL=… MCP_TOKEN=… bash scripts/contract_check.sh   # curl smoke vs a live server
```

## Regenerating schema files

```bash
uv run python scripts/generate_tool_schemas.py
```

Writes `schemas/tools/incidentflow.common.error.schema.json`,
`schemas/tools/incidentflow.common.envelope.schema.json`, and one
`incidentflow.<tool>.response.schema.json` per registered tool.

### DEV re-audit fixes (2026-12-17)

- `slack_alerts_list`: a grouped Grafana notification is split into one alert per
  block (`alert_id` gets a `-N` suffix). Each block has its own `status`
  (`resolved` when it has an `Ended` line) and `ended_at`. The fingerprint
  includes cluster, `labels.environment`, namespace, workload or pod,
  `labels.node`, and a hash of the instance address when no node is known.
  Alerts on different nodes are no longer merged. The raw instance address
  appears only with `include_raw`.
- `incident_summary`: an id that is not a UUID returns `INVALID_ARGUMENT`, and a
  UUID that is not an incident returns `NOT_FOUND`. Both messages say that
  knowledge-search ids are read with `knowledge_get`. Knowledge results add
  `metadata.incidentflow_incident_id` (a UUID or `null`) and
  `metadata.incident_summary_supported`.
- `logs_query`: an empty result for a `cluster`, `namespace` or `service` value
  that is absent from the source adds a warning listing known values, closest
  first (e.g. `incidentflow-platform-api` for `platform-api`). Values outside
  the source's scope policy are never listed.
- Argo CD: a 403 for an application missing from the token's own list is
  `NOT_FOUND` (`APPLICATION_NOT_FOUND`, `details.argocd_http_status: 403`). A
  listed application with a 403 stays `PERMISSION_DENIED`. Rejected arguments
  (HTTP 400/422) carry the upstream message without the "Upstream request
  failed" prefix.
- Transport rate limit: `tools/call` and protocol requests (`initialize`,
  `tools/list`, notifications) use separate buckets with the same limit, so a
  tool burst cannot starve the session. A sidecar connection-reset 503 from
  platform-api is retried once. `UVICORN_TIMEOUT_KEEP_ALIVE_SECONDS`
  (default 3700) outlives the Envoy idle timeout.
- `k8s_connection_health`: `get_logs` is probed on a running pod from up to
  five more visible namespaces when the first one has no pods.
