"""Unified IncidentFlow knowledge search tool."""

from __future__ import annotations

import logging
import uuid
from typing import Any, Literal

import httpx

from incidentflow_mcp.config import Settings
from incidentflow_mcp.observability.tracing import get_tracer, inject_trace_headers

logger = logging.getLogger(__name__)

KnowledgeScope = Literal["public", "workspace", "combined"]


class KnowledgeSearchAPIError(Exception):
    pass


class PlatformAPIKnowledgeClient:
    def __init__(self, settings: Settings) -> None:
        if not settings.platform_api_base_url:
            raise ValueError("PLATFORM_API_BASE_URL is required for knowledge search")
        self._base = settings.platform_api_base_url.rstrip("/")
        self._timeout = settings.platform_api_timeout_seconds
        self._internal_key = (
            settings.platform_api_internal_api_key.get_secret_value()
            if settings.platform_api_internal_api_key
            else None
        )

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._internal_key:
            headers["X-Internal-Api-Key"] = self._internal_key
        return headers

    async def search(
        self,
        *,
        workspace_id: str | None,
        query: str,
        scope: KnowledgeScope = "combined",
        document_type: str | None = None,
        service: str | None = None,
        environment: str | None = None,
        response_mode: str = "compact",
        limit: int = 8,
    ) -> dict[str, Any]:
        tracer = get_tracer()
        with tracer.start_as_current_span("knowledge.search") as span:
            span.set_attribute("knowledge.scope", scope)
            span.set_attribute("knowledge.limit", limit)
            if workspace_id:
                span.set_attribute("workspace.id", workspace_id)
            body: dict[str, Any] = {
                "query": query,
                "scope": scope,
                "limit": limit,
                "response_mode": response_mode
                if response_mode in {"compact", "full"}
                else "compact",
            }
            if workspace_id:
                body["workspace_id"] = workspace_id
            if document_type:
                body["document_type"] = document_type
            if service:
                body["service"] = service
            if environment:
                body["environment"] = environment

            headers = self._headers()
            inject_trace_headers(headers)
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.post(
                    f"{self._base}/internal/knowledge/search",
                    json=body,
                    headers=headers,
                )
                response.raise_for_status()
                payload = response.json()
                span.set_attribute(
                    "knowledge.workspace_results_count",
                    len(payload.get("workspaceResults", [])),
                )
                span.set_attribute(
                    "knowledge.public_results_count",
                    len(payload.get("publicResults", [])),
                )
                return payload  # type: ignore[return-value]

    async def search_docs(
        self,
        *,
        query: str,
        limit: int = 5,
        document_type: str | None = None,
        integration: str | None = None,
        installation_method: str | None = None,
        component: str | None = None,
        product_version: str | None = None,
    ) -> dict[str, Any]:
        """Search only the public documentation collection with docs filters.

        Targets ``/internal/docs/search`` (not the combined knowledge endpoint) so
        the ``integration`` / ``installation_method`` / ``component`` /
        ``product_version`` filters apply. Returns ``{"matches": [...]}``.
        """
        tracer = get_tracer()
        with tracer.start_as_current_span("docs.search") as span:
            span.set_attribute("docs.limit", limit)
            body: dict[str, Any] = {"query": query, "limit": limit}
            if document_type:
                body["document_type"] = document_type
            if integration:
                body["integration"] = integration
            if installation_method:
                body["installation_method"] = installation_method
            if component:
                body["component"] = component
            if product_version:
                body["product_version"] = product_version

            headers = self._headers()
            inject_trace_headers(headers)
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.post(
                    f"{self._base}/internal/docs/search",
                    json=body,
                    headers=headers,
                )
                response.raise_for_status()
                payload = response.json()
                span.set_attribute("docs.matches_count", len(payload.get("matches", [])))
                return payload  # type: ignore[return-value]

    async def get(
        self,
        *,
        workspace_id: str,
        id: str,
        id_type: str = "auto",
        document_type: str | None = None,
        response_mode: str = "full",
    ) -> dict[str, Any]:
        tracer = get_tracer()
        with tracer.start_as_current_span("knowledge.get") as span:
            span.set_attribute("workspace.id", workspace_id)
            span.set_attribute("knowledge.id_type", id_type)
            body: dict[str, Any] = {
                "workspace_id": workspace_id,
                "id": id,
                "id_type": id_type,
                "response_mode": response_mode if response_mode in {"compact", "full"} else "full",
            }
            if document_type:
                body["document_type"] = document_type

            headers = self._headers()
            inject_trace_headers(headers)
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.post(
                    f"{self._base}/internal/knowledge/get",
                    json=body,
                    headers=headers,
                )
                response.raise_for_status()
                payload = response.json()
                span.set_attribute("knowledge.found", bool(payload.get("found")))
                span.set_attribute("knowledge.status", str(payload.get("status")))
                return payload  # type: ignore[return-value]


def normalize_knowledge_ids(item: Any) -> Any:
    """Give a workspace knowledge item the one v1 id contract, whatever platform sent.

    ``document_id`` is canonical; ``knowledge_id`` always equals it; ``ui_id`` is
    the web UI entry UUID and ``entry_id`` always equals it. Older platform-api
    builds sent ``knowledge_id`` empty or null and no ``ui_id`` in search results.
    """

    if not isinstance(item, dict) or item.get("sourceScope") == "public":
        return item
    metadata = item.get("metadata")
    if not isinstance(metadata, dict):
        return item
    document_id = (
        metadata.get("document_id") or metadata.get("knowledge_id") or metadata.get("incident_id")
    ) or None
    ui_id = metadata.get("ui_id") or metadata.get("entry_id") or None
    # ``incident_id`` on a knowledge record is a free label ("qdrant-2026-05-30",
    # "INC-77"), not necessarily an IncidentFlow incident. Only a UUID can name one,
    # so say explicitly which id incident_summary accepts.
    incident_uuid = _as_uuid(metadata.get("incident_id"))
    metadata.update(
        {
            "document_id": document_id,
            "knowledge_id": document_id,
            "ui_id": ui_id,
            "entry_id": ui_id,
            "point_id": metadata.get("point_id") or None,
            "incidentflow_incident_id": incident_uuid,
            "incident_summary_supported": incident_uuid is not None,
        }
    )
    return item


def _as_uuid(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return str(uuid.UUID(value.strip()))
    except ValueError:
        return None


def _normalize_search_payload(payload: dict[str, Any]) -> dict[str, Any]:
    for key in ("workspaceResults", "workspace_results", "results"):
        items = payload.get(key)
        if isinstance(items, list):
            for item in items:
                normalize_knowledge_ids(item)
    return payload


def _normalize_get_payload(payload: dict[str, Any]) -> dict[str, Any]:
    normalize_knowledge_ids(payload.get("result"))
    matches = payload.get("matches")
    if isinstance(matches, list):
        for item in matches:
            normalize_knowledge_ids(item)
    return payload


async def incidentflow_knowledge_search(
    settings: Settings,
    *,
    workspace_id: str | None,
    query: str,
    scope: KnowledgeScope = "combined",
    document_type: str | None = None,
    service: str | None = None,
    environment: str | None = None,
    response_mode: str = "compact",
    limit: int = 8,
) -> dict[str, Any]:
    client = PlatformAPIKnowledgeClient(settings)
    try:
        payload = await client.search(
            workspace_id=workspace_id,
            query=query,
            scope=scope,
            document_type=document_type,
            service=service,
            environment=environment,
            response_mode=response_mode,
            limit=limit,
        )
        return _normalize_search_payload(payload)
    except httpx.HTTPStatusError as exc:
        logger.warning("knowledge search failed status=%s", exc.response.status_code)
        raise KnowledgeSearchAPIError(
            f"IncidentFlow knowledge search failed: HTTP {exc.response.status_code}"
        ) from exc
    except Exception as exc:
        logger.warning("knowledge search error: %s", exc)
        raise KnowledgeSearchAPIError(f"IncidentFlow knowledge search error: {exc}") from exc


async def public_knowledge_search(
    settings: Settings,
    *,
    query: str,
    document_type: str | None = None,
    integration: str | None = None,
    component: str | None = None,
    response_mode: str = "compact",
    limit: int = 8,
) -> dict[str, Any]:
    """Search public knowledge, using the filtered docs index when requested."""
    if integration or component:
        client = PlatformAPIKnowledgeClient(settings)
        try:
            return await client.search_docs(
                query=query,
                limit=limit,
                document_type=document_type,
                integration=integration,
                component=component,
            )
        except httpx.HTTPStatusError as exc:
            logger.warning("public docs search failed status=%s", exc.response.status_code)
            raise KnowledgeSearchAPIError(
                f"IncidentFlow public docs search failed: HTTP {exc.response.status_code}"
            ) from exc
        except Exception as exc:
            logger.warning("public docs search error: %s", exc)
            raise KnowledgeSearchAPIError(f"IncidentFlow public docs search error: {exc}") from exc

    return await incidentflow_knowledge_search(
        settings=settings,
        workspace_id=None,
        query=query,
        scope="public",
        document_type=document_type,
        response_mode=response_mode,
        limit=limit,
    )


async def private_knowledge_search(
    settings: Settings,
    *,
    workspace_id: str,
    query: str,
    document_type: str | None = None,
    service: str | None = None,
    environment: str | None = None,
    response_mode: str = "compact",
    limit: int = 8,
) -> dict[str, Any]:
    return await incidentflow_knowledge_search(
        settings=settings,
        workspace_id=workspace_id,
        query=query,
        scope="workspace",
        document_type=document_type,
        service=service,
        environment=environment,
        response_mode=response_mode,
        limit=limit,
    )


async def knowledge_get(
    settings: Settings,
    *,
    workspace_id: str,
    id: str,
    id_type: str = "auto",
    document_type: str | None = None,
    response_mode: str = "full",
) -> dict[str, Any]:
    client = PlatformAPIKnowledgeClient(settings)
    try:
        payload = await client.get(
            workspace_id=workspace_id,
            id=id,
            id_type=id_type,
            document_type=document_type,
            response_mode=response_mode,
        )
        return _normalize_get_payload(payload)
    except httpx.HTTPStatusError as exc:
        logger.warning("knowledge get failed status=%s", exc.response.status_code)
        raise KnowledgeSearchAPIError(
            f"IncidentFlow knowledge get failed: HTTP {exc.response.status_code}"
        ) from exc
    except Exception as exc:
        logger.warning("knowledge get error: %s", exc)
        raise KnowledgeSearchAPIError(f"IncidentFlow knowledge get error: {exc}") from exc
