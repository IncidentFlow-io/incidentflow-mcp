"""Unit tests for knowledge_tools.py — typed upsert/find, no real HTTP calls."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from incidentflow_mcp.tools.knowledge_tools import (
    _slugify,
    knowledge_upsert,
    memory_find_knowledge,
    memory_find_rca,
    memory_upsert_incident,
    memory_upsert_knowledge,
    memory_upsert_runbook,
)
from incidentflow_mcp.tools.memory_tools import _group_matches, memory_consult


def _make_settings() -> Any:
    s = MagicMock()
    s.platform_api_base_url = "http://platform-api:8000"
    s.platform_api_timeout_seconds = 5.0
    internal = MagicMock()
    internal.get_secret_value.return_value = "test-internal-key"
    s.platform_api_internal_api_key = internal
    return s


def _resp(data: dict[str, Any], status: int = 200) -> MagicMock:
    r = MagicMock()
    r.status_code = status
    r.json.return_value = data
    r.raise_for_status.return_value = None
    return r


def test_slugify_generates_stable_id() -> None:
    assert _slugify("Kubernetes StartupProbe HTTP 500", prefix="runbook") == (
        "runbook-kubernetes-startupprobe-http-500"
    )


@pytest.mark.asyncio
async def test_upsert_runbook_sets_type_and_derives_id() -> None:
    s = _make_settings()
    captured: list[dict[str, Any]] = []
    resp = _resp({"point_id": "p-1", "text_hash": "h-1", "type": "runbook", "stored": True})

    async def fake_post(url: str, **kwargs: Any) -> MagicMock:
        captured.append(kwargs.get("json", {}))
        return resp

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=fake_post):
        result = await memory_upsert_runbook(
            s,
            workspace_id="ws-1",
            title="StartupProbe HTTP 500",
            text="Symptoms...",
            service="platform-api",
            tags=["kubernetes", "http500"],
        )

    body = captured[0]
    assert body["type"] == "runbook"
    assert body["source"] == "runbook"
    # runbook_id omitted → derived from title
    assert body["incident_id"] == "runbook-startupprobe-http-500"
    assert body["title"] == "StartupProbe HTTP 500"
    assert body["tags"] == ["kubernetes", "http500"]
    assert result["stored"] is True
    assert result["type"] == "runbook"
    assert result["point_id"] == "p-1"


@pytest.mark.asyncio
async def test_upsert_runbook_dry_run_does_not_write() -> None:
    s = _make_settings()
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        result = await memory_upsert_runbook(
            s,
            workspace_id="ws-1",
            title="Restart pod",
            text="kubectl rollout restart",
            dry_run=True,
        )
    mock_post.assert_not_called()
    assert result["stored"] is False
    assert result["dry_run"] is True
    assert result["validated"] is True
    assert result["would_write"]["type"] == "runbook"


@pytest.mark.asyncio
async def test_upsert_incident_requires_explicit_id() -> None:
    s = _make_settings()
    captured: list[dict[str, Any]] = []
    resp = _resp({"point_id": "p-2", "text_hash": "h-2", "type": "incident", "stored": True})

    async def fake_post(url: str, **kwargs: Any) -> MagicMock:
        captured.append(kwargs.get("json", {}))
        return resp

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=fake_post):
        await memory_upsert_incident(
            s,
            workspace_id="ws-1",
            incident_id="INC-77",
            title="DB outage",
            text="connections exhausted",
        )

    body = captured[0]
    assert body["type"] == "incident"
    assert body["source"] == "incident_summary"
    assert body["incident_id"] == "INC-77"


@pytest.mark.asyncio
async def test_upsert_knowledge_sends_document_id() -> None:
    s = _make_settings()
    captured: list[dict[str, Any]] = []
    resp = _resp(
        {
            "point_id": "p-3",
            "text_hash": "h-3",
            "type": "knowledge",
            "document_id": "6a0542d0-7ccb-4733-bdc6-286f7bf9b88f",
            "ui_id": "f59e4f03-9999-41bf-8f66-69134f7771fb",
            "entry_id": "f59e4f03-9999-41bf-8f66-69134f7771fb",
            "persistence_state": "committed",
            "indexing_state": "indexed",
            "timings_ms": {
                "precheck": 4.5,
                "embedding": 250.0,
                "qdrant_indexing": 73.0,
                "persistence": 40.0,
                "total": 380.0,
            },
            "stored": True,
            "operation": "updated",
            "created": False,
            "updated": True,
        }
    )

    async def fake_post(url: str, **kwargs: Any) -> MagicMock:
        captured.append(kwargs.get("json", {}))
        return resp

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=fake_post):
        result = await memory_upsert_knowledge(
            s,
            workspace_id="ws-1",
            knowledge_id="6a0542d0-7ccb-4733-bdc6-286f7bf9b88f",
            title="IncidentFlow dev tools catalog",
            text="Catalog text",
        )

    body = captured[0]
    assert body["type"] == "knowledge"
    assert body["source"] == "knowledge"
    assert body["document_id"] == "6a0542d0-7ccb-4733-bdc6-286f7bf9b88f"
    assert body["text"].startswith("# IncidentFlow dev tools catalog\n\nCatalog text")
    assert "markdown" in body["tags"]
    # Legacy field is still sent until all callers have migrated.
    assert body["incident_id"] == "6a0542d0-7ccb-4733-bdc6-286f7bf9b88f"
    assert result["operation"] == "updated"
    assert result["created"] is False
    assert result["updated"] is True

    assert result["entry_id"] == result["ui_id"] == "f59e4f03-9999-41bf-8f66-69134f7771fb"
    assert result["persistence_state"] == "committed"
    assert result["indexing_state"] == "indexed"
    assert result["timings_ms"]["embedding"] == 250.0


@pytest.mark.asyncio
async def test_upsert_knowledge_preserves_existing_markdown() -> None:
    s = _make_settings()
    captured: list[dict[str, Any]] = []
    resp = _resp({"point_id": "p-4", "text_hash": "h-4", "type": "knowledge", "stored": True})

    async def fake_post(url: str, **kwargs: Any) -> MagicMock:
        captured.append(kwargs.get("json", {}))
        return resp

    markdown = "# Existing Title\n\n## Section\n\n- item"
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=fake_post):
        await memory_upsert_knowledge(
            s,
            workspace_id="ws-1",
            title="Different title",
            text=markdown,
            tags=["tool-review"],
        )

    body = captured[0]
    assert body["text"] == markdown
    assert body["tags"] == ["tool-review", "markdown"]


@pytest.mark.asyncio
async def test_knowledge_upsert_routes_to_document_type() -> None:
    s = _make_settings()
    captured: list[dict[str, Any]] = []
    resp = _resp({"point_id": "p-5", "text_hash": "h-5", "type": "knowledge", "stored": True})

    async def fake_post(url: str, **kwargs: Any) -> MagicMock:
        captured.append(kwargs.get("json", {}))
        return resp

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=fake_post):
        result = await knowledge_upsert(
            s,
            workspace_id="ws-1",
            document_type="knowledge",
            id="knowledge-auth-contract",
            title="Auth contract",
            text="Contract notes",
            tags=["auth"],
        )

    body = captured[0]
    assert body["type"] == "knowledge"
    assert body["document_id"] == "knowledge-auth-contract"
    assert "markdown" in body["tags"]
    assert result["id"] == "knowledge-auth-contract"


@pytest.mark.asyncio
async def test_knowledge_upsert_requires_incident_id() -> None:
    s = _make_settings()
    with pytest.raises(ValueError, match="id is required"):
        await knowledge_upsert(
            s,
            workspace_id="ws-1",
            document_type="incident",
            title="Missing id",
            text="Incident text",
        )


@pytest.mark.asyncio
async def test_find_rca_filters_by_type() -> None:
    s = _make_settings()
    captured: list[dict[str, Any]] = []
    resp = _resp({"matches": [{"incident_id": "INC-1", "type": "rca"}]})

    async def fake_post(url: str, **kwargs: Any) -> MagicMock:
        captured.append(kwargs.get("json", {}))
        return resp

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=fake_post):
        result = await memory_find_rca(s, workspace_id="ws-1", query="node OOM")

    assert captured[0]["types"] == ["rca"]
    assert captured[0]["exclude_status"] == ["archived"]
    assert result["total_rcas"] == 1


@pytest.mark.asyncio
async def test_find_knowledge_filters_by_type() -> None:
    s = _make_settings()
    captured: list[dict[str, Any]] = []
    resp = _resp({"matches": []})

    async def fake_post(url: str, **kwargs: Any) -> MagicMock:
        captured.append(kwargs.get("json", {}))
        return resp

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=fake_post):
        result = await memory_find_knowledge(s, workspace_id="ws-1", query="istio mtls")

    assert captured[0]["types"] == ["knowledge"]
    assert result["total_knowledge"] == 0


# ──────────────────────────────────────────────
# consult-memory (Phase 9)
# ──────────────────────────────────────────────


def test_group_matches_buckets_by_type() -> None:
    matches = [
        {"type": "runbook", "incident_id": "rb-1", "title": "RB", "score": 0.9, "service": "redis"},
        {"type": "rca", "incident_id": "rca-1", "title": "RCA", "score": 0.8},
        {"type": "incident", "incident_id": "INC-1", "title": "Inc", "score": 0.7},
        {"type": "postmortem", "incident_id": "pm-1", "title": "PM", "score": 0.6},
        {"type": "unknown_type", "incident_id": "x", "title": "X"},
    ]
    buckets = _group_matches(matches)
    assert [m["id"] for m in buckets["runbooks"]] == ["rb-1"]
    assert [m["id"] for m in buckets["rcas"]] == ["rca-1"]
    assert [m["id"] for m in buckets["similar_incidents"]] == ["INC-1"]
    assert [m["id"] for m in buckets["postmortems"]] == ["pm-1"]
    # runbook entries are compacted to the surfaced fields
    assert buckets["runbooks"][0]["service"] == "redis"


def test_group_matches_empty() -> None:
    buckets = _group_matches([])
    assert all(v == [] for v in buckets.values())


@pytest.mark.asyncio
async def test_memory_consult_single_search_and_grouping() -> None:
    s = _make_settings()
    captured: list[dict[str, Any]] = []
    resp = _resp(
        {
            "matches": [
                {"type": "runbook", "incident_id": "rb-1", "title": "RB", "score": 0.9},
                {"type": "rca", "incident_id": "rca-1", "title": "RCA", "score": 0.8},
            ]
        }
    )

    async def fake_post(url: str, **kwargs: Any) -> MagicMock:
        captured.append(kwargs.get("json", {}))
        return resp

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=fake_post):
        ctx = await memory_consult(
            s,
            "ws-1",
            "redis oom",
            service="redis",
            namespace="prod",
            score_threshold=0.55,
        )

    # A single search across all knowledge types, archived excluded.
    assert len(captured) == 1
    body = captured[0]
    assert set(body["types"]) == {"runbook", "rca", "incident", "postmortem"}
    assert body["exclude_status"] == ["archived"]
    assert body["service"] == "redis"
    assert body["namespace"] == "prod"
    assert body["score_threshold"] == 0.55
    assert ctx is not None
    assert ctx["total"] == 2
    assert ctx["runbooks"][0]["id"] == "rb-1"
    assert ctx["rcas"][0]["id"] == "rca-1"
    # empty buckets are omitted
    assert "similar_incidents" not in ctx


@pytest.mark.asyncio
async def test_memory_consult_returns_none_when_empty() -> None:
    s = _make_settings()
    resp = _resp({"matches": []})
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=resp):
        ctx = await memory_consult(s, "ws-1", "nothing relevant")
    assert ctx is None


def _http_error(status: int, body: dict[str, Any]) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://platform-api:8000/internal/memory/upsert")
    response = httpx.Response(status, json=body, request=request)
    return httpx.HTTPStatusError("upstream", request=request, response=response)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (_http_error(409, {"code": "knowledge_title_conflict", "message": "exists"}), "CONFLICT"),
        (
            _http_error(400, {"code": "knowledge_secret_detected", "message": "secret"}),
            "INVALID_ARGUMENT",
        ),
        (_http_error(422, {"code": "validation_error", "message": "bad"}), "INVALID_ARGUMENT"),
        (_http_error(403, {"code": "forbidden", "message": "no write"}), "PERMISSION_DENIED"),
        (_http_error(429, {"code": "rate_limited", "message": "slow down"}), "RATE_LIMITED"),
        (_http_error(503, {"detail": "qdrant down"}), "UPSTREAM_ERROR"),
        (httpx.ReadTimeout("timed out"), "TIMEOUT"),
        (httpx.ConnectError("refused"), "INTEGRATION_UNAVAILABLE"),
    ],
)
async def test_knowledge_upsert_keeps_upstream_error_kind(raised: Exception, expected: str) -> None:
    from incidentflow_mcp.mcp.errors import structured_tool_exception, tool_error_fields

    s = _make_settings()
    with (
        patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=raised),
        pytest.raises(type(raised)) as exc_info,
    ):
        await knowledge_upsert(
            s,
            workspace_id="ws-1",
            document_type="runbook",
            title="Restart pod",
            text="steps",
        )

    fields = tool_error_fields(structured_tool_exception(exc_info.value))
    assert fields["code"] == expected
    assert "platform-api:8000" not in fields["message"]


@pytest.mark.asyncio
async def test_upsert_forwards_verified_actor_only() -> None:
    from incidentflow_mcp.auth.context import clear_current_auth_context, set_current_auth_context

    user_id = "22222222-2222-2222-2222-222222222222"
    base: dict[str, Any] = {
        "authenticated": True,
        "auth_method": "oauth",
        "bearer_token": None,
        "client_id": "c",
        "workspace_id": "ws-1",
        "workspace_name": None,
        "workspace_slug": None,
        "workspace_role": None,
        "user_id": user_id,
        "email": None,
        "plan": None,
    }
    cases = [
        ({**base, "user_verified": True}, {"actor_user_id": user_id, "actor_auth_method": "oauth"}),
        # Header-supplied identity (local token) is never forwarded.
        ({**base, "user_verified": False}, {}),
        # A service-account subject is not a user id.
        ({**base, "user_verified": True, "user_id": "sa_abc"}, {}),
    ]
    s = _make_settings()
    try:
        for context, expected in cases:
            set_current_auth_context(context)  # type: ignore[arg-type]
            with patch(
                "httpx.AsyncClient.post",
                new_callable=AsyncMock,
                return_value=_resp({"point_id": "p-1", "operation": "created"}),
            ) as post:
                await memory_upsert_runbook(s, workspace_id="ws-1", title="T", text="steps")
            body = post.call_args.kwargs["json"]
            actor = {k: v for k, v in body.items() if k.startswith("actor_")}
            assert actor == expected

            set_current_auth_context({**base, "user_verified": True})  # type: ignore[arg-type]
            with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as post:
                preview = await memory_upsert_runbook(
                    s, workspace_id="ws-1", title="T", text="steps", dry_run=True
                )
            post.assert_not_awaited()
            assert "actor_user_id" not in preview["would_write"]
    finally:
        clear_current_auth_context()
