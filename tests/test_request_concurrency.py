"""Independent upstream reads run together, and parallel callers share one fetch."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from incidentflow_mcp.auth.oauth import JwksCache
from incidentflow_mcp.config import Settings
from incidentflow_mcp.integrations import IntegrationStatusService
from incidentflow_mcp.mcp.access import ToolAccessResolver
from incidentflow_mcp.mcp.registration import kubernetes as kubernetes_registration
from incidentflow_mcp.mcp.registration import logs as logs_registration
from incidentflow_mcp.platform_api.agent_commands_client import PlatformAPIAgentCommandsClient
from incidentflow_mcp.platform_api.entitlements_client import PlatformEntitlementsClient
from incidentflow_mcp.platform_api.slack_client import PlatformSlackClient
from incidentflow_mcp.single_flight import SingleFlight
from incidentflow_mcp.slack.slack_client import SlackThreadFetchResult
from incidentflow_mcp.tools.registry import get_tool_specs
from incidentflow_mcp.tools.slack_alerts import fetch_slack_alert_thread, fetch_slack_alerts


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        platform_api_base_url="http://platform.test",
        platform_api_internal_api_key="internal-key",
        redis_url="redis://test-only",
    )


class _Http:
    """Counts requests and how many of them overlap."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, body: Any) -> None:
        self.calls = 0
        self.active = 0
        self.peak = 0
        self.status = 200
        self.body = body

        async def send(client: Any, method: str, url: str, **_: Any) -> httpx.Response:
            _ = client
            self.calls += 1
            self.active += 1
            self.peak = max(self.peak, self.active)
            await asyncio.sleep(0.01)
            self.active -= 1
            return httpx.Response(self.status, request=httpx.Request(method, url), json=self.body)

        async def get(client: Any, url: str, **kwargs: Any) -> httpx.Response:
            return await send(client, "GET", url, **kwargs)

        async def post(client: Any, url: str, **kwargs: Any) -> httpx.Response:
            return await send(client, "POST", url, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "get", get)
        monkeypatch.setattr(httpx.AsyncClient, "post", post)


@pytest.fixture(autouse=True)
def _clean_caches() -> Any:
    def clear() -> None:
        PlatformEntitlementsClient._cache.clear()
        PlatformAPIAgentCommandsClient.clear_cache()
        PlatformSlackClient.clear_cache()
        IntegrationStatusService.clear_cache()

    clear()
    yield
    clear()


# --- SingleFlight ---------------------------------------------------------------


async def test_single_flight_shares_errors_and_keeps_nothing() -> None:
    flight: SingleFlight[int] = SingleFlight()
    calls = 0

    async def fail() -> int:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        raise RuntimeError("upstream")

    results = await asyncio.gather(
        *(flight.run("key", fail) for _ in range(3)), return_exceptions=True
    )
    assert [str(item) for item in results] == ["upstream"] * 3
    assert calls == 1
    with pytest.raises(RuntimeError):
        await flight.run("key", fail)
    assert calls == 2


async def test_cancelled_caller_does_not_cancel_the_shared_fetch() -> None:
    flight: SingleFlight[str] = SingleFlight()
    release = asyncio.Event()

    async def fetch() -> str:
        await release.wait()
        return "value"

    first = asyncio.create_task(flight.run("key", fetch))
    second = asyncio.create_task(flight.run("key", fetch))
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.sleep(0)
    release.set()
    assert await second == "value"
    assert first.cancelled()


# --- Access lookups -------------------------------------------------------------


_ENTITLEMENTS = {
    "workspace_id": "ws",
    "access_state": "team",
    "readable": True,
    "writable": True,
    "ttl_seconds": 60,
}


async def test_parallel_reads_share_one_entitlement_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    http = _Http(monkeypatch, _ENTITLEMENTS)
    client = PlatformEntitlementsClient(_settings())
    await asyncio.gather(*(client.get("ws", allow_cached=True) for _ in range(5)))
    assert http.calls == 1
    await client.get("other", allow_cached=True)
    assert http.calls == 2


async def test_writes_always_fetch_their_own_entitlements(monkeypatch: pytest.MonkeyPatch) -> None:
    http = _Http(monkeypatch, _ENTITLEMENTS)
    client = PlatformEntitlementsClient(_settings())
    await client.get("ws", allow_cached=True)
    await asyncio.gather(*(client.get("ws") for _ in range(3)))
    assert http.calls == 4


@pytest.mark.parametrize(
    ("tool", "cached"), [("logs_list_sources", True), ("knowledge_upsert", False)]
)
async def test_only_read_tools_may_use_the_entitlement_snapshot(
    monkeypatch: pytest.MonkeyPatch, tool: str, cached: bool
) -> None:
    get = AsyncMock(return_value=MagicMock(readable=True, writable=True))
    monkeypatch.setattr(PlatformEntitlementsClient, "get", get)
    context = MagicMock()
    context.workspace_id.return_value = "ws"
    resolver = ToolAccessResolver(
        settings=MagicMock(),
        request_context=context,
        specs={spec.name: spec for spec in get_tool_specs()},
        integration_context_resolver=AsyncMock(return_value=None),
    )
    await resolver.resolve(tool)
    get.assert_awaited_once_with("ws", allow_cached=cached)


async def test_parallel_integration_status_reads_share_one_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = _Http(monkeypatch, {"grafana": {"connected": True}})
    service = IntegrationStatusService(_settings())

    def principal(workspace_id: str) -> Any:
        value = MagicMock()
        value.workspace.id = workspace_id
        return value

    results = await asyncio.gather(
        *(service._internal_workspace_statuses(principal("ws")) for _ in range(5))
    )
    assert http.calls == 1
    assert all(item is not None and item["grafana"].status == "connected" for item in results)
    await service._internal_workspace_statuses(principal("other"))
    assert http.calls == 2


async def test_parallel_cluster_lists_are_shared_per_bearer_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = _Http(monkeypatch, {"clusters": [{"cluster_id": "c1", "connected": True}]})
    client = PlatformAPIAgentCommandsClient(_settings())
    tokens = ["a", "a", "a", "b"]
    first, second, *_ = await asyncio.gather(
        *(client.list_clusters(bearer_token=token) for token in tokens)
    )
    assert http.calls == 2
    first[0]["connected"] = False
    assert second[0]["connected"] is True


async def test_parallel_requests_share_one_jwks_download(monkeypatch: pytest.MonkeyPatch) -> None:
    http = _Http(monkeypatch, {"keys": []})
    cache = JwksCache()
    await asyncio.gather(
        *(cache.get(jwks_url="http://auth.test/jwks", timeout_seconds=1) for _ in range(5))
    )
    assert http.calls == 1
    await cache.get(jwks_url="http://auth.test/jwks", timeout_seconds=1, force_refresh=True)
    assert http.calls == 2


# --- Tool handlers --------------------------------------------------------------


class _Tools:
    """Collects registered handlers by function name."""

    def __init__(self) -> None:
        self.handlers: dict[str, Any] = {}
        self.settings = _settings()
        self.mcp = self

    def metadata(self, name: str) -> dict[str, Any]:
        return {"name": name}

    def tool(self, **_: Any) -> Any:
        def register(handler: Any) -> Any:
            self.handlers[handler.__name__] = handler
            return handler

        return register


async def _allow(_: str) -> None:
    return None


class _Overlap:
    def __init__(self) -> None:
        self.active = 0
        self.peak = 0

    async def __aenter__(self) -> None:
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.01)

    async def __aexit__(self, *_: object) -> None:
        self.active -= 1


def _kubernetes(monkeypatch: pytest.MonkeyPatch, overlap: _Overlap) -> dict[str, Any]:
    async def list_clusters(self: Any, *, bearer_token: str) -> list[dict[str, Any]]:
        _ = self, bearer_token
        return [{"cluster_id": "c1", "name": "dev", "connected": True}]

    async def send(self: Any, *, action: str, params: dict[str, Any], **_: Any) -> dict[str, Any]:
        _ = self
        async with overlap:
            pass
        pod = {"name": "api-1", "namespace": "shop", "phase": "Running", "ready": True}
        data: dict[str, Any] = {
            "k8s.list_pods": {"pods": [pod]},
            "k8s.get_pod": {"pod": pod},
            "k8s.list_events": {"events": []},
        }.get(action, {})
        return {"status": "succeeded", "data": data, "error": None}

    monkeypatch.setattr(PlatformAPIAgentCommandsClient, "list_clusters", list_clusters)
    monkeypatch.setattr(PlatformAPIAgentCommandsClient, "send_agent_command", send)
    kubernetes_registration.commands._k8s_read_cache.clear()
    ctx = _Tools()
    kubernetes_registration.register_kubernetes_tools(
        ctx,  # type: ignore[arg-type]
        memory=None,  # type: ignore[arg-type]
        resolve_tool_guard=_allow,
        current_bearer_token=lambda: "test",
    )
    return ctx.handlers


async def test_namespace_overview_sends_all_four_reads_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    overlap = _Overlap()
    overview = await _kubernetes(monkeypatch, overlap)["k8s_overview"](namespace="shop")
    assert overlap.peak == 4
    assert overview["pods_total"] == 1


async def test_pod_details_and_events_are_read_together(monkeypatch: pytest.MonkeyPatch) -> None:
    overlap = _Overlap()
    tools = _kubernetes(monkeypatch, overlap)
    result = await tools["k8s_inspect_pod"](
        namespace="shop", pod="api-1", detail="status", include_details=True
    )
    assert overlap.peak == 2
    assert result["status"] == "succeeded"


async def test_log_source_health_checks_run_together(monkeypatch: pytest.MonkeyPatch) -> None:
    overlap = _Overlap()

    class Client:
        def __init__(self, *_: Any) -> None:
            pass

        async def list_sources(self) -> list[dict[str, Any]]:
            return [{"id": str(index)} for index in range(6)]

        async def health(self, source_id: str) -> dict[str, Any]:
            async with overlap:
                return {"source": source_id}

    monkeypatch.setattr(logs_registration, "PlatformLogsClient", Client)
    ctx = _Tools()
    logs_registration.register_logs_tools(
        ctx,  # type: ignore[arg-type]
        resolve_tool_guard=_allow,
        current_bearer_token=lambda: "test",
    )
    payload = await ctx.handlers["logs_list_sources"](include_health=True)
    assert overlap.peak == logs_registration._HEALTH_CHECK_CONCURRENCY
    assert [item["health"]["source"] for item in payload["sources"]] == list("012345")


# --- Slack ----------------------------------------------------------------------


class _Slack:
    def __init__(self) -> None:
        self.history = _Overlap()
        self.threads = _Overlap()
        self.thread_calls: list[str] = []

    async def resolve_channel(self, channel: str) -> tuple[str, str]:
        return channel, channel

    async def conversation_history(self, *, channel_id: str, limit: int) -> list[dict[str, Any]]:
        _ = limit
        async with self.history:
            return [
                {"ts": f"{index}.0", "thread_ts": f"{index // 2}.0", "text": f"[FIRING:1] A{index}"}
                for index in range(8)
            ]

    async def thread_replies(self, *, thread_ts: str, **_: Any) -> SlackThreadFetchResult:
        self.thread_calls.append(thread_ts)
        async with self.threads:
            return SlackThreadFetchResult(messages=[], replies=[], root=None, warning=None)

    async def permalink(self, *, channel_id: str, message_ts: str) -> str:
        async with self.threads:
            return f"{channel_id}/{message_ts}"


async def test_threads_are_read_together_once_per_thread() -> None:
    client = _Slack()
    result = await fetch_slack_alerts(
        client=client,
        channel="C1",
        limit=8,
        include_threads=True,
        thread_mode="full",
        deduplicate=False,
    )
    assert result.returned == 8
    assert all(alert.thread is not None for alert in result.alerts)
    assert sorted(client.thread_calls) == ["0.0", "1.0", "2.0", "3.0"]


async def test_channels_are_read_together_and_keep_their_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Slack()
    monkeypatch.setattr(
        "incidentflow_mcp.tools.slack_alerts._resolve_alert_channels",
        AsyncMock(return_value=[("C1", "one"), ("C2", "two"), ("C3", "three")]),
    )
    result = await fetch_slack_alerts(client=client, limit=8, deduplicate=False)
    assert client.history.peak == 3
    assert [channel.channel_id for channel in result.channels] == ["C1", "C2", "C3"]
    assert [alert.slack.channel_id for alert in result.alerts[:3] if alert.slack] == [
        "C1",
        "C2",
        "C3",
    ]


async def test_thread_and_its_permalink_are_read_together() -> None:
    client = _Slack()
    await fetch_slack_alert_thread(client=client, channel_id="C1", message_ts="1.0")
    assert client.threads.peak == 2


async def test_permalinks_are_cached_per_workspace_and_failures_are_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = _Http(monkeypatch, {"permalink": "https://slack.test/1"})
    client = PlatformSlackClient(_settings(), workspace_id="ws")
    for _ in range(3):
        assert await client.permalink(channel_id="C1", message_ts="1.0") == "https://slack.test/1"
    assert http.calls == 1
    await PlatformSlackClient(_settings(), workspace_id="other").permalink(
        channel_id="C1", message_ts="1.0"
    )
    assert http.calls == 2

    http.body = {"permalink": None}
    for _ in range(2):
        assert await client.permalink(channel_id="C1", message_ts="2.0") is None
    assert http.calls == 4
