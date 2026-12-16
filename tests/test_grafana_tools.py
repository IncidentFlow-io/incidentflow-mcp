"""Unit tests for the Grafana MCP read tools (fake client, no network)."""

from __future__ import annotations

import json
from typing import Any

from incidentflow_mcp.tools.grafana import (
    ANALYZE_COMPACT_SAMPLE_BUDGET,
    analyze_dashboard_health,
    grafana_extract_panel_queries,
    grafana_get_dashboard,
    grafana_get_panel_view,
    grafana_list_dashboards,
    grafana_metrics_query,
    grafana_metrics_query_range,
)


class FakeClient:
    """Duck-typed GrafanaReadClient that records calls and returns canned payloads."""

    def __init__(self, **payloads: Any) -> None:
        self._payloads = payloads
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_dashboards(self) -> list[dict[str, Any]]:
        self.calls.append(("list_dashboards", {}))
        return self._payloads.get("list_dashboards", [])

    async def get_dashboard(self, dashboard_uid: str) -> dict[str, Any]:
        self.calls.append(("get_dashboard", {"dashboard_uid": dashboard_uid}))
        return self._payloads.get("get_dashboard", {})

    async def extract_queries(self, dashboard_uid: str) -> list[dict[str, Any]]:
        self.calls.append(("extract_queries", {"dashboard_uid": dashboard_uid}))
        return self._payloads.get("extract_queries", [])

    async def query(
        self, *, datasource_uid: str, query: str, time: str | None = None
    ) -> dict[str, Any]:
        self.calls.append(
            ("query", {"datasource_uid": datasource_uid, "query": query, "time": time})
        )
        return self._payloads.get("query", {})

    async def query_range(
        self, *, datasource_uid: str, query: str, start: str, end: str, step: str
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "query_range",
                {
                    "datasource_uid": datasource_uid,
                    "query": query,
                    "start": start,
                    "end": end,
                    "step": step,
                },
            )
        )
        return self._payloads.get("query_range", {})

    async def analyze(
        self,
        *,
        dashboard_uid: str,
        start: str = "now-6h",
        end: str = "now",
        step: str | None = None,
        panel_limit: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "analyze",
                {
                    "dashboard_uid": dashboard_uid,
                    "start": start,
                    "end": end,
                    "step": step,
                    "panel_limit": panel_limit,
                },
            )
        )
        return self._payloads.get("analyze", {})

    async def get_panel_view(
        self,
        *,
        dashboard_uid: str,
        panel_id: int,
        start: str = "now-1h",
        end: str = "now",
        variables: dict[str, str | list[str]] | None = None,
        max_points: int = 300,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "get_panel_view",
                {
                    "dashboard_uid": dashboard_uid,
                    "panel_id": panel_id,
                    "start": start,
                    "end": end,
                    "variables": variables or {},
                    "max_points": max_points,
                },
            )
        )
        return self._payloads.get("get_panel_view", {})


class TestListDashboards:
    async def test_maps_items_and_counts(self) -> None:
        client = FakeClient(
            list_dashboards=[
                {"uid": "a", "title": "DNS", "enabled": True, "tags": ["dns"]},
                {"uid": "b", "title": "API"},
            ]
        )
        out = await grafana_list_dashboards(client)
        assert out.returned == 2
        assert out.dashboards[0].enabled is True
        assert out.dashboards[0].tags == ["dns"]
        assert out.dashboards[1].enabled is False

    async def test_empty(self) -> None:
        out = await grafana_list_dashboards(FakeClient())
        assert out.returned == 0
        assert out.dashboards == []


class TestGetDashboard:
    async def test_passthrough_keeps_unknown_fields(self) -> None:
        client = FakeClient(
            get_dashboard={"uid": "dns", "title": "DNS", "panels": [{"id": 1}], "schemaVersion": 39}
        )
        out = await grafana_get_dashboard(client, dashboard_uid="dns")
        assert out.uid == "dns"
        dumped = out.model_dump()
        assert dumped["panels"] == [{"id": 1}]
        assert dumped["schemaVersion"] == 39
        assert client.calls == [("get_dashboard", {"dashboard_uid": "dns"})]

    async def test_compact_mode_trims_dashboard_panels(self) -> None:
        client = FakeClient(
            get_dashboard={
                "uid": "dns",
                "title": "DNS",
                "dashboard": {
                    "uid": "dns",
                    "title": "DNS",
                    "panels": [
                        {"id": 1, "title": "A", "type": "timeseries", "gridPos": {"x": 0}},
                        {"id": 2, "title": "B", "type": "stat", "gridPos": {"x": 1}},
                    ],
                },
            }
        )

        out = await grafana_get_dashboard(client, dashboard_uid="dns", panel_limit=1)
        payload = out.model_dump()

        assert payload["truncated"] is True
        assert payload["dashboard"]["panels_returned"] == 1
        assert payload["dashboard"]["panels_total"] == 2
        assert payload["dashboard"]["panels"][0] == {"id": 1, "title": "A", "type": "timeseries"}
        assert "Dashboard panels trimmed to 1." in payload["warnings"]

    async def test_compact_mode_populates_top_level_metadata_from_nested_dashboard(self) -> None:
        client = FakeClient(
            get_dashboard={
                "uid": "",
                "title": "",
                "dashboard": {
                    "uid": "incidentflow-platform-api",
                    "title": "IncidentFlow Platform API",
                    "folder": "IncidentFlow",
                    "panels": [],
                },
            }
        )

        out = await grafana_get_dashboard(client, dashboard_uid="incidentflow-platform-api")

        assert out.uid == "incidentflow-platform-api"
        assert out.title == "IncidentFlow Platform API"
        assert out.folder == "IncidentFlow"


class TestExtractQueries:
    async def test_maps_queries(self) -> None:
        client = FakeClient(
            extract_queries=[
                {"panel_title": "CPU", "expr": "node_cpu", "ref_id": "A", "datasource_uid": "ds1"}
            ]
        )
        out = await grafana_extract_panel_queries(client, dashboard_uid="dns")
        assert out.dashboard_uid == "dns"
        assert out.queries[0].expr == "node_cpu"
        assert out.queries[0].panel_id is None


class TestMetricsQuery:
    async def test_instant_query_shapes_series(self) -> None:
        client = FakeClient(
            query={
                "datasource_uid": "ds1",
                "query": "up",
                "result_type": "vector",
                "series": [
                    {"metric": {"job": "node"}, "samples": [{"timestamp": 1.0, "value": 1.0}]},
                ],
            }
        )
        out = await grafana_metrics_query(client, datasource_uid="ds1", query="up", time="123")
        assert out.result_type == "vector"
        assert out.series[0].metric == {"job": "node"}
        assert out.series[0].samples[0].value == 1.0
        assert client.calls[0][1]["time"] == "123"

    async def test_instant_query_compact_mode_trims_series_and_samples(self) -> None:
        client = FakeClient(
            query={
                "datasource_uid": "ds1",
                "query": "up",
                "result_type": "vector",
                "series": [
                    {
                        "metric": {"job": "a"},
                        "samples": [
                            {"timestamp": 1.0, "value": 1.0},
                            {"timestamp": 2.0, "value": 2.0},
                        ],
                    },
                    {
                        "metric": {"job": "b"},
                        "samples": [{"timestamp": 1.0, "value": 1.0}],
                    },
                ],
            }
        )

        out = await grafana_metrics_query(
            client,
            datasource_uid="ds1",
            query="up",
            max_series=1,
            max_points=1,
        )
        payload = out.model_dump()

        assert payload["truncated"] is True
        assert payload["series_returned"] == 1
        assert payload["series_total"] == 2
        assert len(payload["series"]) == 1
        assert payload["series"][0]["samples"][0]["timestamp"] == 2.0
        assert payload["series"][0]["samples_truncated"] is True

    async def test_range_query_passthrough(self) -> None:
        client = FakeClient(
            query_range={
                "datasource_uid": "ds1",
                "query": "up",
                "result_type": "matrix",
                "series": [],
            }
        )
        out = await grafana_metrics_query_range(
            client,
            datasource_uid="ds1",
            query="up",
            start="now-6h",
            end="now",
            step="60s",
        )
        assert out.result_type == "matrix"
        assert client.calls[0][1]["step"] == "60s"

    async def test_range_query_compact_mode_trims_series_and_samples(self) -> None:
        client = FakeClient(
            query_range={
                "datasource_uid": "ds1",
                "query": "up",
                "result_type": "matrix",
                "series": [
                    {
                        "metric": {"job": "a"},
                        "samples": [
                            {"timestamp": 1.0, "value": 1.0},
                            {"timestamp": 2.0, "value": 2.0},
                        ],
                    },
                    {
                        "metric": {"job": "b"},
                        "samples": [{"timestamp": 1.0, "value": 1.0}],
                    },
                ],
            }
        )

        out = await grafana_metrics_query_range(
            client,
            datasource_uid="ds1",
            query="up",
            start="now-6h",
            end="now",
            step="60s",
            max_series=1,
            max_points=1,
        )
        payload = out.model_dump()

        assert payload["truncated"] is True
        assert payload["series_returned"] == 1
        assert payload["series_total"] == 2
        assert len(payload["series"]) == 1
        assert payload["series"][0]["samples"][0]["timestamp"] == 2.0
        assert payload["series"][0]["samples_truncated"] is True


class TestAnalyze:
    async def test_analyze_maps_panels_and_hints(self) -> None:
        client = FakeClient(
            analyze={
                "dashboard_uid": "dns",
                "dashboard_title": "DNS",
                "time_range": "now-6h..now",
                "panels": [
                    {
                        "panel_title": "QPS",
                        "expr": "coredns_dns_requests_total",
                        "result_type": "matrix",
                        "anomalies": ["spike at 12:00"],
                    }
                ],
                "summary_hints": ["1 panel queries analyzed"],
            }
        )
        out = await analyze_dashboard_health(client, dashboard_uid="dns")
        assert out.dashboard_title == "DNS"
        assert out.panels[0].anomalies == ["spike at 12:00"]
        assert out.summary_hints == ["1 panel queries analyzed"]
        assert client.calls[0][1] == {
            "dashboard_uid": "dns",
            "start": "now-6h",
            "end": "now",
            "step": None,
            "panel_limit": 10,
        }

    async def test_analyze_forwards_window(self) -> None:
        out = await analyze_dashboard_health(
            FakeClient(analyze={"dashboard_uid": "dns"}),
            dashboard_uid="dns",
            start="now-1h",
            end="now",
            step="30s",
        )
        assert out.dashboard_uid == "dns"
        assert out.panels == []

    async def test_json_serializable(self) -> None:
        out = await analyze_dashboard_health(
            FakeClient(analyze={"dashboard_uid": "dns", "panels": []}), dashboard_uid="dns"
        )
        # Tools serialize via model_dump_json in the server layer.
        assert '"dashboard_uid":"dns"' in out.model_dump_json()

    async def test_analyze_compact_mode_trims_panels_series_and_samples(self) -> None:
        client = FakeClient(
            analyze={
                "dashboard_uid": "dns",
                "panels": [
                    {
                        "panel_title": "A",
                        "series": [
                            {
                                "metric": {"job": "a"},
                                "samples": [
                                    {"timestamp": 1.0, "value": 1.0},
                                    {"timestamp": 2.0, "value": 2.0},
                                ],
                            },
                            {
                                "metric": {"job": "b"},
                                "samples": [{"timestamp": 1.0, "value": 1.0}],
                            },
                        ],
                    },
                    {"panel_title": "B", "series": []},
                ],
            }
        )

        out = await analyze_dashboard_health(
            client,
            dashboard_uid="dns",
            panel_limit=1,
            max_series=1,
            max_points=1,
        )
        payload = out.model_dump()

        assert payload["truncated"] is True
        assert payload["panels_returned"] == 1
        assert payload["panels_total"] == 2
        assert payload["panels"][0]["series_returned"] == 1
        assert payload["panels"][0]["series_total"] == 2
        assert payload["panels"][0]["series"][0]["samples_truncated"] is True
        assert payload["summary_hints"] == [
            "1 panel queries analyzed",
            "0 rejected by guardrails",
            "0 failed to query",
            "0 with anomalies flagged",
            "0 without numeric samples",
        ]
        window = payload["analysis_window"]
        assert window["requested_range"] == {"start": "now-6h", "end": "now"}
        assert window["step"] is None and window["step_source"] == "platform_default"
        # Analysis covered every upstream sample; only the returned copy was cut.
        assert window["analyzed_range"]["points"] == 3
        assert window["analyzed_range"]["start"] == "1970-01-01T00:00:01Z"
        assert window["analyzed_range"]["end"] == "1970-01-01T00:00:02Z"
        assert window["returned_range"] == {
            "start": "1970-01-01T00:00:02Z",
            "end": "1970-01-01T00:00:02Z",
            "points": 1,
        }
        assert window["anomaly_detection"] == "full_series"
        assert window["point_reduction"]["applied"] is True
        assert "bucket max to 1 per series" in window["point_reduction"]["samples"]

    async def test_analyze_window_without_reduction(self) -> None:
        client = FakeClient(
            analyze={
                "dashboard_uid": "dns",
                "time_range": "now-1h..now",
                "panels": [
                    {"series": [{"metric": {}, "samples": [{"timestamp": 60.0, "value": 1.0}]}]}
                ],
            }
        )
        out = await analyze_dashboard_health(
            client, dashboard_uid="dns", start="now-1h", step="30s", response_mode="full"
        )
        window = out.model_dump()["analysis_window"]
        assert window["analyzed_range"]["expression"] == "now-1h..now"
        assert window["step"] == "30s" and window["step_source"] == "requested"
        assert window["analyzed_range"] == {**window["returned_range"], "expression": "now-1h..now"}
        assert window["point_reduction"] == {"applied": False}

    async def test_compact_analyze_fits_total_sample_budget(self) -> None:
        # Regressions: 5 panels x 20 series came back as ~100 KB, and a 6h window
        # (361 one-minute samples) lost its first 4 hours to "latest 120 samples".
        # The spike sits in the first hour on purpose.
        def series(index: int, spike_at: int | None) -> dict:
            return {
                "metric": {"tool": f"t{index}"},
                "samples": [
                    {"timestamp": float(t), "value": 5.0 if t == spike_at else 0.0}
                    for t in range(361)
                ],
            }

        panels = [
            {
                "panel_title": f"P{p}",
                "series": [series(i, 10 if i % 2 else None) for i in range(20)],
            }
            for p in range(5)
        ]
        client = FakeClient(
            analyze={"dashboard_uid": "mcp", "time_range": "now-1h..now", "panels": panels}
        )

        out = await analyze_dashboard_health(client, dashboard_uid="mcp")
        payload = out.model_dump()

        returned = [item for panel in payload["panels"] for item in panel["series"]]
        assert sum(len(item["samples"]) for item in returned) <= ANALYZE_COMPACT_SAMPLE_BUDGET
        assert len(json.dumps(payload)) < 50_000
        flat = [item for item in returned if item.get("flat")]
        assert flat and all(len(item["samples"]) == 2 for item in flat)
        assert all(item["samples_total"] == 361 for item in returned)
        # Every spiky series still carries its spike and full time span.
        spiky = [item for item in returned if not item.get("flat")]
        assert spiky and all(max(s["value"] for s in item["samples"]) == 5.0 for item in spiky)
        assert all(
            item["samples"][0]["timestamp"] == 0.0 and item["samples"][-1]["timestamp"] == 360.0
            for item in returned
        )
        assert payload["truncated"] is True
        assert "sample_budget_applied" not in payload
        assert any("Flat series keep only" in warning for warning in payload["warnings"])
        window = payload["analysis_window"]
        assert "bucket max" in window["point_reduction"]["samples"]
        # The analysis itself still saw every upstream sample.
        assert window["analyzed_range"]["points"] == 5 * 20 * 361
        assert window["returned_range"]["start"] == window["analyzed_range"]["start"]
        assert window["returned_range"]["end"] == window["analyzed_range"]["end"]

    async def test_small_compact_analyze_is_not_reduced(self) -> None:
        samples = [{"timestamp": float(t), "value": float(t % 3)} for t in range(10)]
        client = FakeClient(
            analyze={
                "dashboard_uid": "mcp",
                "panels": [{"series": [{"metric": {}, "samples": samples}]}],
            }
        )
        out = await analyze_dashboard_health(client, dashboard_uid="mcp")
        payload = out.model_dump()
        item = payload["panels"][0]["series"][0]
        assert len(item["samples"]) == 10 and "flat" not in item
        assert payload["analysis_window"]["point_reduction"] == {"applied": False}

    async def test_flat_series_collapse_even_under_budget(self) -> None:
        # Regression (DEV): an availability panel of 120 x "1" came back whole
        # because flat collapsing only ran when the response was over budget.
        flat = [{"timestamp": float(t), "value": 1.0} for t in range(120)]
        client = FakeClient(
            analyze={"dashboard_uid": "api", "panels": [{"series": [{"samples": flat}]}]}
        )
        payload = (await analyze_dashboard_health(client, dashboard_uid="api")).model_dump()
        item = payload["panels"][0]["series"][0]
        assert item["flat"] is True
        assert [s["timestamp"] for s in item["samples"]] == [0.0, 119.0]
        assert item["samples_total"] == 120

    async def test_panel_limit_is_sent_and_server_total_is_reported(self) -> None:
        # Regression (DEV): platform-api ran all 62 panel queries to return 5.
        client = FakeClient(
            analyze={
                "dashboard_uid": "api",
                "panels": [{"panel_title": f"P{i}", "series": []} for i in range(5)],
                "panel_queries_total": 62,
            }
        )
        payload = (
            await analyze_dashboard_health(client, dashboard_uid="api", panel_limit=5)
        ).model_dump()
        assert client.calls[-1][1]["panel_limit"] == 5
        assert payload["panels_returned"] == 5 and payload["panels_total"] == 62
        assert payload["truncated"] is True
        assert "panel_queries_total" not in payload

        await analyze_dashboard_health(
            client, dashboard_uid="api", panel_limit=5, response_mode="full"
        )
        assert client.calls[-1][1]["panel_limit"] is None


class TestPanelView:
    async def test_panel_view_maps_and_forwards(self) -> None:
        client = FakeClient(
            get_panel_view={
                "version": "1",
                "panel": {"id": 7, "title": "Request rate", "type": "timeseries"},
                "dashboard": {"uid": "platform", "title": "Platform"},
                "source": {"type": "grafana", "datasourceUid": "prom"},
                "visualization": {
                    "type": "line",
                    "stacked": False,
                    "showLegend": True,
                    "showTooltip": True,
                },
                "timeRange": {"from": 1000, "to": 2000},
                "variables": {"service": "platform-api"},
                "series": [{"key": "series_0", "name": "api"}],
                "data": [{"timestamp": 1000, "series_0": 1.0}],
                "annotations": [],
                "links": {"grafana": "https://grafana.test/d/platform/platform?viewPanel=7"},
                "warnings": [],
            }
        )

        out = await grafana_get_panel_view(
            client,
            dashboard_uid="platform",
            panel_id=7,
            start="now-1h",
            end="now",
            variables={"service": "platform-api"},
            max_points=200,
        )

        assert out.panel["title"] == "Request rate"
        assert out.source["datasourceUid"] == "prom"
        assert out.data[0].model_extra == {"series_0": 1.0}
        assert client.calls[0][0] == "get_panel_view"
        assert client.calls[0][1]["max_points"] == 200

    async def test_panel_view_adds_top_level_cardinality_metadata(self) -> None:
        client = FakeClient(
            get_panel_view={
                "version": "1",
                "panel": {"id": 7, "title": "Request rate", "type": "timeseries"},
                "dashboard": {"uid": "platform", "title": "Platform"},
                "source": {"type": "grafana", "datasourceUid": "prom"},
                "visualization": {"type": "line"},
                "timeRange": {"from": 1000, "to": 2000},
                "variables": {},
                "series": [{"key": "series_0", "name": "api"}, {"key": "series_1", "name": "web"}],
                "data": [{"timestamp": 1000, "series_0": 1.0, "series_1": 2.0}],
                "annotations": [],
                "links": {"grafana": "https://grafana.test/d/platform/platform?viewPanel=7"},
                "warnings": [],
            }
        )

        out = await grafana_get_panel_view(client, dashboard_uid="platform", panel_id=7)
        payload = out.model_dump()

        assert payload["series_returned"] == 2
        assert payload["series_total"] == 2
        assert payload["samples_returned"] == 1
        assert payload["samples_total"] == 1
        assert payload["truncated"] is False


async def test_compact_trimming_prefers_series_with_samples() -> None:
    empty = {"metric": {"tool": "idle"}, "samples": []}
    busy = {"metric": {"tool": "busy"}, "samples": [{"timestamp": 1.0, "value": 2.0}]}
    client = FakeClient(
        analyze={"dashboard_uid": "d", "panels": [{"series": [empty, busy]}]},
        query={"series": [empty, busy]},
    )

    analyzed = (
        await analyze_dashboard_health(client, dashboard_uid="d", max_series=1)
    ).model_dump()
    assert analyzed["panels"][0]["series"][0]["metric"] == {"tool": "busy"}
    assert analyzed["analysis_window"]["returned_range"]["points"] == 1

    queried = (
        await grafana_metrics_query(client, datasource_uid="ds", query="up", max_series=1)
    ).model_dump()
    assert queried["series"][0]["metric"] == {"tool": "busy"}


def test_panel_queries_follow_the_returned_panels() -> None:
    """MCP-014: a trimmed dashboard must not list queries for panels it did not return."""
    from incidentflow_mcp.tools.grafana import limit_panel_queries_to_returned_panels

    payload = {
        "dashboard": {
            "panels": [{"id": 1}, {"id": 2}],
            "panels_returned": 2,
            "panels_total": 5,
        },
        "panel_queries": [
            {"panel_id": 1, "expr": "a"},
            {"panel_id": 2, "expr": "b"},
            {"panel_id": 3, "expr": "c"},
            {"panel_id": 5, "expr": "d"},
        ],
    }
    limit_panel_queries_to_returned_panels(payload)

    assert [q["panel_id"] for q in payload["panel_queries"]] == [1, 2]
    assert payload["panel_queries_total"] == 4
    assert payload["panel_queries_returned"] == 2
    assert payload["truncated"] is True
    assert any("panel_limit" in warning for warning in payload["warnings"])


def test_panel_queries_untouched_when_all_panels_returned() -> None:
    from incidentflow_mcp.tools.grafana import limit_panel_queries_to_returned_panels

    payload = {
        "dashboard": {"panels": [{"id": 1}], "panels_returned": 1, "panels_total": 1},
        "panel_queries": [{"panel_id": 1, "expr": "a"}, {"panel_id": 9, "expr": "nested"}],
    }
    limit_panel_queries_to_returned_panels(payload)
    assert payload["panel_queries_returned"] == 2
    assert "truncated" not in payload


async def test_series_without_samples_are_summarized_not_returned() -> None:
    """Audit item 7: 26 of 38 series came back as {"samples": []}."""
    busy = {"metric": {"tool": "busy"}, "samples": [{"timestamp": 1.0, "value": 2.0}]}
    idle = [{"metric": {"tool": f"idle-{i}"}, "samples": []} for i in range(12)]
    client = FakeClient(query={"series": [*idle, busy]})

    result = (await grafana_metrics_query(client, datasource_uid="ds", query="up")).model_dump()

    assert [item["metric"] for item in result["series"]] == [{"tool": "busy"}]
    assert result["series_total"] == 13
    assert result["series_with_samples"] == 1
    assert result["empty_series"]["count"] == 12
    assert len(result["empty_series"]["labels"]) == 10
    assert result["empty_series"]["labels_truncated"] is True
    assert "truncated" not in result  # dropping empty series is not truncation
    assert any("no samples" in warning for warning in result["warnings"])


async def test_all_empty_series_report_no_data() -> None:
    client = FakeClient(query={"series": [{"metric": {"tool": "idle"}, "samples": []}]})

    result = (await grafana_metrics_query(client, datasource_uid="ds", query="up")).model_dump()

    assert result["series"] == []
    assert result["no_data"] is True
    assert result["empty_series"]["labels"] == [{"tool": "idle"}]


def test_dashboard_promql_is_returned_once() -> None:
    """Audit item 10: with include_queries the PromQL was repeated in panel targets."""
    from incidentflow_mcp.tools.grafana import dedupe_panel_query_expressions

    expr = "sum(rate(http_requests_total[5m]))"
    ds = {"type": "prometheus", "uid": "P1"}
    payload: dict[str, Any] = {
        "dashboard": {
            "panels": [
                {
                    "id": 2,
                    "datasource": ds,
                    "targets": [{"datasource": ds, "expr": expr, "refId": "A"}],
                }
            ]
        },
        "panel_queries": [{"panel_id": 2, "ref_id": "A", "expr": expr, "datasource_uid": "P1"}],
    }

    dedupe_panel_query_expressions(payload)

    import json

    assert json.dumps(payload).count(expr) == 1
    assert payload["dashboard"]["panels"][0]["targets"] == [
        {"refId": "A", "expr_ref": "panel_queries"}
    ]
