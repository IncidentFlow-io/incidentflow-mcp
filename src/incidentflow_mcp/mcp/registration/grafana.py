"""Registration for Grafana MCP tools."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

import httpx
from pydantic import Field

from incidentflow_mcp.mcp.context import ToolRegistrationContext
from incidentflow_mcp.mcp.errors import (
    structured_guard_error,
    structured_tool_exception,
    tool_error,
)
from incidentflow_mcp.platform_api.grafana_client import PlatformGrafanaClient
from incidentflow_mcp.tools import grafana as grafana_tools
from incidentflow_mcp.tools.contracts import ErrorCode

WorkspaceResolver = Callable[[str | None], str]
TokenWorkspaceResolver = Callable[[], str | None]


def register_grafana_tools(
    ctx: ToolRegistrationContext,
    *,
    resolve_workspace_id: WorkspaceResolver,
    current_token_workspace_id: TokenWorkspaceResolver,
) -> None:
    def _grafana_client(workspace_id: str | None) -> PlatformGrafanaClient:
        _ = workspace_id
        resolved_workspace_id = resolve_workspace_id(current_token_workspace_id())
        return PlatformGrafanaClient(ctx.settings, workspace_id=resolved_workspace_id)

    @ctx.mcp.tool(**ctx.metadata("grafana_connection_health"))
    async def grafana_connection_health(workspace_id: str | None = None) -> dict[str, Any]:
        guard = await ctx.resolve_tool_guard("grafana_connection_health")
        if isinstance(guard, str):
            return structured_guard_error(guard)
        try:
            result = await grafana_tools.grafana_connection_health(_grafana_client(workspace_id))
        except httpx.HTTPStatusError as exc:
            return structured_tool_exception(exc, code="GRAFANA_HTTP_ERROR")
        return result.model_dump(mode="json")

    @ctx.mcp.tool(**ctx.metadata("grafana_list_dashboards"))
    async def grafana_list_dashboards(workspace_id: str | None = None) -> dict[str, Any]:
        guard = await ctx.resolve_tool_guard("grafana_list_dashboards")
        if isinstance(guard, str):
            return structured_guard_error(guard)
        try:
            result = await grafana_tools.grafana_list_dashboards(_grafana_client(workspace_id))
        except httpx.HTTPStatusError as exc:
            return structured_tool_exception(exc, code="GRAFANA_HTTP_ERROR")
        return result.model_dump(mode="json")

    @ctx.mcp.tool(**ctx.metadata("grafana_get_dashboard"))
    async def grafana_get_dashboard(
        dashboard_uid: str,
        workspace_id: str | None = None,
        response_mode: Literal["compact", "full"] = "compact",
        panel_limit: Annotated[int, Field(ge=1, le=100)] = 20,
        include_queries: bool = False,
    ) -> dict[str, Any]:
        guard = await ctx.resolve_tool_guard("grafana_get_dashboard")
        if isinstance(guard, str):
            return structured_guard_error(guard)
        client = _grafana_client(workspace_id)
        try:
            result = await grafana_tools.grafana_get_dashboard(
                client,
                dashboard_uid=dashboard_uid,
                response_mode=response_mode,
                panel_limit=panel_limit,
            )
            if include_queries:
                extracted = await grafana_tools.grafana_extract_panel_queries(
                    client, dashboard_uid=dashboard_uid
                )
                result.panel_queries = extracted.queries
        except httpx.HTTPStatusError as exc:
            return structured_tool_exception(exc, code="GRAFANA_HTTP_ERROR")
        payload = result.model_dump(mode="json")
        if not include_queries:
            payload.pop("panel_queries", None)
        elif response_mode == "compact":
            grafana_tools.limit_panel_queries_to_returned_panels(payload)
            grafana_tools.dedupe_panel_query_expressions(payload)
        return payload

    @ctx.mcp.tool(**ctx.metadata("grafana_metrics_query"))
    async def grafana_metrics_query(
        datasource_uid: str,
        query: str,
        time: str | None = None,
        start: str | None = None,
        end: str | None = None,
        step: str | None = None,
        workspace_id: str | None = None,
        response_mode: Literal["compact", "full"] = "compact",
        max_series: Annotated[int, Field(ge=1, le=100)] = 20,
        max_points: Annotated[int, Field(ge=1, le=1000)] = 120,
    ) -> dict[str, Any]:
        if (start, end, step).count(None) in (1, 2):
            return tool_error(
                ErrorCode.INVALID_ARGUMENT,
                "A range query needs start, end and step together; omit all three "
                "for an instant query.",
            )
        guard = await ctx.resolve_tool_guard("grafana_metrics_query")
        if isinstance(guard, str):
            return structured_guard_error(guard)
        if start is None or end is None or step is None:
            # All three are absent here: an instant query.
            try:
                instant = await grafana_tools.grafana_metrics_query(
                    _grafana_client(workspace_id),
                    datasource_uid=datasource_uid,
                    query=query,
                    time=time,
                    response_mode=response_mode,
                    max_series=max_series,
                    max_points=max_points,
                )
            except httpx.HTTPStatusError as exc:
                return structured_tool_exception(exc, code="GRAFANA_HTTP_ERROR")
            return instant.model_dump(mode="json")
        try:
            result = await grafana_tools.grafana_metrics_query_range(
                _grafana_client(workspace_id),
                datasource_uid=datasource_uid,
                query=query,
                start=start,
                end=end,
                step=step,
                response_mode=response_mode,
                max_series=max_series,
                max_points=max_points,
            )
        except httpx.HTTPStatusError as exc:
            return structured_tool_exception(exc, code="GRAFANA_HTTP_ERROR")
        return result.model_dump(mode="json")

    @ctx.mcp.tool(**ctx.metadata("analyze_dashboard_health"))
    async def analyze_dashboard_health(
        dashboard_uid: str,
        start: str = "now-6h",
        end: str = "now",
        step: str | None = None,
        workspace_id: str | None = None,
        response_mode: Literal["compact", "full"] = "compact",
        panel_limit: Annotated[int, Field(ge=1, le=50)] = 10,
        max_series: Annotated[int, Field(ge=1, le=100)] = 20,
        max_points: Annotated[int, Field(ge=1, le=1000)] = 120,
    ) -> dict[str, Any]:
        guard = await ctx.resolve_tool_guard("analyze_dashboard_health")
        if isinstance(guard, str):
            return structured_guard_error(guard)
        try:
            result = await grafana_tools.analyze_dashboard_health(
                _grafana_client(workspace_id),
                dashboard_uid=dashboard_uid,
                start=start,
                end=end,
                step=step,
                response_mode=response_mode,
                panel_limit=panel_limit,
                max_series=max_series,
                max_points=max_points,
            )
        except httpx.HTTPStatusError as exc:
            return structured_tool_exception(exc, code="GRAFANA_HTTP_ERROR")
        return result.model_dump(mode="json")

    @ctx.mcp.tool(**ctx.metadata("grafana_get_panel_view"))
    async def grafana_get_panel_view(
        dashboard_uid: Annotated[
            str,
            Field(
                description=(
                    "Grafana dashboard UID, URL slug, or exact allow-listed title. "
                    "Find it with grafana_list_dashboards when unknown."
                )
            ),
        ],
        panel_id: Annotated[
            int,
            Field(
                ge=1,
                description=(
                    "Grafana panel id of one timeseries panel. Find it with "
                    "grafana_get_dashboard when unknown."
                ),
            ),
        ],
        start: str = "now-1h",
        end: str = "now",
        variables: dict[str, str | list[str]] | None = None,
        max_points: Annotated[int, Field(ge=1, le=500)] = 300,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        guard = await ctx.resolve_tool_guard("grafana_get_panel_view")
        if isinstance(guard, str):
            return structured_guard_error(guard)
        try:
            result = await grafana_tools.grafana_get_panel_view(
                _grafana_client(workspace_id),
                dashboard_uid=dashboard_uid,
                panel_id=panel_id,
                start=start,
                end=end,
                variables=variables or {},
                max_points=max_points,
            )
        except httpx.HTTPStatusError as exc:
            return structured_tool_exception(exc, code="GRAFANA_HTTP_ERROR")
        # The common FastMCP wrapper owns the CallToolResult and response
        # envelope.  Hand it the panel payload directly; returning a
        # CallToolResult-shaped dict here would put its `structuredContent`
        # inside envelope.data and violate the published output schema.
        return result.model_dump(mode="json")
