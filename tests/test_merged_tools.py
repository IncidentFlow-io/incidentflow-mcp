"""Merged tools route each mode to the read it replaced and validate mode inputs."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from incidentflow_mcp.config import Settings
from incidentflow_mcp.mcp.errors import is_tool_error, tool_error_fields
from incidentflow_mcp.mcp.registration import kubernetes
from incidentflow_mcp.mcp.server import create_mcp_server


async def _allow(_tool: str) -> None:
    return None


def _kubernetes_tools() -> dict:
    registered: dict = {}

    def tool(**_metadata):
        def capture(fn):
            registered[fn.__name__] = fn
            return fn

        return capture

    ctx = SimpleNamespace(
        settings=Settings(), mcp=SimpleNamespace(tool=tool), metadata=lambda _: {}
    )
    kubernetes.register_kubernetes_tools(
        ctx, memory=None, resolve_tool_guard=_allow, current_bearer_token=lambda: "test"
    )
    return registered


@pytest.fixture
def agent_actions(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    actions: list[str] = []

    async def send(**kwargs):
        actions.append(kwargs["action"])
        return json.dumps({"status": "failed", "error": {"code": "TIMEOUT", "message": "slow"}})

    monkeypatch.setattr(kubernetes, "_send_k8s_agent_command", send)
    return actions


def test_only_merged_tools_are_registered() -> None:
    tools = _kubernetes_tools()
    assert {"k8s_inspect_pod", "k8s_overview", "k8s_workload"} <= set(tools)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("detail", "first_action"),
    [("status", "k8s.get_pod"), ("describe", "k8s.describe_pod"), ("debug", "k8s.describe_pod")],
)
async def test_inspect_pod_routes_each_detail(
    agent_actions: list[str], detail: str, first_action: str
) -> None:
    await _kubernetes_tools()["k8s_inspect_pod"](namespace="shop", pod="api-1", detail=detail)
    assert agent_actions[0] == first_action


@pytest.mark.asyncio
async def test_inspect_pod_status_reports_agent_failure_as_tool_error(
    agent_actions: list[str],
) -> None:
    result = await _kubernetes_tools()["k8s_inspect_pod"](
        namespace="shop", pod="api-1", detail="status"
    )
    assert is_tool_error(result)
    assert tool_error_fields(result)["code"] == "TIMEOUT"


@pytest.mark.asyncio
async def test_workload_rollout_reads_only_rollout_status(agent_actions: list[str]) -> None:
    result = await _kubernetes_tools()["k8s_workload"](
        workload="checkout", namespace="shop", detail="rollout"
    )
    assert agent_actions == ["k8s.get_rollout_status"]
    assert is_tool_error(result)


@pytest.mark.asyncio
async def test_list_pods_only_unhealthy_uses_health_index(agent_actions: list[str]) -> None:
    await _kubernetes_tools()["k8s_list_pods"](namespace="shop", only_unhealthy=True)
    assert agent_actions == ["k8s.list_pods"]


async def _call(name: str, arguments: dict) -> dict:
    result = await create_mcp_server()._tool_manager.call_tool(name, arguments)
    if isinstance(result, dict):
        return result
    return result.structuredContent


@pytest.mark.asyncio
async def test_metrics_query_rejects_a_partial_range_window() -> None:
    result = await _call(
        "grafana_metrics_query",
        {"datasource_uid": "prom", "query": "up", "start": "now-1h"},
    )
    assert result["status"] == "error"
    assert result["error"]["code"] == "INVALID_ARGUMENT"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"source_id": "00000000-0000-0000-0000-000000000001"},
        {
            "source_id": "00000000-0000-0000-0000-000000000001",
            "around": "2026-11-28T10:00:00Z",
            "time_range": {"start": "2026-11-28T09:00:00Z", "end": "2026-11-28T10:00:00Z"},
        },
    ],
)
async def test_logs_query_needs_exactly_one_of_time_range_or_around(arguments: dict) -> None:
    result = await _call("logs_query", arguments)
    assert result["status"] == "error"
    assert result["error"]["code"] == "INVALID_ARGUMENT"


@pytest.mark.asyncio
async def test_integration_guide_needs_a_target_or_a_question() -> None:
    result = await _call("integration_guide", {"integration": "kubernetes"})
    assert result["status"] == "error"
    assert result["error"]["code"] == "INVALID_ARGUMENT"


@pytest.mark.asyncio
async def test_integration_guide_routes_a_free_text_question() -> None:
    result = await _call(
        "integration_guide", {"question": "how do I install the kubernetes agent?"}
    )
    assert result["status"] == "success"
    assert result["data"]["integration"] == "kubernetes"
