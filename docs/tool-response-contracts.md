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
  returned them one level deeper (`data.data.namespaces`). That nested object is
  still returned as a **deprecated alias** under `data.data` while
  `MCP_K8S_LEGACY_NESTED_DATA=true` (default in v1; removed in v2). An inner key
  that clashes with a different top-level value (for example the pod `status`
  object of `k8s_inspect_pod` next to the call-level `status`) keeps the
  top-level value and stays under `data.data` even with the alias turned off.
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

`knowledge_upsert` also keeps `id` (v1 name of `document_id`). Before this,
`knowledge_get` reported the UI UUID as `document_id` and `null` as
`knowledge_id`, while search reported the slug for both.

### Grafana

- Series that have no samples in the window (Prometheus drops NaN steps, e.g.
  `histogram_quantile` on idle labels) are not returned in `series`; they are
  counted in `empty_series` (`count`, first 10 `labels`) with a warning, and
  `no_data: true` is set when every matched series is empty.
- With `include_queries=true` each PromQL expression is returned once, in
  `panel_queries`; the matching panel target keeps its `refId` and
  `expr_ref: "panel_queries"` instead of a second copy of `expr`.

## Runtime output validation

- `format: date-time` is **not** enforced by the MCP SDK's structured-output
  validation (the low-level server validates without a format checker). It is
  enforced by our own validators: the dev/CI runtime check and the contract tests.
- Setting `MCP_STRICT_OUTPUT_VALIDATION` (default: on outside production, off in
  production) makes the tool wrapper validate every success envelope against its
  published schema with a date-time format checker and fail loud on drift. Prod
  skips this extra check. The MCP SDK's own `outputSchema` check runs
  everywhere; unknown upstream top-level fields are moved to `extensions` first
  (see above), so they never fail a live call.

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
