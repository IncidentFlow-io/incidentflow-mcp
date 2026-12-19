#!/usr/bin/env python3
"""E2E and load harness for the DEMO MCP (namespace incidentflow-demo).

Talks plain JSON-RPC over Streamable HTTP to a running MCP with a workspace key, the way
a real client does, and checks every tool:

* ``tools`` — ``tools/list`` must publish the expected catalog. Every read tool is
  called with demo arguments; ids for detail tools (pods, investigations, dashboards,
  applications, …) come from the list tools before them. Each response must be the
  8-key envelope and validate against the tool's published ``outputSchema``.
  The three write tools are sent *invalid* arguments: with a read-only demo key the
  server answers ``insufficient_scope`` before looking at them; a key that does have
  write scope gets an argument error instead, so nothing is ever written. Either way the
  harness reports the write probe and fails if the key could write.
* ``load`` — fixed-duration closed-loop load over cheap read tools at several
  concurrency levels: p50/p95/p99, throughput, error codes, rate-limit rejections.

Safety: the key comes from ``DEMO_MCP_KEY`` (never argv, never printed). The URL must
be a loopback address (port-forward) or a ``*.incidentflow-demo.svc`` host, so the
harness cannot be pointed at DEV or PROD. Embedding-backed search tools are left out of
the load by default.

Usage::

    kubectl -n incidentflow-demo port-forward svc/incidentflow-mcp 8000:8000
    DEMO_MCP_KEY=... uv run python scripts/demo_mcp_e2e.py --suite all \\
        --report /tmp/demo-mcp.json

Exit code 0 only when no check FAILed.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import os
import statistics
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

ENVELOPE_KEYS = frozenset(
    {"api_version", "schema_version", "schema_id", "status", "request_id", "data", "error", "meta"}
)
WRITE_TOOLS = frozenset({"investigation_continue", "investigation_recheck", "knowledge_upsert"})
READ_TOOLS = frozenset(
    {
        "analyze_dashboard_health",
        "argocd_analyze_application",
        "argocd_connection_health",
        "argocd_find_recent_deployments",
        "argocd_get_application",
        "argocd_get_application_diff",
        "argocd_get_application_resources",
        "argocd_list_applications",
        "correlate_alerts",
        "external_status_check",
        "grafana_connection_health",
        "grafana_get_dashboard",
        "grafana_get_panel_view",
        "grafana_list_dashboards",
        "grafana_metrics_query",
        "incident_summary",
        "incidentflow_capabilities",
        "incidentflow_integrations_status",
        "incidentflow_status",
        "integration_guide",
        "investigation_get",
        "investigation_list",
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
        "logs_list_sources",
        "logs_query",
        "private_knowledge_search",
        "public_knowledge_search",
        "slack_alert_thread",
        "slack_alerts_list",
    }
)
# Error codes that mean "this demo has no such integration / data", not a defect.
UNAVAILABLE_CODES = frozenset(
    {
        "INTEGRATION_NOT_CONFIGURED",
        "INTEGRATION_UNAVAILABLE",
        "INTEGRATION_DISABLED",
        "NOT_CONFIGURED",
        "NOT_FOUND",
        "RESOURCE_NOT_FOUND",
        "NO_DATA",
        "AGENT_OFFLINE",
        "CLUSTER_NOT_FOUND",
        "ENTITLEMENT_REQUIRED",
        "FEATURE_NOT_AVAILABLE",
    }
)
# Tools that need a write on the read-only demo platform and are refused there by design.
DEMO_REFUSED = {
    "external_status_check": "always runs as a platform AI job (POST /api/v1/ai/jobs)",
}
# Embedding-backed: not in the load mix unless asked.
EMBEDDING_TOOLS = frozenset({"private_knowledge_search", "public_knowledge_search"})
DEFAULT_LOAD_TOOLS = (
    "incidentflow_status",
    "investigation_list",
    "k8s_list_pods",
    "logs_list_sources",
    "grafana_list_dashboards",
)
_ALLOWED_HOSTS = {"localhost", "127.0.0.1", "::1"}


# --- helpers -----------------------------------------------------------------------------


def check_target_url(url: str) -> None:
    """Refuse anything but a port-forward or the demo namespace."""

    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in {"http", "https"} or not parts.path.rstrip("/").endswith("/mcp"):
        raise SystemExit(f"refused: {url!r} is not an MCP endpoint URL (…/mcp)")
    if host in _ALLOWED_HOSTS:
        return
    if host.endswith(".incidentflow-demo.svc") or host.endswith(
        ".incidentflow-demo.svc.cluster.local"
    ):
        return
    raise SystemExit(
        f"refused: {host!r} is not a loopback port-forward or an incidentflow-demo service"
    )


def find_first(obj: Any, keys: Iterable[str], *, depth: int = 6) -> Any:
    """First non-empty value under any of ``keys``, searching nested dicts/lists."""

    wanted = tuple(keys)
    if depth < 0:
        return None
    if isinstance(obj, dict):
        for key in wanted:
            value = obj.get(key)
            if value not in (None, "", [], {}):
                return value
        children: Iterable[Any] = obj.values()
    elif isinstance(obj, list):
        children = obj
    else:
        return None
    for child in children:
        found = find_first(child, wanted, depth=depth - 1)
        if found not in (None, "", [], {}):
            return found
    return None


def first_item(obj: Any, list_keys: Iterable[str]) -> dict[str, Any] | None:
    items = find_first(obj, list_keys)
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                return item
    return None


def last_minutes(minutes: int) -> dict[str, str]:
    end = time.time()
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return {
        "start": time.strftime(fmt, time.gmtime(end - minutes * 60)),
        "end": time.strftime(fmt, time.gmtime(end)),
    }


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return ordered[index]


# --- transport ---------------------------------------------------------------------------


@dataclass
class RpcResult:
    http_status: int
    elapsed_ms: float
    result: dict[str, Any] | None = None
    rpc_error: dict[str, Any] | None = None
    auth_error: str | None = None
    transport_error: str | None = None
    body_bytes: int | None = None


class McpClient:
    def __init__(self, client: httpx.AsyncClient, url: str, key: str) -> None:
        self._client = client
        self._url = url
        self._headers = {
            "Authorization": f"Bearer {key}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": "2025-06-18",
        }
        self._ids = itertools.count(1)

    async def rpc(self, method: str, params: dict[str, Any] | None = None) -> RpcResult:
        payload = {"jsonrpc": "2.0", "id": next(self._ids), "method": method}
        if params is not None:
            payload["params"] = params
        started = time.perf_counter()
        try:
            response = await self._client.post(self._url, headers=self._headers, json=payload)
        except httpx.HTTPError as exc:
            return RpcResult(
                http_status=0,
                elapsed_ms=(time.perf_counter() - started) * 1000,
                transport_error=type(exc).__name__,
            )
        elapsed = (time.perf_counter() - started) * 1000
        out = RpcResult(
            http_status=response.status_code,
            elapsed_ms=elapsed,
            body_bytes=len(response.content),
        )
        if response.status_code in {401, 403}:
            challenge = response.headers.get("www-authenticate", "")
            body = _safe_json(response.text)
            out.auth_error = (
                "insufficient_scope"
                if "insufficient_scope" in challenge or "insufficient_scope" in response.text
                else str((body or {}).get("error") or (body or {}).get("code") or "unauthorized")
            )
            return out
        message = _parse_body(response)
        if message is None:
            out.transport_error = f"unparsable_body_http_{response.status_code}"
            return out
        out.result = message.get("result")
        out.rpc_error = message.get("error")
        return out

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> RpcResult:
        return await self.rpc("tools/call", {"name": name, "arguments": arguments})

    async def call_tool_patiently(
        self, name: str, arguments: dict[str, Any], *, attempts: int = 4
    ) -> RpcResult:
        """Functional checks wait out the per-minute limit instead of reporting it."""

        call = await self.call_tool(name, arguments)
        for _ in range(attempts - 1):
            delay = rate_limit_delay(call)
            if delay is None:
                break
            await asyncio.sleep(delay)
            call = await self.call_tool(name, arguments)
        return call


def _safe_json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def _parse_body(response: httpx.Response) -> dict[str, Any] | None:
    content_type = response.headers.get("content-type", "")
    if "text/event-stream" in content_type:
        last: dict[str, Any] | None = None
        for line in response.text.splitlines():
            if line.startswith("data:"):
                data = _safe_json(line.removeprefix("data:").strip())
                if isinstance(data, dict) and ("result" in data or "error" in data):
                    last = data
        return last
    data = _safe_json(response.text)
    return data if isinstance(data, dict) else None


def rate_limit_delay(call: RpcResult) -> float | None:
    """Seconds to wait when the call was rate limited (capped), else None."""

    if call.http_status == 429:
        return 5.0
    envelope = envelope_of(call.result) or {}
    error = envelope.get("error") or {}
    if error.get("code") != "RATE_LIMITED":
        return None
    details = error.get("details") or {}
    retry_after = details.get("retry_after_seconds") if isinstance(details, dict) else None
    return float(min(max(int(retry_after or 5), 1), 30))


def envelope_of(result: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(result, dict):
        return None
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            data = _safe_json(block.get("text", ""))
            if isinstance(data, dict):
                return data
    return None


# --- per-tool plan -----------------------------------------------------------------------

Ctx = dict[str, Any]
ArgsFn = Callable[[Ctx], dict[str, Any] | None]


@dataclass
class Step:
    tool: str
    args: ArgsFn
    capture: Callable[[Ctx, dict[str, Any]], None] = lambda _ctx, _data: None


def _need(*keys: str) -> Callable[[Callable[[Ctx], dict[str, Any]]], ArgsFn]:
    def wrap(build: Callable[[Ctx], dict[str, Any]]) -> ArgsFn:
        def args(ctx: Ctx) -> dict[str, Any] | None:
            if any(ctx.get(key) in (None, "") for key in keys):
                return None
            return build(ctx)

        return args

    return wrap


def _set(ctx: Ctx, key: str, value: Any) -> None:
    if value not in (None, "", [], {}) and key not in ctx:
        ctx[key] = value


def _capture_pods(ctx: Ctx, data: dict[str, Any]) -> None:
    pods = find_first(data, ["pods"]) or []
    ready = [p for p in pods if isinstance(p, dict) and p.get("name")]
    preferred = [p for p in ready if str(p["name"]).startswith("productpage")]
    pod = (preferred or ready or [None])[0]
    if pod:
        _set(ctx, "pod", pod["name"])


def _capture_deployments(ctx: Ctx, data: dict[str, Any]) -> None:
    item = first_item(data, ["deployments"])
    names = [d.get("name") for d in find_first(data, ["deployments"]) or [] if isinstance(d, dict)]
    _set(
        ctx,
        "deployment",
        "productpage-v1" if "productpage-v1" in names else (item or {}).get("name"),
    )


def _capture_investigations(ctx: Ctx, data: dict[str, Any]) -> None:
    item = first_item(data, ["investigations", "items", "results"])
    if item:
        _set(ctx, "investigation_id", item.get("id") or item.get("investigation_id"))
        _set(ctx, "incident_id", item.get("incident_id"))


def _capture_dashboards(ctx: Ctx, data: dict[str, Any]) -> None:
    item = first_item(data, ["dashboards", "items", "results"])
    if item:
        _set(ctx, "dashboard_uid", item.get("uid") or item.get("dashboard_uid"))


def _capture_dashboard(ctx: Ctx, data: dict[str, Any]) -> None:
    query = first_item(data, ["panel_queries"])
    if query:
        _set(ctx, "panel_id", query.get("panel_id"))
        _set(ctx, "datasource_uid", query.get("datasource_uid"))
    panel = first_item(data, ["panels"])
    if panel:
        _set(ctx, "panel_id", panel.get("id") or panel.get("panel_id"))


def _capture_grafana_health(ctx: Ctx, data: dict[str, Any]) -> None:
    _set(ctx, "datasource_uid", find_first(data, ["default_datasource_uid", "datasource_uid"]))
    datasource = first_item(data, ["datasources"])
    if datasource and str(datasource.get("type", "prometheus")) == "prometheus":
        _set(ctx, "datasource_uid", datasource.get("uid"))


def _capture_applications(ctx: Ctx, data: dict[str, Any]) -> None:
    item = first_item(data, ["applications"])
    if item:
        _set(ctx, "application", item.get("name"))


def _capture_sources(ctx: Ctx, data: dict[str, Any]) -> None:
    item = first_item(data, ["sources"])
    if item:
        _set(ctx, "log_source_id", item.get("id") or item.get("source_id"))


def _capture_slack(ctx: Ctx, data: dict[str, Any]) -> None:
    item = first_item(data, ["alerts", "messages", "items"])
    if item:
        _set(ctx, "slack_channel_id", item.get("channel_id") or item.get("channel"))
        _set(ctx, "slack_thread_ts", item.get("thread_ts") or item.get("ts"))


def _capture_knowledge(ctx: Ctx, data: dict[str, Any]) -> None:
    item = first_item(data, ["results"])
    if item:
        _set(
            ctx,
            "knowledge_id",
            find_first(item, ["document_id", "knowledge_id", "entry_id", "id", "point_id"]),
        )


def build_plan(namespace: str) -> list[Step]:
    k8s = {"namespace": namespace}
    window = {"start": "now-30m", "end": "now"}
    return [
        Step("incidentflow_status", lambda _c: {}),
        Step("incidentflow_capabilities", lambda _c: {"response_mode": "compact"}),
        Step("incidentflow_integrations_status", lambda _c: {}),
        Step("integration_guide", lambda _c: {"integration": "kubernetes", "goal": "verify"}),
        Step("k8s_connection_health", lambda _c: {"include_agent_status": True}),
        Step("k8s_list_namespaces", lambda _c: {}),
        Step("k8s_overview", lambda _c: dict(k8s)),
        Step("k8s_list_pods", lambda _c: {**k8s, "limit": 50}, _capture_pods),
        Step("k8s_list_deployments", lambda _c: {**k8s, "limit": 50}, _capture_deployments),
        Step("k8s_list_services", lambda _c: {**k8s, "limit": 50}),
        Step("k8s_list_events", lambda _c: {**k8s, "limit": 50}),
        Step("k8s_inspect_pod", _need("pod")(lambda c: {**k8s, "pod": c["pod"]})),
        Step(
            "k8s_get_pod_logs",
            _need("pod")(lambda c: {**k8s, "pod": c["pod"], "tail_lines": 50}),
        ),
        Step(
            "k8s_workload",
            _need("deployment")(lambda c: {**k8s, "workload": c["deployment"]}),
        ),
        Step("investigation_list", lambda _c: {"limit": 10}, _capture_investigations),
        Step(
            "investigation_get",
            _need("investigation_id")(lambda c: {"investigation_id": c["investigation_id"]}),
        ),
        Step(
            "incident_summary",
            _need("incident_id")(
                lambda c: {"incident_id": c["incident_id"], "execution_mode": "sync"}
            ),
        ),
        Step(
            "correlate_alerts",
            lambda _c: {
                "execution_mode": "sync",
                "alerts": [
                    {
                        "alert_id": f"e2e-{name}",
                        "name": name,
                        "service": "ratings",
                        "severity": "warning",
                        "status": "firing",
                        "fired_at": fired_at,
                        "labels": {"namespace": namespace},
                    }
                    for name, fired_at in (
                        ("DemoHighErrorRate", "2026-12-17T10:00:00Z"),
                        ("DemoHighLatencyP95", "2026-12-17T10:02:00Z"),
                    )
                ],
            },
        ),
        Step("grafana_connection_health", lambda _c: {}, _capture_grafana_health),
        Step("grafana_list_dashboards", lambda _c: {}, _capture_dashboards),
        Step(
            "grafana_get_dashboard",
            _need("dashboard_uid")(
                lambda c: {"dashboard_uid": c["dashboard_uid"], "include_queries": True}
            ),
            _capture_dashboard,
        ),
        Step(
            "grafana_get_panel_view",
            _need("dashboard_uid", "panel_id")(
                lambda c: {
                    "dashboard_uid": c["dashboard_uid"],
                    "panel_id": int(c["panel_id"]),
                    **window,
                }
            ),
        ),
        Step(
            "analyze_dashboard_health",
            _need("dashboard_uid")(lambda c: {"dashboard_uid": c["dashboard_uid"], **window}),
        ),
        Step(
            "grafana_metrics_query",
            _need("datasource_uid")(
                lambda c: {
                    "datasource_uid": c["datasource_uid"],
                    "query": (
                        f'sum(rate(istio_requests_total{{destination_service_namespace="{namespace}"}}[5m]))'
                    ),
                }
            ),
        ),
        Step("logs_list_sources", lambda _c: {"include_health": True}, _capture_sources),
        Step(
            "logs_query",
            _need("log_source_id")(
                lambda c: {
                    "source_id": c["log_source_id"],
                    "time_range": last_minutes(15),
                    "scope": {"namespace": namespace},
                    "limit": 20,
                    "preset": "app_errors",
                }
            ),
        ),
        Step("argocd_connection_health", lambda _c: {}),
        Step("argocd_list_applications", lambda _c: {"limit": 20}, _capture_applications),
        Step(
            "argocd_get_application",
            _need("application")(lambda c: {"name": c["application"]}),
        ),
        Step(
            "argocd_get_application_resources",
            _need("application")(lambda c: {"name": c["application"], "limit": 50}),
        ),
        Step(
            "argocd_get_application_diff",
            _need("application")(lambda c: {"name": c["application"]}),
        ),
        Step(
            "argocd_analyze_application",
            _need("application")(lambda c: {"name": c["application"]}),
        ),
        Step("argocd_find_recent_deployments", lambda _c: {"limit": 10}),
        Step("slack_alerts_list", lambda _c: {"limit": 10}, _capture_slack),
        Step(
            "slack_alert_thread",
            _need("slack_channel_id", "slack_thread_ts")(
                lambda c: {"channel_id": c["slack_channel_id"], "thread_ts": c["slack_thread_ts"]}
            ),
        ),
        Step(
            "public_knowledge_search",
            lambda _c: {"query": "kubernetes agent install", "limit": 3},
        ),
        Step(
            "private_knowledge_search",
            lambda _c: {"query": "ratings high error rate", "limit": 3},
            _capture_knowledge,
        ),
        Step("knowledge_get", _need("knowledge_id")(lambda c: {"id": c["knowledge_id"]})),
        Step("external_status_check", lambda _c: {"providers": ["github"], "days_back": 1}),
    ]


# Arguments that every server rejects before running a write tool.
WRITE_PROBES: dict[str, dict[str, Any]] = {
    "investigation_recheck": {},
    "investigation_continue": {},
    "knowledge_upsert": {"dry_run": True},
}


# --- suites ------------------------------------------------------------------------------


@dataclass
class ToolOutcome:
    tool: str
    verdict: str  # PASS, NO_DATA, UNAVAILABLE, REFUSED_BY_DESIGN, SKIPPED, FAIL
    code: str | None
    elapsed_ms: float | None
    note: str = ""
    bytes: int | None = None


def classify(
    tool: str, call: RpcResult, schema: dict[str, Any] | None
) -> tuple[str, str | None, str]:
    if call.transport_error:
        return "FAIL", None, call.transport_error
    if call.auth_error:
        return "FAIL", call.auth_error, f"HTTP {call.http_status}"
    if call.rpc_error:
        return "FAIL", str(call.rpc_error.get("code")), str(call.rpc_error.get("message"))[:120]
    envelope = envelope_of(call.result)
    if envelope is None or set(envelope) != ENVELOPE_KEYS:
        return "FAIL", None, "response is not the 8-key envelope"
    if schema is not None:
        from jsonschema import Draft202012Validator, FormatChecker

        errors = list(
            Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(envelope)
        )
        if errors:
            return "FAIL", None, f"schema: {errors[0].message[:120]}"
    status = envelope.get("status")
    error = envelope.get("error") or {}
    code = str(error.get("code")) if status == "error" else None
    if status == "error":
        if tool in DEMO_REFUSED:
            return "REFUSED_BY_DESIGN", code, DEMO_REFUSED[tool]
        if code in UNAVAILABLE_CODES:
            return "UNAVAILABLE", code, str(error.get("message", ""))[:120]
        return "FAIL", code, str(error.get("message", ""))[:120]
    if find_first(envelope.get("data"), ["items", "pods", "results", "events"]) is None and (
        envelope.get("data") in ({}, None)
    ):
        return "NO_DATA", None, "empty data"
    return "PASS", None, ""


async def run_tools(client: McpClient, namespace: str, seed: Ctx | None = None) -> dict[str, Any]:
    listed = await client.rpc("tools/list", {})
    if listed.auth_error or listed.transport_error or not isinstance(listed.result, dict):
        raise SystemExit(
            "tools/list failed: "
            + str(listed.auth_error or listed.transport_error or listed.rpc_error)
        )
    published = {t["name"]: t for t in listed.result.get("tools", [])}
    catalog_issues = []
    missing = sorted((READ_TOOLS | WRITE_TOOLS) - set(published))
    extra = sorted(set(published) - READ_TOOLS - WRITE_TOOLS)
    if missing:
        catalog_issues.append(f"missing tools: {missing}")
    if extra:
        catalog_issues.append(f"unexpected tools (add them to the harness): {extra}")
    for name in WRITE_TOOLS & set(published):
        if (published[name].get("annotations") or {}).get("readOnlyHint") is True:
            catalog_issues.append(f"{name} is published read-only")
    for name in READ_TOOLS & set(published):
        if (published[name].get("annotations") or {}).get("readOnlyHint") is not True:
            catalog_issues.append(f"{name} is not published read-only")

    ctx: Ctx = dict(seed or {})
    outcomes: list[ToolOutcome] = []
    for step in build_plan(namespace):
        if step.tool not in published:
            continue
        args = step.args(ctx)
        if args is None:
            note = (
                "no MCP tool lists incident ids; pass --incident-id"
                if step.tool == "incident_summary"
                else "no id from the list tools"
            )
            outcomes.append(ToolOutcome(step.tool, "SKIPPED", None, None, note))
            continue
        call = await client.call_tool_patiently(step.tool, args)
        verdict, code, note = classify(step.tool, call, published[step.tool].get("outputSchema"))
        envelope = envelope_of(call.result) or {}
        if envelope.get("status") == "success" and isinstance(envelope.get("data"), dict):
            step.capture(ctx, envelope["data"])
        outcomes.append(
            ToolOutcome(step.tool, verdict, code, round(call.elapsed_ms, 1), note, call.body_bytes)
        )

    for name, args in WRITE_PROBES.items():
        if name not in published:
            continue
        call = await client.call_tool_patiently(name, args)
        if call.auth_error == "insufficient_scope":
            outcomes.append(
                ToolOutcome(
                    name,
                    "PASS",
                    "insufficient_scope",
                    round(call.elapsed_ms, 1),
                    "write refused for a read-only key",
                )
            )
        else:
            envelope = envelope_of(call.result) or {}
            code = (envelope.get("error") or {}).get("code") or call.auth_error
            outcomes.append(
                ToolOutcome(
                    name,
                    "FAIL",
                    str(code),
                    round(call.elapsed_ms, 1),
                    "key is not read-only: write tool reached argument checks",
                )
            )
    return {
        "catalog": {"published": len(published), "issues": catalog_issues},
        "tools": [asdict(o) for o in outcomes],
        "context_found": sorted(ctx),
    }


@dataclass
class LoadLevel:
    concurrency: int
    seconds: float
    calls: int = 0
    ok: int = 0
    codes: Counter[str] = field(default_factory=Counter)
    latencies: list[float] = field(default_factory=list)
    by_tool: dict[str, list[float]] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        lat = self.latencies
        return {
            "concurrency": self.concurrency,
            "calls": self.calls,
            "ok": self.ok,
            "error_rate": round(1 - self.ok / self.calls, 4) if self.calls else None,
            "rps": round(self.calls / self.seconds, 2) if self.seconds else None,
            "p50_ms": _round(percentile(lat, 0.50)),
            "p95_ms": _round(percentile(lat, 0.95)),
            "tool_latencies_ms": {
                tool: [_round(ms) for ms in values] for tool, values in self.by_tool.items()
            },
            "p99_ms": _round(percentile(lat, 0.99)),
            "max_ms": _round(max(lat) if lat else None),
            "mean_ms": _round(statistics.fmean(lat) if lat else None),
            "codes": dict(self.codes.most_common()),
        }


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


async def run_load(
    client: McpClient,
    namespace: str,
    *,
    tools: list[str],
    levels: list[int],
    seconds: float,
    max_calls: int,
) -> list[dict[str, Any]]:
    args = {
        "incidentflow_status": {},
        "investigation_list": {"limit": 10},
        "k8s_list_pods": {"namespace": namespace, "limit": 50},
        "k8s_list_deployments": {"namespace": namespace, "limit": 50},
        "logs_list_sources": {},
        "grafana_list_dashboards": {},
        "incidentflow_capabilities": {"response_mode": "compact"},
        "public_knowledge_search": {"query": "kubernetes agent install", "limit": 3},
        "private_knowledge_search": {"query": "ratings high error rate", "limit": 3},
    }
    unknown = [tool for tool in tools if tool not in args]
    if unknown:
        raise SystemExit(f"no load arguments for {unknown}")
    results = []
    total = 0
    for concurrency in levels:
        level = LoadLevel(concurrency, seconds)
        deadline = time.perf_counter() + seconds
        mix = itertools.cycle(tools)

        async def worker(
            level: LoadLevel = level,
            deadline: float = deadline,
            mix: Iterator[str] = mix,
        ) -> None:
            nonlocal total
            while time.perf_counter() < deadline and total < max_calls:
                total += 1
                tool = next(mix)
                call = await client.call_tool(tool, args[tool])
                level.calls += 1
                level.latencies.append(call.elapsed_ms)
                level.by_tool.setdefault(tool, []).append(call.elapsed_ms)
                envelope = envelope_of(call.result) or {}
                if envelope.get("status") == "success":
                    level.ok += 1
                    level.codes["success"] += 1
                else:
                    code = (
                        call.auth_error
                        or call.transport_error
                        or (envelope.get("error") or {}).get("code")
                        or f"http_{call.http_status}"
                    )
                    level.codes[str(code)] += 1

        started = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        level.seconds = time.perf_counter() - started
        results.append(level.summary())
    return results


# --- report ------------------------------------------------------------------------------


def render(report: dict[str, Any]) -> str:
    lines = [f"DEMO MCP E2E — {report['url']} — {report['started_at']}"]
    tools = report.get("tools")
    if tools:
        catalog = tools["catalog"]
        lines.append(f"\ncatalog: {catalog['published']} tools published")
        lines.extend(f"  ISSUE {issue}" for issue in catalog["issues"])
        lines.append(f"\n{'tool':<34} {'verdict':<18} {'code':<26} {'ms':>8}  note")
        for row in tools["tools"]:
            ms = "" if row["elapsed_ms"] is None else f"{row['elapsed_ms']:.0f}"
            lines.append(
                f"{row['tool']:<34} {row['verdict']:<18} {row['code'] or '-':<26} {ms:>8}  "
                f"{row['note']}"
            )
        counts = Counter(row["verdict"] for row in tools["tools"])
        lines.append("\n" + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    for level in report.get("load") or []:
        lines.append(
            f"load c={level['concurrency']:<3} calls={level['calls']:<5} rps={level['rps']} "
            f"p50={level['p50_ms']} p95={level['p95_ms']} p99={level['p99_ms']} "
            f"err={level['error_rate']} codes={level['codes']}"
        )
    lines.append(f"\nRESULT: {'FAIL' if report['failed'] else 'OK'}")
    return "\n".join(lines)


def failed(report: dict[str, Any]) -> bool:
    tools = report.get("tools") or {}
    if (tools.get("catalog") or {}).get("issues"):
        return True
    return any(row["verdict"] == "FAIL" for row in tools.get("tools", []))


async def main_async(args: argparse.Namespace, key: str, transport: Any = None) -> dict[str, Any]:
    report: dict[str, Any] = {
        "url": args.url,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "namespace": args.namespace,
    }
    timeout = httpx.Timeout(args.timeout, connect=5)
    limits = httpx.Limits(max_connections=max([1, *args.levels]) + 4)
    async with httpx.AsyncClient(timeout=timeout, limits=limits, transport=transport) as http:
        client = McpClient(http, args.url, key)
        if args.suite in {"smoke", "tools", "all"}:
            smoke = await client.call_tool("incidentflow_status", {})
            if smoke.auth_error or smoke.transport_error:
                raise SystemExit(
                    f"smoke failed: HTTP {smoke.http_status} "
                    f"{smoke.auth_error or smoke.transport_error}"
                )
            report["smoke_ms"] = round(smoke.elapsed_ms, 1)
        if args.suite in {"tools", "all"}:
            seed = {"incident_id": args.incident_id} if args.incident_id else {}
            report["tools"] = await run_tools(client, args.namespace, seed)
        if args.suite in {"load", "all"}:
            report["load"] = await run_load(
                client,
                args.namespace,
                tools=args.load_tools,
                levels=args.levels,
                seconds=args.seconds,
                max_calls=args.max_calls,
            )
    report["failed"] = failed(report)
    return report


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", default="http://127.0.0.1:8000/mcp")
    parser.add_argument("--namespace", default="incidentflow-demo")
    parser.add_argument("--suite", choices=["smoke", "tools", "load", "all"], default="tools")
    parser.add_argument("--levels", default="1,4,8,16")
    parser.add_argument("--seconds", type=float, default=20.0)
    parser.add_argument("--max-calls", type=int, default=5000)
    parser.add_argument("--load-tools", default=",".join(DEFAULT_LOAD_TOOLS))
    parser.add_argument("--include-embedding", action="store_true")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--report", default=None)
    parser.add_argument(
        "--incident-id", default=None, help="incident for incident_summary (no tool lists them)"
    )
    args = parser.parse_args(argv)
    args.levels = [int(x) for x in str(args.levels).split(",") if x.strip()]
    args.load_tools = [t.strip() for t in str(args.load_tools).split(",") if t.strip()]
    if not args.include_embedding:
        blocked = sorted(set(args.load_tools) & EMBEDDING_TOOLS)
        if blocked:
            parser.error(f"{blocked} call embeddings; pass --include-embedding to load them")
    if not args.levels or min(args.levels) < 1 or max(args.levels) > 64:
        parser.error("--levels must be between 1 and 64")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    check_target_url(args.url)
    key = os.environ.get("DEMO_MCP_KEY", "").strip()
    if not key:
        print("DEMO_MCP_KEY is not set", file=sys.stderr)
        return 2
    report = asyncio.run(main_async(args, key))
    print(render(report))
    if args.report:
        with open(args.report, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2)
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
