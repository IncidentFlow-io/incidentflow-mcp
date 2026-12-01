from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pydantic import SecretStr

from incidentflow_mcp.tools.knowledge_search_tools import (
    PlatformAPIKnowledgeClient,
    incidentflow_knowledge_search,
    knowledge_get,
    private_knowledge_search,
    public_knowledge_search,
)


def _settings() -> Any:
    class S:
        platform_api_base_url = "http://platform-api:8000"
        platform_api_timeout_seconds = 5.0
        platform_api_internal_api_key = SecretStr("internal")

    return S()


@pytest.mark.asyncio
async def test_platform_knowledge_client_search_uses_internal_endpoint() -> None:
    captured: dict[str, Any] = {}

    async def post(url: str, *, json: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
        captured["url"] = url
        captured["json"] = json
        captured["headers"] = headers
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "query": "checkout latency",
                "scope": "combined",
                "workspaceResults": [{"title": "Checkout RCA"}],
                "publicResults": [{"title": "Latency runbook"}],
            },
        )

    with patch("incidentflow_mcp.tools.knowledge_search_tools.httpx.AsyncClient") as client_cls:
        client = AsyncMock()
        client.post.side_effect = post
        client_cls.return_value.__aenter__.return_value = client

        result = await PlatformAPIKnowledgeClient(_settings()).search(
            workspace_id="ws-1",
            query="checkout latency",
            scope="combined",
            document_type="rca",
            service="checkout-api",
            environment="production",
            limit=8,
        )

    assert captured["url"] == "http://platform-api:8000/internal/knowledge/search"
    assert captured["json"] == {
        "workspace_id": "ws-1",
        "query": "checkout latency",
        "scope": "combined",
        "limit": 8,
        "response_mode": "compact",
        "document_type": "rca",
        "service": "checkout-api",
        "environment": "production",
    }
    assert captured["headers"]["X-Internal-Api-Key"] == "internal"
    assert result["workspaceResults"][0]["title"] == "Checkout RCA"
    assert result["publicResults"][0]["title"] == "Latency runbook"


@pytest.mark.asyncio
async def test_incidentflow_knowledge_search_returns_separated_results() -> None:
    payload = {
        "query": "mcp install",
        "scope": "public",
        "workspaceResults": [],
        "publicResults": [{"title": "Installation"}],
    }
    with patch.object(PlatformAPIKnowledgeClient, "search", AsyncMock(return_value=payload)):
        result = await incidentflow_knowledge_search(
            _settings(),
            workspace_id="ws-1",
            query="mcp install",
            scope="public",
        )

    assert result == payload


@pytest.mark.asyncio
async def test_platform_knowledge_client_omits_workspace_for_public_scope() -> None:
    captured: dict[str, Any] = {}

    async def post(url: str, *, json: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
        _ = headers
        captured["url"] = url
        captured["json"] = json
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "query": "install",
                "scope": "public",
                "workspaceResults": [],
                "publicResults": [],
            },
        )

    with patch("incidentflow_mcp.tools.knowledge_search_tools.httpx.AsyncClient") as client_cls:
        client = AsyncMock()
        client.post.side_effect = post
        client_cls.return_value.__aenter__.return_value = client

        await PlatformAPIKnowledgeClient(_settings()).search(
            workspace_id=None,
            query="install",
            scope="public",
            limit=5,
        )

    assert captured["url"] == "http://platform-api:8000/internal/knowledge/search"
    assert captured["json"] == {
        "query": "install",
        "scope": "public",
        "limit": 5,
        "response_mode": "compact",
    }


@pytest.mark.asyncio
async def test_platform_knowledge_client_get_uses_internal_endpoint() -> None:
    captured: dict[str, Any] = {}

    async def post(url: str, *, json: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
        captured["url"] = url
        captured["json"] = json
        captured["headers"] = headers
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"found": True, "status": "found", "result": {"title": "Auth contract"}},
        )

    with patch("incidentflow_mcp.tools.knowledge_search_tools.httpx.AsyncClient") as client_cls:
        client = AsyncMock()
        client.post.side_effect = post
        client_cls.return_value.__aenter__.return_value = client

        result = await PlatformAPIKnowledgeClient(_settings()).get(
            workspace_id="ws-1",
            id="IncidentFlow Tool Review",
            id_type="title",
            document_type="knowledge",
            response_mode="full",
        )

    assert captured["url"] == "http://platform-api:8000/internal/knowledge/get"
    assert captured["json"] == {
        "workspace_id": "ws-1",
        "id": "IncidentFlow Tool Review",
        "id_type": "title",
        "response_mode": "full",
        "document_type": "knowledge",
    }
    assert captured["headers"]["X-Internal-Api-Key"] == "internal"
    assert result["result"]["title"] == "Auth contract"


@pytest.mark.asyncio
async def test_public_private_and_get_wrappers_call_client() -> None:
    search_payload = {"query": "auth", "scope": "public", "publicResults": []}
    get_payload = {"found": True, "status": "found", "result": {"title": "Auth"}}

    with patch.object(
        PlatformAPIKnowledgeClient,
        "search",
        AsyncMock(return_value=search_payload),
    ) as search_mock:
        assert await public_knowledge_search(_settings(), query="auth") == search_payload
        assert (
            await private_knowledge_search(
                _settings(),
                workspace_id="ws-1",
                query="auth",
                document_type="rca",
            )
            == search_payload
        )

    assert search_mock.await_args_list[0].kwargs["scope"] == "public"
    assert search_mock.await_args_list[0].kwargs["workspace_id"] is None
    assert search_mock.await_args_list[1].kwargs["scope"] == "workspace"
    assert search_mock.await_args_list[1].kwargs["workspace_id"] == "ws-1"

    with patch.object(PlatformAPIKnowledgeClient, "get", AsyncMock(return_value=get_payload)):
        assert (
            await knowledge_get(
                _settings(),
                workspace_id="ws-1",
                id="doc-1",
            )
            == get_payload
        )


@pytest.mark.asyncio
async def test_public_knowledge_search_uses_docs_filters() -> None:
    payload = {"matches": [{"title": "Install the Kubernetes Agent"}]}
    with patch.object(
        PlatformAPIKnowledgeClient,
        "search_docs",
        AsyncMock(return_value=payload),
    ) as search_mock:
        result = await public_knowledge_search(
            _settings(),
            query="install Kubernetes agent",
            document_type="installation_guide",
            integration="kubernetes",
            component="k8s-agent",
        )

    assert result == payload
    assert search_mock.await_args.kwargs == {
        "query": "install Kubernetes agent",
        "limit": 8,
        "document_type": "installation_guide",
        "integration": "kubernetes",
        "component": "k8s-agent",
    }


def test_search_response_has_one_canonical_results_list_by_default() -> None:
    from incidentflow_mcp.mcp.registration.knowledge import _normalize_search_response

    hit = {"title": "Install the Kubernetes Agent"}
    payload = {"query": "k8s", "scope": "public", "workspaceResults": [], "publicResults": [hit]}

    compact = _normalize_search_response(payload, query="k8s", scope="public")
    assert compact["results"] == [hit]
    assert compact["total"] == 1
    assert "publicResults" not in compact and "workspaceResults" not in compact
    assert "deprecated_fields" not in compact

    private = _normalize_search_response(
        {"workspaceResults": [hit], "publicResults": []}, query="k8s", scope="workspace"
    )
    assert private["results"] == [hit]
    assert "workspaceResults" not in private


def test_search_response_full_mode_keeps_legacy_lists_flagged_deprecated() -> None:
    from incidentflow_mcp.mcp.registration.knowledge import _normalize_search_response

    hit = {"title": "Install the Kubernetes Agent"}
    payload = {"publicResults": [hit], "results": [hit], "workspaceResults": []}

    full = _normalize_search_response(payload, query="k8s", scope="public", response_mode="full")
    assert full["results"] == [hit]
    assert full["publicResults"] == [hit]
    assert full["deprecated_fields"] == ["publicResults", "workspaceResults"]


def test_knowledge_ids_are_normalized_to_one_contract() -> None:
    """search (old platform) and get (UI-id lookup) report the same id fields."""
    from incidentflow_mcp.tools.knowledge_search_tools import normalize_knowledge_ids
    from incidentflow_mcp.tools.knowledge_tools import knowledge_ids

    search_item = {
        "sourceScope": "workspace",
        "metadata": {
            "point_id": "p-1",
            "document_id": "knowledge-audit",
            "knowledge_id": "",
            "incident_id": "knowledge-audit",
        },
    }
    get_item = {
        "sourceScope": "workspace",
        "metadata": {
            "entry_id": "u-1",
            "ui_id": "u-1",
            "document_id": "knowledge-audit",
            "knowledge_id": None,
            "point_id": "p-1",
        },
    }
    public_item = {"sourceScope": "public", "metadata": {"source_path": "a.mdx"}}

    keys = {"document_id", "knowledge_id", "ui_id", "entry_id", "point_id"}
    search_meta = normalize_knowledge_ids(search_item)["metadata"]
    get_meta = normalize_knowledge_ids(get_item)["metadata"]
    assert {k: search_meta[k] for k in keys} == knowledge_ids(
        document_id="knowledge-audit", ui_id=None, point_id="p-1"
    )
    assert {k: get_meta[k] for k in keys} == knowledge_ids(
        document_id="knowledge-audit", ui_id="u-1", point_id="p-1"
    )
    assert normalize_knowledge_ids(public_item) == public_item
