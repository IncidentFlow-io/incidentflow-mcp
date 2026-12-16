"""Grafana read tools for MCP.

These are thin relays over :class:`PlatformGrafanaClient`: platform-api performs
the dashboard allow-list check, PromQL validation, metric normalization and
label sanitization, so each tool here just calls the internal endpoint and
shapes the response into a stable, chat-safe output model.

The client is referenced via the :class:`GrafanaReadClient` protocol so the
tools are unit-testable with a fake and stay decoupled from the httpx client.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field


class GrafanaReadClient(Protocol):
    """Subset of ``PlatformGrafanaClient`` the tools depend on."""

    async def health(self) -> dict[str, Any]: ...
    async def list_dashboards(self) -> list[dict[str, Any]]: ...
    async def get_dashboard(self, dashboard_uid: str) -> dict[str, Any]: ...
    async def extract_queries(self, dashboard_uid: str) -> list[dict[str, Any]]: ...
    async def query(
        self, *, datasource_uid: str, query: str, time: str | None = None
    ) -> dict[str, Any]: ...
    async def query_range(
        self, *, datasource_uid: str, query: str, start: str, end: str, step: str
    ) -> dict[str, Any]: ...
    async def analyze(
        self,
        *,
        dashboard_uid: str,
        start: str = "now-6h",
        end: str = "now",
        step: str | None = None,
        panel_limit: int | None = None,
    ) -> dict[str, Any]: ...
    async def get_panel_view(
        self,
        *,
        dashboard_uid: str,
        panel_id: int,
        start: str = "now-1h",
        end: str = "now",
        variables: dict[str, str | list[str]] | None = None,
        max_points: int = 300,
    ) -> dict[str, Any]: ...


# ---------------------------------------------------------------------------
# Output models (mirror platform-api's grafana schemas; extra fields ignored)
# ---------------------------------------------------------------------------


class DashboardItem(BaseModel):
    uid: str
    title: str = ""
    folder: str | None = None
    tags: list[str] = Field(default_factory=list)
    datasource_uid: str | None = None
    enabled: bool = False


class GrafanaConnectionHealthOutput(BaseModel):
    """Read-only Grafana connection health (owned; strict)."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["connected", "degraded", "offline", "not_configured", "unknown"]
    healthy: bool
    ok: bool
    message: str = ""
    datasources_found: int = 0
    source: str = ""
    truncated: bool = False
    warnings: list[str] = Field(default_factory=list)


class ListDashboardsOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dashboards: list[DashboardItem] = Field(default_factory=list)
    returned: int = 0


class ExtractedQueryItem(BaseModel):
    panel_id: int | None = None
    panel_title: str = ""
    ref_id: str | None = None
    datasource_uid: str | None = None
    expr: str


class DashboardDetailOutput(BaseModel):
    # Platform passes dashboard metadata through; keep unknown fields.
    model_config = ConfigDict(extra="allow")

    uid: str = ""
    title: str = ""
    folder: str | None = None
    # Set when the caller asks for the PromQL expressions of the dashboard panels.
    panel_queries: list[ExtractedQueryItem] | None = None


class ExtractQueriesOutput(BaseModel):
    dashboard_uid: str
    queries: list[ExtractedQueryItem] = Field(default_factory=list)


class MetricSample(BaseModel):
    timestamp: float
    value: float


class MetricSeries(BaseModel):
    model_config = ConfigDict(extra="allow")

    metric: dict[str, str] = Field(default_factory=dict)
    samples: list[MetricSample] = Field(default_factory=list)


class QueryOutput(BaseModel):
    model_config = ConfigDict(extra="allow")

    datasource_uid: str = ""
    query: str = ""
    result_type: str = ""
    series: list[MetricSeries] = Field(default_factory=list)
    warning: str | None = None


class PanelAnalysis(BaseModel):
    model_config = ConfigDict(extra="allow")

    panel_title: str = ""
    expr: str = ""
    datasource_uid: str | None = None
    result_type: str | None = None
    series: list[MetricSeries] = Field(default_factory=list)
    anomalies: list[str] = Field(default_factory=list)
    warning: str | None = None


class AnalyzeOutput(BaseModel):
    model_config = ConfigDict(extra="allow")

    dashboard_uid: str
    dashboard_title: str = ""
    time_range: str = ""
    panels: list[PanelAnalysis] = Field(default_factory=list)
    summary_hints: list[str] = Field(default_factory=list)
    analysis_window: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Requested and analyzed period, period of the returned points, whether anomaly "
            "detection used the full series, and how returned points were reduced."
        ),
    )


class PanelViewDataPoint(BaseModel):
    model_config = ConfigDict(extra="allow")

    timestamp: int


class PanelViewOutput(BaseModel):
    # Platform-api owns the full schema and aliases. MCP validates and relays the
    # contract without adding raw Grafana responses or secrets.
    model_config = ConfigDict(extra="allow")

    version: Literal["1"] = "1"
    panel: dict[str, Any]
    dashboard: dict[str, Any]
    source: dict[str, Any]
    visualization: dict[str, Any]
    timeRange: dict[str, Any]
    variables: dict[str, str | list[str]] = Field(default_factory=dict)
    series: list[dict[str, Any]] = Field(default_factory=list)
    data: list[PanelViewDataPoint] = Field(default_factory=list)
    annotations: list[dict[str, Any]] = Field(default_factory=list)
    links: dict[str, str]
    warnings: list[str] = Field(default_factory=list)


ResponseMode = Literal["compact", "full"]


def _append_warning(payload: dict[str, Any], warning: str) -> None:
    warnings = payload.setdefault("warnings", [])
    if isinstance(warnings, list) and warning not in warnings:
        warnings.append(warning)


def _trim_samples(
    series: list[dict[str, Any]], *, max_points: int, keep_span: bool = False
) -> tuple[list[dict[str, Any]], bool]:
    truncated = False
    compact_series: list[dict[str, Any]] = []
    for item in series:
        compact = dict(item)
        samples = compact.get("samples")
        if isinstance(samples, list) and len(samples) > max_points:
            compact["samples"] = (
                _bucket_max(samples, max_points) if keep_span else samples[-max_points:]
            )
            compact["samples_returned"] = max_points
            compact["samples_total"] = len(samples)
            compact["samples_truncated"] = True
            truncated = True
        compact_series.append(compact)
    return compact_series, truncated


_EMPTY_SERIES_LABEL_LIMIT = 10

# Samples allowed in one compact analyze_dashboard_health response, over every panel
# and series. Without it the per-series cap alone let 5 panels of 20 series reach
# ~100 KB (mostly flat zero lines), more than an MCP client will show.
ANALYZE_COMPACT_SAMPLE_BUDGET = 600


def _sample_value(sample: Any) -> float | None:
    value = sample.get("value") if isinstance(sample, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _bucket_max(samples: list[Any], keep: int) -> list[Any]:
    """Keep ``keep`` samples: per equal-width bucket the one with the largest |value|.

    Spikes survive the reduction; first and last samples keep the time span.
    """

    if keep >= len(samples):
        return samples
    if keep <= 1:
        return samples[-1:]  # a single point: the current value
    if keep == 2:
        return [samples[0], samples[-1]]
    inner = samples[1:-1]
    buckets = keep - 2
    picked: list[Any] = []
    for index in range(buckets):
        chunk = inner[index * len(inner) // buckets : (index + 1) * len(inner) // buckets]
        if chunk:
            picked.append(max(chunk, key=lambda item: abs(_sample_value(item) or 0.0)))
    return [samples[0], *picked, samples[-1]]


def _fit_sample_budget(panels: list[dict[str, Any]], *, budget: int) -> bool:
    """Shrink panel series in place so all samples together fit ``budget``.

    A flat series (every value equal) always keeps only its first and last
    sample: 120 copies of "1" say nothing more. If the rest is still over budget,
    each series is reduced to an equal share with bucket max. Returns whether
    anything was reduced.
    """

    series_items: list[dict[str, Any]] = []
    for panel in panels:
        series = panel.get("series")
        for item in series if isinstance(series, list) else []:
            if isinstance(item, dict) and isinstance(item.get("samples"), list):
                series_items.append(item)

    def reduce(item: dict[str, Any], samples: list[Any]) -> None:
        item.setdefault("samples_total", len(item["samples"]))
        item["samples"] = samples
        item["samples_returned"] = len(samples)
        item["samples_truncated"] = True

    reduced = False
    for item in series_items:
        samples = item["samples"]
        if len(samples) > 2 and len({_sample_value(sample) for sample in samples}) == 1:
            reduce(item, [samples[0], samples[-1]])
            item["flat"] = True
            reduced = True
    total = sum(len(item["samples"]) for item in series_items)
    if total > budget:
        reduced = True
        share = max(2, budget // max(1, len(series_items)))
        for item in series_items:
            if len(item["samples"]) > share:
                reduce(item, _bucket_max(item["samples"], share))
    return reduced


def _has_samples(item: Any) -> bool:
    return isinstance(item, dict) and bool(item.get("samples"))


def _drop_empty_series(target: dict[str, Any], series: list[Any]) -> list[Any]:
    """Move series without samples out of ``series`` into a bounded summary.

    Prometheus drops NaN steps (e.g. ``histogram_quantile`` or a rate ratio over
    idle labels), so a range query can return a labelled series with no samples
    at all. Returning those as ``{"samples": []}`` crowds out real data and reads
    like a broken query; instead they are counted in ``empty_series`` with their
    labels (first 10) and one warning explains why.
    """

    with_data = [item for item in series if _has_samples(item)]
    empty = [item for item in series if not _has_samples(item)]
    target["series_with_samples"] = len(with_data)
    if not empty:
        return with_data
    labels = [
        item.get("metric") if isinstance(item, dict) else None
        for item in empty[:_EMPTY_SERIES_LABEL_LIMIT]
    ]
    target["empty_series"] = {
        "count": len(empty),
        "labels": labels,
        "labels_truncated": len(empty) > _EMPTY_SERIES_LABEL_LIMIT,
    }
    if with_data:
        _append_warning(
            target,
            f"{len(empty)} series had no samples in the window (NaN or idle) and are "
            "listed in empty_series instead of series.",
        )
    else:
        target["no_data"] = True
        _append_warning(
            target,
            "The query matched series but none had samples in the window (NaN or idle); "
            "widen the range or check the expression.",
        )
    return with_data


def _query_cardinality(payload: dict[str, Any]) -> dict[str, Any]:
    result = dict(payload)
    series = result.get("series")
    if not isinstance(series, list):
        return result
    dataset = result.get("dataset") or {}
    result["series_total"] = dataset.get("source_series", len(series))
    result["series_returned"] = len(series)
    result["series_with_samples"] = sum(_has_samples(item) for item in series)
    if result.get("no_data") is not None or not result.get("warning"):
        result["no_data"] = not result["series_with_samples"]
    if result.get("no_data") and not result.get("warning"):
        result["warning"] = "no numeric samples returned for this query"
    return result


def _compact_query_payload(
    payload: dict[str, Any], *, max_series: int, max_points: int, keep_span: bool = False
) -> dict[str, Any]:
    compact = _query_cardinality(payload)
    series = compact.get("series")
    if not isinstance(series, list):
        return compact

    with_data = _drop_empty_series(compact, series)
    bounded_series, samples_truncated = _trim_samples(
        with_data[:max_series], max_points=max_points, keep_span=keep_span
    )
    compact["series"] = bounded_series
    compact["series_returned"] = len(bounded_series)
    if len(with_data) > max_series or samples_truncated:
        compact["truncated"] = True
        reason = f"Metric series trimmed to {max_series} series and {max_points} samples each."
        _append_warning(compact, reason)
    return compact


def _compact_dashboard_payload(payload: dict[str, Any], *, panel_limit: int) -> dict[str, Any]:
    compact = dict(payload)
    dashboard = compact.get("dashboard")
    if not isinstance(dashboard, dict):
        return compact

    if not compact.get("uid") and dashboard.get("uid"):
        compact["uid"] = dashboard.get("uid")
    if not compact.get("title") and dashboard.get("title"):
        compact["title"] = dashboard.get("title")
    if not compact.get("folder") and dashboard.get("folder"):
        compact["folder"] = dashboard.get("folder")

    panels = dashboard.get("panels")
    compact_dashboard = {
        key: dashboard.get(key)
        for key in ("uid", "title", "schemaVersion", "version", "refresh", "tags", "time")
        if key in dashboard
    }
    if isinstance(panels, list):
        compact_panels = []
        for panel in panels[:panel_limit]:
            if isinstance(panel, dict):
                compact_panels.append(
                    {
                        key: panel.get(key)
                        for key in ("id", "title", "type", "datasource", "targets")
                        if key in panel
                    }
                )
            else:
                compact_panels.append(panel)
        compact_dashboard["panels"] = compact_panels
        compact_dashboard["panels_returned"] = len(compact_panels)
        compact_dashboard["panels_total"] = len(panels)
        if len(panels) > panel_limit:
            compact["truncated"] = True
            _append_warning(compact, f"Dashboard panels trimmed to {panel_limit}.")
    compact["dashboard"] = compact_dashboard
    return compact


def _compact_analyze_payload(
    payload: dict[str, Any],
    *,
    panel_limit: int,
    max_series: int,
    max_points: int,
    queries_total: int | None = None,
) -> dict[str, Any]:
    compact = dict(payload)
    panels = compact.get("panels")
    if not isinstance(panels, list):
        return compact

    # platform-api now runs only panel_limit queries and reports how many exist.
    total_panels = max(len(panels), queries_total or 0)
    compact_panels: list[dict[str, Any]] = []
    truncated = total_panels > panel_limit
    for panel in panels[:panel_limit]:
        if not isinstance(panel, dict):
            continue
        # Health analysis needs the whole window: keep the span and spikes (bucket max)
        # instead of the latest samples, which dropped the first hours of a 6h range.
        panel_copy = _compact_query_payload(
            panel, max_series=max_series, max_points=max_points, keep_span=True
        )
        truncated = truncated or bool(panel_copy.get("truncated"))
        compact_panels.append(panel_copy)

    budget_applied = _fit_sample_budget(compact_panels, budget=ANALYZE_COMPACT_SAMPLE_BUDGET)
    compact["panels"] = compact_panels
    compact["panels_returned"] = len(compact_panels)
    compact["panels_total"] = total_panels
    if truncated or budget_applied:
        compact["summary_hints"] = _analyze_summary_hints(compact_panels)
        compact["truncated"] = True
        _append_warning(
            compact,
            (
                f"Dashboard analysis trimmed to {panel_limit} panels, {max_series} series "
                f"per panel, and {max_points} samples per series."
            ),
        )
    if budget_applied:
        compact["sample_budget_applied"] = True
        _append_warning(
            compact,
            (
                "Flat series keep only their first and last sample (flat: true); the "
                f"response holds at most about {ANALYZE_COMPACT_SAMPLE_BUDGET} samples, "
                "others keep the largest value per time bucket. Use grafana_get_panel_view "
                "or response_mode=full for every point."
            ),
        )
    return compact


def _sample_span(payload: Any) -> dict[str, Any]:
    """First/last sample timestamp and point count over every panel series."""

    first: float | None = None
    last: float | None = None
    points = 0
    panels = payload.get("panels") if isinstance(payload, dict) else None
    for panel in panels if isinstance(panels, list) else []:
        series = panel.get("series") if isinstance(panel, dict) else None
        for item in series if isinstance(series, list) else []:
            samples = item.get("samples") if isinstance(item, dict) else None
            for sample in samples if isinstance(samples, list) else []:
                stamp = sample.get("timestamp") if isinstance(sample, dict) else None
                if not isinstance(stamp, (int, float)):
                    continue
                points += 1
                first = stamp if first is None else min(first, stamp)
                last = stamp if last is None else max(last, stamp)

    def iso(value: float | None) -> str | None:
        if value is None:
            return None
        try:
            return datetime.fromtimestamp(value, tz=UTC).isoformat().replace("+00:00", "Z")
        except (OverflowError, OSError, ValueError):
            return None

    return {"start": iso(first), "end": iso(last), "points": points}


def _analysis_window(
    upstream: Any,
    returned: dict[str, Any],
    *,
    start: str,
    end: str,
    step: str | None,
    response_mode: ResponseMode,
    panel_limit: int,
    max_series: int,
    max_points: int,
) -> dict[str, Any]:
    """Say which period was analyzed and how the returned points were reduced.

    platform-api runs each panel query over the full requested range and flags
    anomalies on every series and sample it got back; MCP trims only the
    returned copy afterwards. Anomalies can therefore mention series or points
    that are not in the returned ``series``.
    """

    reduced = response_mode == "compact" and bool(returned.get("truncated"))
    budget_applied = bool(returned.pop("sample_budget_applied", False))
    return {
        "requested_range": {"start": start, "end": end},
        "step": step,
        "step_source": "requested" if step else "platform_default",
        "analyzed_range": {
            "expression": upstream.get("time_range") if isinstance(upstream, dict) else None,
            **_sample_span(upstream),
        },
        "returned_range": _sample_span(returned),
        "anomaly_detection": "full_series",
        "anomaly_detection_note": (
            "Anomalies were computed on every series and every sample returned by each "
            "panel query, before any trimming; they may refer to series or points that "
            "are not included in the returned series."
        ),
        "point_reduction": (
            {
                "applied": True,
                "panels": f"first {panel_limit}",
                "series": f"first {max_series} per panel",
                "samples": (
                    f"bucket max to {max_points} per series (whole window kept)"
                    + (
                        ", flat series as first and last sample, at most about "
                        f"{ANALYZE_COMPACT_SAMPLE_BUDGET} in the whole response"
                        if budget_applied
                        else ""
                    )
                ),
            }
            if reduced
            else {"applied": False}
        ),
    }


def _analyze_summary_hints(panels: list[dict[str, Any]]) -> list[str]:
    if not panels:
        return ["no Prometheus panels found on this dashboard"]
    rejected = sum(
        1
        for panel in panels
        if isinstance(panel.get("warning"), str) and panel["warning"].startswith("rejected")
    )
    failed = sum(
        1
        for panel in panels
        if isinstance(panel.get("warning"), str) and panel["warning"].startswith("query failed")
    )
    with_anomalies = sum(
        1 for panel in panels if panel.get("anomalies") and not panel.get("no_data")
    )
    without_data = sum(panel.get("no_data") is True for panel in panels)
    return [
        f"{len(panels)} panel queries analyzed",
        f"{rejected} rejected by guardrails",
        f"{failed} failed to query",
        f"{with_anomalies} with anomalies flagged",
        f"{without_data} without numeric samples",
    ]


def _returned_panel_ids(panels: Any) -> set[int]:
    ids: set[int] = set()
    if not isinstance(panels, list):
        return ids
    for panel in panels:
        if isinstance(panel, dict) and isinstance(panel.get("id"), int):
            ids.add(panel["id"])
    return ids


def dedupe_panel_query_expressions(payload: dict[str, Any]) -> None:
    """Return each PromQL expression once (audit P3).

    With ``include_queries`` the expressions are listed in ``panel_queries``; the
    same text in every ``dashboard.panels[].targets[].expr`` is dropped and the
    target keeps its ``refId`` to join on (panel id + refId). A target datasource
    equal to the panel datasource is dropped too.
    """

    queries = payload.get("panel_queries")
    dashboard = payload.get("dashboard")
    if not isinstance(queries, list) or not isinstance(dashboard, dict):
        return
    listed = {
        (query.get("panel_id"), query.get("ref_id"))
        for query in queries
        if isinstance(query, dict) and query.get("expr")
    }
    panels = dashboard.get("panels")
    for panel in panels if isinstance(panels, list) else []:
        if not isinstance(panel, dict) or not isinstance(panel.get("targets"), list):
            continue
        targets = []
        for target in panel["targets"]:
            if isinstance(target, dict):
                target = dict(target)
                if (panel.get("id"), target.get("refId")) in listed:
                    target.pop("expr", None)
                    target["expr_ref"] = "panel_queries"
                if target.get("datasource") == panel.get("datasource"):
                    target.pop("datasource", None)
            targets.append(target)
        panel["targets"] = targets


def limit_panel_queries_to_returned_panels(payload: dict[str, Any]) -> None:
    """Keep only the queries of panels that panel_limit returned (MCP-014).

    Without this, a trimmed dashboard listed queries for panels it did not
    return. Counts and a warning make the trimming explicit.
    """

    queries = payload.get("panel_queries")
    dashboard = payload.get("dashboard")
    if not isinstance(queries, list) or not isinstance(dashboard, dict):
        return
    returned_ids = _returned_panel_ids(dashboard.get("panels"))
    total = len(queries)
    if dashboard.get("panels_total", 0) > dashboard.get("panels_returned", 0):
        kept = [
            query
            for query in queries
            if not isinstance(query, dict)
            or query.get("panel_id") is None
            or query.get("panel_id") in returned_ids
        ]
    else:
        kept = list(queries)
    payload["panel_queries"] = kept
    payload["panel_queries_total"] = total
    payload["panel_queries_returned"] = len(kept)
    if len(kept) < total:
        payload["truncated"] = True
        _append_warning(
            payload,
            f"panel_queries limited to the {len(returned_ids)} returned panels "
            f"({len(kept)} of {total} queries); raise panel_limit for more.",
        )


def _with_panel_view_cardinality(payload: dict[str, Any]) -> dict[str, Any]:
    compact = dict(payload)
    series = compact.get("series")
    data = compact.get("data")

    if isinstance(series, list):
        compact.setdefault("series_returned", len(series))
        compact.setdefault("series_total", len(series))
    query = compact.get("query")
    if isinstance(query, dict) and isinstance(query.get("samplesTotal"), int):
        # platform-api reports the real pre-downsampling counts (MCP-005).
        returned_series = len(series) if isinstance(series, list) else 0
        series_total = query.get("seriesTotal")
        if isinstance(series_total, int) and series_total >= returned_series:
            compact["series_total"] = series_total
        compact.setdefault("samples_total", query["samplesTotal"])
        compact.setdefault("samples_returned", query.get("samplesReturned", len(data or [])))
        compact.setdefault(
            "truncated",
            bool(query.get("downsampled"))
            or query.get("seriesTruncated", compact.get("series_total", 0) > returned_series),
        )
        return compact
    if isinstance(data, list):
        compact.setdefault("samples_returned", len(data))
        compact.setdefault("samples_total", len(data))
    compact.setdefault("truncated", bool(compact.get("warnings")))
    return compact


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------


async def grafana_connection_health(client: GrafanaReadClient) -> GrafanaConnectionHealthOutput:
    payload = await client.health()
    ok = bool(payload.get("ok"))
    message = str(payload.get("message") or "")
    status: Literal["connected", "degraded", "offline", "not_configured", "unknown"]
    if message == "grafana_not_configured":
        status = "not_configured"
    elif ok:
        status = "connected"
    elif message in {
        "datasource_query_test_failed",
        "grafana_query_failed",
        "grafana_no_datasources",
    }:
        status = "degraded"
    else:
        status = "unknown"
    return GrafanaConnectionHealthOutput(
        status=status,
        healthy=ok,
        ok=ok,
        message=message,
        datasources_found=int(payload.get("datasources_found") or 0),
        source=str(payload.get("source") or ""),
        truncated=bool(payload.get("truncated")),
        warnings=list(payload.get("warnings") or []),
    )


async def grafana_list_dashboards(client: GrafanaReadClient) -> ListDashboardsOutput:
    items = await client.list_dashboards()
    dashboards = [DashboardItem.model_validate(d) for d in items]
    return ListDashboardsOutput(dashboards=dashboards, returned=len(dashboards))


async def grafana_get_dashboard(
    client: GrafanaReadClient,
    *,
    dashboard_uid: str,
    response_mode: ResponseMode = "compact",
    panel_limit: int = 20,
) -> DashboardDetailOutput:
    payload = await client.get_dashboard(dashboard_uid)
    if response_mode == "compact":
        payload = _compact_dashboard_payload(payload, panel_limit=panel_limit)
    return DashboardDetailOutput.model_validate(payload)


async def grafana_extract_panel_queries(
    client: GrafanaReadClient, *, dashboard_uid: str
) -> ExtractQueriesOutput:
    items = await client.extract_queries(dashboard_uid)
    queries = [ExtractedQueryItem.model_validate(q) for q in items]
    return ExtractQueriesOutput(dashboard_uid=dashboard_uid, queries=queries)


async def grafana_metrics_query(
    client: GrafanaReadClient,
    *,
    datasource_uid: str,
    query: str,
    time: str | None = None,
    response_mode: ResponseMode = "compact",
    max_series: int = 20,
    max_points: int = 120,
) -> QueryOutput:
    payload = await client.query(datasource_uid=datasource_uid, query=query, time=time)
    if response_mode == "compact":
        payload = _compact_query_payload(payload, max_series=max_series, max_points=max_points)
    return QueryOutput.model_validate(
        _query_cardinality(payload) if response_mode == "full" else payload
    )


async def grafana_metrics_query_range(
    client: GrafanaReadClient,
    *,
    datasource_uid: str,
    query: str,
    start: str,
    end: str,
    step: str,
    response_mode: ResponseMode = "compact",
    max_series: int = 20,
    max_points: int = 120,
) -> QueryOutput:
    payload = await client.query_range(
        datasource_uid=datasource_uid, query=query, start=start, end=end, step=step
    )
    if response_mode == "compact":
        payload = _compact_query_payload(payload, max_series=max_series, max_points=max_points)
    return QueryOutput.model_validate(
        _query_cardinality(payload) if response_mode == "full" else payload
    )


async def analyze_dashboard_health(
    client: GrafanaReadClient,
    *,
    dashboard_uid: str,
    start: str = "now-6h",
    end: str = "now",
    step: str | None = None,
    response_mode: ResponseMode = "compact",
    panel_limit: int = 10,
    max_series: int = 20,
    max_points: int = 120,
) -> AnalyzeOutput:
    upstream = await client.analyze(
        dashboard_uid=dashboard_uid,
        start=start,
        end=end,
        step=step,
        # Full mode is the raw diagnostic view and keeps every panel.
        panel_limit=panel_limit if response_mode == "compact" else None,
    )
    queries_total = None
    if isinstance(upstream, dict):
        upstream = dict(upstream)
        raw_total = upstream.pop("panel_queries_total", None)
        queries_total = raw_total if isinstance(raw_total, int) else None
    payload = upstream
    if response_mode == "compact":
        payload = _compact_analyze_payload(
            upstream,
            panel_limit=panel_limit,
            max_series=max_series,
            max_points=max_points,
            queries_total=queries_total,
        )
    if isinstance(payload, dict):
        payload = dict(payload)
        if response_mode == "full" and queries_total is not None:
            payload["panels_total"] = queries_total
        if response_mode == "full" and isinstance(payload.get("panels"), list):
            payload["panels"] = [
                _query_cardinality(panel) for panel in payload["panels"] if isinstance(panel, dict)
            ]
        payload["analysis_window"] = _analysis_window(
            upstream,
            payload,
            start=start,
            end=end,
            step=step,
            response_mode=response_mode,
            panel_limit=panel_limit,
            max_series=max_series,
            max_points=max_points,
        )
    return AnalyzeOutput.model_validate(payload)


async def grafana_get_panel_view(
    client: GrafanaReadClient,
    *,
    dashboard_uid: str,
    panel_id: int,
    start: str = "now-1h",
    end: str = "now",
    variables: dict[str, str | list[str]] | None = None,
    max_points: int = 300,
) -> PanelViewOutput:
    payload = await client.get_panel_view(
        dashboard_uid=dashboard_uid,
        panel_id=panel_id,
        start=start,
        end=end,
        variables=variables or {},
        max_points=max_points,
    )
    payload = _with_panel_view_cardinality(payload)
    return PanelViewOutput.model_validate(payload)
