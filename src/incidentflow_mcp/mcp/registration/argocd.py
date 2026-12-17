"""Registration for Argo CD MCP tools."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

import httpx
from pydantic import Field

from incidentflow_mcp.integrations import IntegrationStatusService
from incidentflow_mcp.mcp.context import ToolRegistrationContext
from incidentflow_mcp.mcp.errors import (
    structured_guard_error,
    structured_tool_exception,
    tool_error,
)
from incidentflow_mcp.platform_api.argocd_client import PlatformArgoCDClient
from incidentflow_mcp.tools import argocd as argocd_tools
from incidentflow_mcp.tools.contracts import ErrorCode

WorkspaceResolver = Callable[[str | None], str]
TokenWorkspaceResolver = Callable[[], str | None]

_HEALTHY_STATUS_VALUES = {"ok", "healthy", "connected", "available", "success"}


def _argocd_health_is_healthy(payload: dict[str, Any]) -> bool:
    """Best-effort normalized health boolean derived from the upstream health payload."""

    if isinstance(payload.get("healthy"), bool):
        return payload["healthy"]
    if payload.get("connected") is True:
        return True
    status = str(payload.get("status") or "").strip().lower()
    if status in _HEALTHY_STATUS_VALUES:
        return True
    if payload.get("error") or payload.get("error_message"):
        return False
    # No explicit signal: consider healthy when a server responded with a version.
    return bool(payload.get("argocd_version") or payload.get("server_url"))


def _is_missing_route(response: httpx.Response) -> bool:
    if response.status_code == 405:
        return True
    if response.status_code != 404:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    # platform-api answers an unknown route with {"code": "http_error", "message":
    # "Not Found"}; a missing integration is {"code": "not_found", ...}.
    if body.get("code") == "http_error" and body.get("message") == "Not Found":
        return True
    return "code" not in body and body.get("detail") == "Not Found"


def register_argocd_tools(
    ctx: ToolRegistrationContext,
    *,
    resolve_workspace_id: WorkspaceResolver,
    current_token_workspace_id: TokenWorkspaceResolver,
) -> None:
    def _argocd_client() -> PlatformArgoCDClient:
        resolved_workspace_id = resolve_workspace_id(current_token_workspace_id())
        return PlatformArgoCDClient(ctx.settings, workspace_id=resolved_workspace_id)

    def _refresh_cached_status() -> None:
        # platform-api stores the live application count on a successful list or
        # health call; drop our short status cache so the next status read sees it.
        try:
            IntegrationStatusService.invalidate_workspace(
                resolve_workspace_id(current_token_workspace_id())
            )
        except Exception:  # best effort; the read already succeeded
            return

    @ctx.mcp.tool(**ctx.metadata("argocd_connection_health"))
    async def argocd_connection_health(integration_id: str | None = None) -> dict[str, Any]:
        guard = await ctx.resolve_tool_guard("argocd_connection_health")
        if isinstance(guard, str):
            return structured_guard_error(guard)
        try:
            result = await argocd_tools.argocd_connection_health(
                _argocd_client(), integration_id=integration_id
            )
        except httpx.HTTPStatusError as exc:
            return structured_tool_exception(exc)
        payload = result.model_dump(mode="json")
        # Normalized integration-state boolean (req #9): derive from the upstream
        # health payload without introducing a second `ok`/`status` field.
        payload["healthy"] = _argocd_health_is_healthy(payload)
        if payload["healthy"]:
            _refresh_cached_status()
        return payload

    @ctx.mcp.tool(**ctx.metadata("argocd_list_applications"))
    async def argocd_list_applications(
        integration_id: str | None = None,
        search: str | None = None,
        project: str | None = None,
        namespace: str | None = None,
        destination_cluster: str | None = None,
        health_status: str | None = None,
        sync_status: str | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> dict[str, Any]:
        guard = await ctx.resolve_tool_guard("argocd_list_applications")
        if isinstance(guard, str):
            return structured_guard_error(guard)
        try:
            result = await argocd_tools.argocd_list_applications(
                _argocd_client(),
                integration_id=integration_id,
                search=search,
                project=project,
                namespace=namespace,
                destination_cluster=destination_cluster,
                health_status=health_status,
                sync_status=sync_status,
                limit=limit,
            )
        except httpx.HTTPStatusError as exc:
            return structured_tool_exception(exc, code="ARGOCD_HTTP_ERROR")
        payload = result.model_dump(mode="json")
        if payload.get("ok") is not False:
            _refresh_cached_status()
        return payload

    @ctx.mcp.tool(**ctx.metadata("argocd_get_application"))
    async def argocd_get_application(
        name: Annotated[str, Field(min_length=1)],
        integration_id: str | None = None,
        response_mode: Literal["compact", "full"] = "compact",
        history_limit: Annotated[int, Field(ge=1, le=20)] = 5,
        include: list[Literal["sync_history", "last_operation"]] | None = None,
        sync_history_limit: Annotated[int, Field(ge=1, le=100)] = 20,
        resource_limit: Annotated[int, Field(ge=1, le=200)] = 10,
    ) -> dict[str, Any]:
        guard = await ctx.resolve_tool_guard("argocd_get_application")
        if isinstance(guard, str):
            return structured_guard_error(guard)
        sections = frozenset(include or ())
        # MCP-014: with include=sync_history the embedded application.history never
        # returns more entries than the sync_history_limit the caller asked for.
        if "sync_history" in sections:
            history_limit = min(history_limit, sync_history_limit)
        try:
            # One platform-api read: the include sections come from the same payload.
            result = await argocd_tools.argocd_get_application(
                _argocd_client(),
                name=name,
                integration_id=integration_id,
                response_mode=response_mode,
                history_limit=history_limit,
                include=sections,
                sync_history_limit=sync_history_limit,
                resource_limit=resource_limit,
            )
        except httpx.HTTPStatusError as exc:
            return structured_tool_exception(exc, code="ARGOCD_HTTP_ERROR")
        return result.model_dump(mode="json")

    @ctx.mcp.tool(**ctx.metadata("argocd_get_application_resources"))
    async def argocd_get_application_resources(
        name: Annotated[str, Field(min_length=1)],
        integration_id: str | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        response_mode: Literal["compact", "full"] = "compact",
    ) -> dict[str, Any]:
        guard = await ctx.resolve_tool_guard("argocd_get_application_resources")
        if isinstance(guard, str):
            return structured_guard_error(guard)
        try:
            result = await argocd_tools.argocd_get_application_resources(
                _argocd_client(),
                name=name,
                integration_id=integration_id,
                limit=limit,
                response_mode=response_mode,
            )
        except httpx.HTTPStatusError as exc:
            return structured_tool_exception(exc, code="ARGOCD_HTTP_ERROR")
        return result.model_dump(mode="json")

    @ctx.mcp.tool(**ctx.metadata("argocd_find_recent_deployments"))
    async def argocd_find_recent_deployments(
        integration_id: str | None = None,
        project: str | None = None,
        namespace: str | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        application: Annotated[str | None, Field(min_length=1, max_length=253)] = None,
        mode: Literal["latest", "history"] = "latest",
        since: Annotated[str | None, Field(max_length=64)] = None,
        until: Annotated[str | None, Field(max_length=64)] = None,
        cursor: Annotated[str | None, Field(max_length=256)] = None,
    ) -> dict[str, Any]:
        guard = await ctx.resolve_tool_guard("argocd_find_recent_deployments")
        if isinstance(guard, str):
            return structured_guard_error(guard)
        try:
            result = await argocd_tools.argocd_find_recent_deployments(
                _argocd_client(),
                integration_id=integration_id,
                project=project,
                namespace=namespace,
                limit=limit,
                application=application,
                mode=mode,
                since=since,
                until=until,
                cursor=cursor,
            )
        except httpx.HTTPStatusError as exc:
            return structured_tool_exception(exc, code="ARGOCD_HTTP_ERROR")
        return result.model_dump(mode="json")

    @ctx.mcp.tool(**ctx.metadata("argocd_analyze_application"))
    async def argocd_analyze_application(
        name: Annotated[str, Field(min_length=1)],
        integration_id: str | None = None,
        response_mode: Literal["compact", "full"] = "compact",
        history_limit: Annotated[int, Field(ge=1, le=20)] = 5,
    ) -> dict[str, Any]:
        guard = await ctx.resolve_tool_guard("argocd_analyze_application")
        if isinstance(guard, str):
            return structured_guard_error(guard)
        try:
            result = await argocd_tools.argocd_analyze_application(
                _argocd_client(),
                name=name,
                integration_id=integration_id,
                response_mode=response_mode,
                history_limit=history_limit,
            )
        except httpx.HTTPStatusError as exc:
            return structured_tool_exception(exc, code="ARGOCD_HTTP_ERROR")
        return result.model_dump(mode="json")

    @ctx.mcp.tool(**ctx.metadata("argocd_get_application_diff"))
    async def argocd_get_application_diff(
        name: Annotated[str, Field(min_length=1, max_length=253)],
        integration_id: str | None = None,
        resource_kind: Annotated[str | None, Field(min_length=1, max_length=253)] = None,
        resource_name: Annotated[str | None, Field(min_length=1, max_length=253)] = None,
        namespace: Annotated[str | None, Field(min_length=1, max_length=253)] = None,
        only_changed: bool = True,
        limit: Annotated[int | None, Field(ge=1, le=200)] = None,
        response_mode: Literal["compact", "full"] = "compact",
    ) -> dict[str, Any]:
        guard = await ctx.resolve_tool_guard("argocd_get_application_diff")
        if isinstance(guard, str):
            return structured_guard_error(guard)
        try:
            result = await argocd_tools.argocd_get_application_diff(
                _argocd_client(),
                name=name,
                integration_id=integration_id,
                resource_kind=resource_kind,
                resource_name=resource_name,
                namespace=namespace,
                only_changed=only_changed,
                limit=limit,
                response_mode=response_mode,
            )
        except httpx.HTTPStatusError as exc:
            if _is_missing_route(exc.response):
                # platform-api predates the diff endpoint (deploy order: platform-api
                # first). A missing integration is a 404 too, but it carries a code.
                return tool_error(
                    ErrorCode.INTEGRATION_UNAVAILABLE,
                    "Argo CD diff is not available yet: platform-api must be upgraded "
                    "first. argocd_analyze_application and argocd_get_application_resources "
                    "still work.",
                    retryable=False,
                    details={"reason": "platform_api_endpoint_missing"},
                )
            return structured_tool_exception(exc, code="ARGOCD_HTTP_ERROR")
        return result.model_dump(mode="json")
