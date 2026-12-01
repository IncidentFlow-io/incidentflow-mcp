"""Registration for Knowledge MCP tools."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

import httpx
from pydantic import Field

from incidentflow_mcp.auth.context import get_current_auth_context
from incidentflow_mcp.mcp.context import ToolRegistrationContext
from incidentflow_mcp.mcp.entitlements import require_workspace_capability
from incidentflow_mcp.mcp.errors import structured_tool_exception
from incidentflow_mcp.mcp.input_types import (
    IntegrationName,
    KnowledgeIdType,
    KnowledgeSeverity,
    ProblemText,
    PublicDocumentType,
    ResponseMode,
    SearchableWorkspaceDocumentType,
    UpsertDocumentType,
    WorkspaceDocumentType,
)
from incidentflow_mcp.platform_api.entitlements_client import PlatformEntitlementsClient
from incidentflow_mcp.tools.contracts import ErrorCode
from incidentflow_mcp.tools.integration_guide import UnsafeIntegrationGuideTemplateError
from incidentflow_mcp.tools.integration_guide import guide_me as _guide_me
from incidentflow_mcp.tools.integration_guide import integration_guide as _integration_guide
from incidentflow_mcp.tools.knowledge_search_tools import (
    KnowledgeSearchAPIError,
    knowledge_get,
    private_knowledge_search,
    public_knowledge_search,
)
from incidentflow_mcp.tools.knowledge_tools import knowledge_upsert
from incidentflow_mcp.tools.memory_tools import MemoryAPIError

TokenWorkspaceResolver = Callable[[], str | None]


# Upstream per-scope lists that duplicate the canonical ``results`` list.
_LEGACY_RESULT_KEYS = ("publicResults", "workspaceResults")
# Same objects as ``results`` under the docs-search name; never returned twice.
_DUPLICATE_RESULT_KEYS = ("matches", "items")


def _normalize_search_response(
    payload: Any, *, query: str, scope: str, response_mode: str = "compact"
) -> dict[str, Any]:
    """Adapter (review #9): surface a normalized {query, scope, results, total}
    view over the platform-api search payload while keeping upstream fields.

    ``results`` is the single canonical list. The upstream ``publicResults`` /
    ``workspaceResults`` lists hold the same objects, so they are dropped by
    default and kept only in ``response_mode="full"`` for older clients, flagged
    in ``deprecated_fields``.
    """
    if not isinstance(payload, dict):
        return {"query": query, "scope": scope, "results": [], "total": 0}
    results = (
        payload.get("results")
        or (payload.get("publicResults") if scope == "public" else payload.get("workspaceResults"))
        or payload.get("matches")
        or payload.get("items")
        or []
    )
    normalized = dict(payload)
    normalized.setdefault("query", query)
    normalized.setdefault("scope", scope)
    normalized["results"] = results if isinstance(results, list) else []
    if not isinstance(normalized.get("total"), int):
        normalized["total"] = len(normalized["results"])
    for key in _DUPLICATE_RESULT_KEYS:
        normalized.pop(key, None)
    legacy = [key for key in _LEGACY_RESULT_KEYS if key in normalized]
    if response_mode == "full":
        if legacy:
            normalized["deprecated_fields"] = legacy
    else:
        for key in legacy:
            normalized.pop(key)
    return normalized


def register_knowledge_tools(
    ctx: ToolRegistrationContext,
    *,
    current_token_workspace_id: TokenWorkspaceResolver,
) -> None:
    entitlements = PlatformEntitlementsClient(ctx.settings)

    def _workspace(workspace_id: str | None = None) -> str:
        # Workspace scope is server-owned. An MCP/LLM argument may at most be
        # checked for an attempted cross-tenant request; it is never selected as
        # the authoritative scope.
        authenticated_workspace_id = current_token_workspace_id()
        local_default_workspace_id = (
            ctx.settings.mcp_default_workspace_id
            if ctx.settings.runtime_environment() == "dev" and get_current_auth_context() is None
            else None
        )
        wid = authenticated_workspace_id or local_default_workspace_id
        if workspace_id and workspace_id != wid:
            raise ValueError("workspace_id does not match the authenticated workspace context")
        if not wid:
            raise ValueError(
                "workspace_id is required from auth context. For local development, set "
                "MCP_DEFAULT_WORKSPACE_ID."
            )
        return wid

    @ctx.mcp.tool(**ctx.metadata("public_knowledge_search"))
    async def public_knowledge_search_tool(
        query: str,
        document_type: PublicDocumentType | None = None,
        integration: IntegrationName | None = None,
        component: str | None = None,
        response_mode: Literal["compact", "full"] = "compact",
        limit: Annotated[int, Field(ge=1, le=20)] = 8,
    ) -> dict[str, Any]:
        try:
            payload = await public_knowledge_search(
                settings=ctx.settings,
                query=query,
                document_type=document_type,
                integration=integration,
                component=component,
                response_mode=response_mode,
                limit=limit,
            )
            return _normalize_search_response(
                payload, query=query, scope="public", response_mode=response_mode
            )
        except KnowledgeSearchAPIError as exc:
            return structured_tool_exception(exc, code=ErrorCode.UPSTREAM_ERROR)

    @ctx.mcp.tool(**ctx.metadata("integration_guide"))
    async def integration_guide_tool(
        integration: Literal["kubernetes", "slack", "grafana", "argocd"] | None = None,
        goal: Literal["install", "configure", "verify", "upgrade", "troubleshoot", "uninstall"]
        | None = None,
        question: str | None = None,
        method: str | None = None,
        environment: str | None = None,
        version: str | None = None,
        problem: ProblemText | None = None,
        context: dict[str, Any] | None = None,
        response_mode: Literal["compact", "full"] = "compact",
    ) -> dict[str, Any]:
        try:
            if integration is not None and goal is not None:
                result = await _integration_guide(
                    ctx.settings,
                    integration=integration,
                    goal=goal,
                    method=method,
                    environment=environment,
                    version=version,
                    problem=problem,
                    context=context,
                    response_mode=response_mode,
                )
            elif question:
                # Free-text question: route to the matching integration and goal.
                result = await _guide_me(
                    ctx.settings, question=question, context=context, response_mode=response_mode
                )
            else:
                raise ValueError("Provide integration and goal, or a free-text question to route.")
        except UnsafeIntegrationGuideTemplateError as exc:
            return structured_tool_exception(exc, code=ErrorCode.CONFLICT)
        except KnowledgeSearchAPIError as exc:
            return structured_tool_exception(exc, code=ErrorCode.UPSTREAM_ERROR)
        except ValueError as exc:
            return structured_tool_exception(exc, code=ErrorCode.INVALID_ARGUMENT)
        return result.model_dump(mode="json")

    @ctx.mcp.tool(**ctx.metadata("private_knowledge_search"))
    async def private_knowledge_search_tool(
        query: str,
        document_type: SearchableWorkspaceDocumentType | None = None,
        service: str | None = None,
        environment: str | None = None,
        response_mode: Literal["compact", "full"] = "compact",
        limit: Annotated[int, Field(ge=1, le=20)] = 8,
    ) -> dict[str, Any]:
        denied = await require_workspace_capability(
            entitlements, workspace_id=_workspace(), write=False
        )
        if denied is not None:
            return denied
        try:
            payload = await private_knowledge_search(
                settings=ctx.settings,
                workspace_id=_workspace(),
                query=query,
                document_type=document_type,
                service=service,
                environment=environment,
                response_mode=response_mode,
                limit=limit,
            )
            return _normalize_search_response(
                payload, query=query, scope="workspace", response_mode=response_mode
            )
        except (KnowledgeSearchAPIError, ValueError) as exc:
            return structured_tool_exception(
                exc,
                code=ErrorCode.INVALID_ARGUMENT
                if isinstance(exc, ValueError)
                else ErrorCode.UPSTREAM_ERROR,
            )

    @ctx.mcp.tool(**ctx.metadata("knowledge_get"))
    async def knowledge_get_tool(
        id: str,
        id_type: KnowledgeIdType = "auto",
        document_type: WorkspaceDocumentType | None = None,
        response_mode: ResponseMode = "full",
    ) -> dict[str, Any]:
        denied = await require_workspace_capability(
            entitlements, workspace_id=_workspace(), write=False
        )
        if denied is not None:
            return denied
        try:
            return await knowledge_get(
                settings=ctx.settings,
                workspace_id=_workspace(),
                id=id,
                id_type=id_type,
                document_type=document_type,
                response_mode=response_mode,
            )
        except (KnowledgeSearchAPIError, ValueError) as exc:
            return structured_tool_exception(
                exc,
                code=ErrorCode.INVALID_ARGUMENT
                if isinstance(exc, ValueError)
                else ErrorCode.UPSTREAM_ERROR,
            )

    @ctx.mcp.tool(**ctx.metadata("knowledge_upsert"))
    async def knowledge_upsert_tool(
        document_type: UpsertDocumentType,
        title: str,
        text: str,
        id: str | None = None,
        service: str | None = None,
        cluster: str | None = None,
        namespace: str | None = None,
        severity: KnowledgeSeverity | None = None,
        status: str | None = None,
        started_at: str | None = None,
        tags: list[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        denied = await require_workspace_capability(
            entitlements,
            workspace_id=_workspace(),
            write=True,
            limit_key="limit.workspace_memory_items",
        )
        if denied is not None:
            return denied
        try:
            return await knowledge_upsert(
                settings=ctx.settings,
                workspace_id=_workspace(),
                document_type=document_type,
                title=title,
                text=text,
                id=id,
                service=service,
                cluster=cluster,
                namespace=namespace,
                severity=severity,
                status=status,
                started_at=started_at,
                tags=tags,
                dry_run=dry_run,
            )
        except (httpx.HTTPError, ValueError) as exc:
            # Conflict, validation, permission, rate limit, timeout and transient
            # upstream failures keep distinct codes (see errors.map_exception).
            return structured_tool_exception(exc)
        except MemoryAPIError as exc:
            return structured_tool_exception(exc, code=ErrorCode.UPSTREAM_ERROR)
