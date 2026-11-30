"""Regression coverage for the Grafana panel-view MCP response shape."""

from __future__ import annotations

import pytest
from jsonschema import Draft202012Validator

from incidentflow_mcp.mcp.compatibility.fastmcp_contracts import run_tool_with_structured_errors
from incidentflow_mcp.tools.contracts import build_output_schema

PANEL_VIEW = {
    "version": "1",
    "panel": {"id": 5, "title": "Request rate", "type": "timeseries"},
    "dashboard": {"uid": "platform", "title": "Platform"},
    "source": {"type": "grafana", "datasourceUid": "prom"},
    "visualization": {"type": "line", "stacked": False, "showLegend": True, "showTooltip": True},
    "timeRange": {"from": 1000, "to": 2000},
    "variables": {},
    "series": [],
    "data": [],
    "annotations": [],
    "links": {"grafana": "https://grafana.test/d/platform?viewPanel=5"},
    "warnings": [],
}


@pytest.mark.asyncio
async def test_panel_view_response_wraps_the_payload_once() -> None:
    class Metadata:
        async def call_fn_with_arg_validation(self, *args: object, **kwargs: object) -> object:
            return PANEL_VIEW

    class Tool:
        name = "grafana_get_panel_view"
        fn_metadata = Metadata()
        fn = object()
        is_async = True
        context_kwarg = None
        _if_output_validator = Draft202012Validator(build_output_schema(name))

    response = await run_tool_with_structured_errors(Tool(), {})

    assert response["status"] == "success"
    assert response["data"]["version"] == "1"
    assert response["data"]["panel"]["id"] == 5
    assert "structuredContent" not in response["data"]


def test_panel_view_counts_come_from_platform_query_metadata() -> None:
    """MCP-005: samples_total is the pre-downsampling count, not len(data)."""
    from incidentflow_mcp.tools.grafana import _with_panel_view_cardinality

    payload = _with_panel_view_cardinality(
        {
            "data": [{"timestamp": 1}, {"timestamp": 2}],
            "series": [{"key": "series_0"}],
            "warnings": ["target A is an instant query in Grafana; shown over the selected range"],
            "query": {
                "mode": "range",
                "samplesTotal": 60,
                "samplesReturned": 2,
                "downsampled": True,
            },
        }
    )
    assert payload["samples_total"] == 60
    assert payload["samples_returned"] == 2
    assert payload["truncated"] is True

    plain = _with_panel_view_cardinality(
        {
            "data": [{"timestamp": 1}],
            "warnings": ["instant"],
            "query": {"samplesTotal": 1, "samplesReturned": 1, "downsampled": False},
        }
    )
    assert plain["truncated"] is False


def test_panel_view_reports_series_truncation_from_platform() -> None:
    from incidentflow_mcp.tools.grafana import _with_panel_view_cardinality

    payload = _with_panel_view_cardinality(
        {
            "data": [{"timestamp": 1}],
            "series": [{"key": f"series_{i}"} for i in range(20)],
            "query": {
                "samplesTotal": 1,
                "samplesReturned": 1,
                "downsampled": False,
                "seriesTotal": 25,
            },
        }
    )
    assert payload["series_returned"] == 20
    assert payload["series_total"] == 25
    assert payload["truncated"] is True
