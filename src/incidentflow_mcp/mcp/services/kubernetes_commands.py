"""Kubernetes command orchestration helpers."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Awaitable, Sequence
from datetime import UTC, datetime
from typing import Any

import httpx

from incidentflow_mcp.mcp.errors import is_tool_error, tool_error, upstream_http_message
from incidentflow_mcp.mcp.services import kubernetes_analysis as analysis
from incidentflow_mcp.platform_api.agent_commands_client import PlatformAPIAgentCommandsClient
from incidentflow_mcp.tools.contracts import ErrorCode

_NO_CONNECTED_CLUSTER_MESSAGE = (
    "No Kubernetes cluster is connected to this workspace. "
    "Connect a cluster in Integrations -> Kubernetes first."
)
_MULTIPLE_CLUSTERS_MESSAGE = (
    "Multiple Kubernetes clusters are connected. Please specify environment, "
    "for example production, staging, or dev."
)
_UNAUTHORIZED_CLUSTER_MESSAGE = (
    "You are not authorized to access this Kubernetes cluster or namespace."
)
_MISSING_NAMESPACE_MESSAGE = "Please specify a namespace, or use list_namespaces first."

# These are deliberately short, in-process caches for stable read operations.
# They reduce duplicate platform -> gateway -> agent round trips without making
# troubleshooting tools stale.  Logs and events are intentionally not cached.
_K8S_READ_CACHE_TTLS_SECONDS = {
    "k8s.list_namespaces": 120,
    "k8s.get_pod": 3,
    "k8s.describe_pod": 3,
    "k8s.list_deployments": 15,
    "k8s.list_services": 15,
    "k8s.get_rollout_status": 5,
}
_K8S_READ_CACHE_MAX_ENTRIES = 256
_K8S_INTERNAL_CACHE_KEY = "_incidentflow_k8s_cache"
_k8s_read_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()

_top_restarts = analysis._top_restarts
_pod_brief = analysis._pod_brief
_warning_events = analysis._warning_events
_warning_event_summary = analysis._warning_event_summary
_is_completed_pod = analysis._is_completed_pod
_is_unhealthy_pod = analysis._is_unhealthy_pod


def _normalize_k8s_environment(environment: str | None) -> str | None:
    if environment is None:
        return None
    normalized = environment.strip().lower()
    if not normalized:
        return None
    aliases = {
        "prod": "production",
        "production": "production",
        "stage": "staging",
        "staging": "staging",
        "dev": "dev",
        "development": "dev",
    }
    return aliases.get(normalized, normalized)


def _cluster_search_values(cluster: dict[str, Any]) -> set[str]:
    values = {str(cluster.get("name") or "").strip().lower()}
    environment = _normalize_k8s_environment(str(cluster.get("environment") or ""))
    if environment:
        values.add(environment)
    aliases = cluster.get("aliases")
    if isinstance(aliases, list):
        values.update(str(item).strip().lower() for item in aliases if str(item).strip())
    return {item for item in values if item}


async def _resolve_k8s_cluster_id(
    *,
    client: PlatformAPIAgentCommandsClient,
    bearer_token: str,
    cluster_id: str | None = None,
    environment: str | None = None,
    cluster_name: str | None = None,
) -> str:
    explicit_cluster_id = cluster_id.strip() if cluster_id is not None else ""
    if explicit_cluster_id:
        return explicit_cluster_id

    # Preserve upstream HTTP authentication/authorization errors so the
    # canonical MCP wrapper can map 401 to UNAUTHENTICATED and 403 to
    # PERMISSION_DENIED. Turning them into ValueError misclassifies an auth
    # failure as INVALID_ARGUMENT.
    clusters = await client.list_clusters(bearer_token=bearer_token)

    cluster = _select_k8s_cluster_summary(
        clusters, environment=environment, cluster_name=cluster_name, connected_only=True
    )
    if cluster is None:
        raise ValueError(_NO_CONNECTED_CLUSTER_MESSAGE)
    return str(cluster["cluster_id"])


def _checked_at() -> str:
    return datetime.now(tz=UTC).isoformat()


def _command_ok(response: dict[str, Any]) -> bool:
    return str(response.get("status") or "") == "succeeded" and response.get("error") is None


def _command_data(response: dict[str, Any], key: str) -> list[Any]:
    data = response.get("data")
    if not isinstance(data, dict):
        return []
    value = data.get(key)
    return value if isinstance(value, list) else []


def _command_error(response: dict[str, Any]) -> dict[str, Any] | None:
    error = response.get("error")
    return error if isinstance(error, dict) else None


def _k8s_cache_key(
    *, bearer_token: str, cluster_id: str, action: str, params: dict[str, Any]
) -> str:
    """Build a stable, non-secret cache key scoped to one caller and cluster."""
    token_scope = hashlib.sha256(bearer_token.encode()).hexdigest()
    normalized_params = json.dumps(params, sort_keys=True, separators=(",", ":"), default=str)
    return f"{token_scope}:{cluster_id}:{action}:{normalized_params}"


def _with_cache_metadata(
    response: dict[str, Any], *, hit: bool, age_ms: float | None
) -> dict[str, Any]:
    result = copy.deepcopy(response)
    result[_K8S_INTERNAL_CACHE_KEY] = {
        "hit": hit,
        "age_ms": age_ms,
    }
    return result


def _strip_internal_k8s_metadata(response: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(response)
    result.pop(_K8S_INTERNAL_CACHE_KEY, None)
    return result


def _cache_summary(responses: list[dict[str, Any]]) -> dict[str, int]:
    cacheable = [response.get(_K8S_INTERNAL_CACHE_KEY) for response in responses]
    entries = [entry for entry in cacheable if isinstance(entry, dict)]
    return {
        "hits": sum(1 for entry in entries if entry.get("hit") is True),
        "misses": sum(1 for entry in entries if entry.get("hit") is False),
    }


def _performance_metadata(started: float, responses: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        "cache": _cache_summary(responses),
    }


def _reset_k8s_read_cache_for_tests() -> None:
    """Clear local cache to keep unit tests independent. Not used at runtime."""
    _k8s_read_cache.clear()


def _k8s_failed_response(
    *,
    code: str,
    message: str,
    summary: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if details:
        error["details"] = details
    return {
        "status": "failed",
        "summary": summary or message,
        "health": "unknown",
        "severity": "warning",
        "findings": [message],
        "recommendations": ["Verify namespace and workload name"],
        "data": details or {},
        "error": error,
    }


def _permission_result(response: dict[str, Any]) -> dict[str, Any]:
    error = _command_error(response)
    return {
        "allowed": _command_ok(response),
        "error_code": str(error.get("code")) if error else None,
        "message": str(error.get("message")) if error else None,
    }


def _namespace_names(items: list[Any]) -> list[str]:
    names = []
    for item in items:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            if name:
                names.append(name)
    return sorted(set(names))


def _cluster_matches(
    cluster: dict[str, Any],
    *,
    cluster_id: str | None,
    environment: str | None,
    cluster_name: str | None,
) -> bool:
    if cluster_id and str(cluster.get("cluster_id") or "") != cluster_id.strip():
        return False
    wanted_environment = _normalize_k8s_environment(environment)
    if wanted_environment and wanted_environment not in _cluster_search_values(cluster):
        return False
    wanted_name = cluster_name.strip().lower() if cluster_name else ""
    if wanted_name and wanted_name not in _cluster_search_values(cluster):
        return False
    return True


def _select_k8s_cluster_summary(
    clusters: list[dict[str, Any]],
    *,
    cluster_id: str | None = None,
    environment: str | None = None,
    cluster_name: str | None = None,
    connected_only: bool = False,
) -> dict[str, Any] | None:
    matches = [
        cluster
        for cluster in clusters
        if _cluster_matches(
            cluster,
            cluster_id=cluster_id,
            environment=environment,
            cluster_name=cluster_name,
        )
    ]
    connected_matches = [cluster for cluster in matches if cluster.get("connected") is True]
    matches = connected_matches if connected_only else connected_matches or matches
    if not matches:
        return None
    if len(matches) > 1:
        raise ValueError(_MULTIPLE_CLUSTERS_MESSAGE)
    return matches[0]


async def _send_k8s_command(
    *,
    client: PlatformAPIAgentCommandsClient,
    bearer_token: str,
    cluster_id: str,
    action: str,
    params: dict[str, Any] | None = None,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    effective_params = params or {}
    ttl_seconds = _K8S_READ_CACHE_TTLS_SECONDS.get(action)
    cache_key: str | None = None
    if ttl_seconds is not None:
        cache_key = _k8s_cache_key(
            bearer_token=bearer_token,
            cluster_id=cluster_id,
            action=action,
            params=effective_params,
        )
        now = time.monotonic()
        cached = _k8s_read_cache.get(cache_key)
        if cached is not None:
            expires_at, cached_response = cached
            if expires_at > now:
                _k8s_read_cache.move_to_end(cache_key)
                return _with_cache_metadata(
                    cached_response,
                    hit=True,
                    age_ms=round((ttl_seconds - (expires_at - now)) * 1000, 2),
                )
            del _k8s_read_cache[cache_key]

    try:
        response = await client.send_agent_command(
            bearer_token=bearer_token,
            cluster_id=cluster_id,
            action=action,
            params=effective_params,
            timeout_seconds=timeout_seconds,
        )
    except httpx.HTTPStatusError as exc:
        try:
            body = exc.response.json()
        except ValueError:
            body = None
        response = {
            "status": "failed",
            "error": {
                "code": f"http_{exc.response.status_code}",
                "message": upstream_http_message(exc.response.status_code, body),
            },
        }
    except httpx.HTTPError as exc:
        response = {
            "status": "failed",
            "error": {
                "code": "platform_api_unreachable",
                # httpx messages can embed internal hostnames.
                "message": f"Platform API did not answer ({type(exc).__name__})",
            },
        }

    if cache_key is not None and ttl_seconds is not None and _command_ok(response):
        _k8s_read_cache[cache_key] = (time.monotonic() + ttl_seconds, copy.deepcopy(response))
        _k8s_read_cache.move_to_end(cache_key)
        while len(_k8s_read_cache) > _K8S_READ_CACHE_MAX_ENTRIES:
            _k8s_read_cache.popitem(last=False)
        return _with_cache_metadata(response, hit=False, age_ms=None)
    return response


_PERMISSION_PROBE_KEYS = (
    "list_pods",
    "get_logs",
    "list_events",
    "list_deployments",
    "list_services",
)
_K8S_INTERNAL_PROBES_KEY = "_incidentflow_k8s_probes"


_LOG_PROBE_EXTRA_NAMESPACES = 5


def _log_probe_pod(pods: list[Any], namespace: str | None) -> tuple[str, str] | None:
    """(namespace, name) of a pod whose logs can be read: a Running one first."""

    candidates = [pod for pod in pods if isinstance(pod, dict) and pod.get("name")]
    candidates.sort(key=lambda pod: 0 if str(pod.get("phase") or "").lower() == "running" else 1)
    for pod in candidates:
        pod_namespace = pod.get("namespace") or namespace
        if pod_namespace:
            return str(pod_namespace), str(pod["name"])
    return None


async def _probe_namespace_permissions(
    *,
    client: PlatformAPIAgentCommandsClient,
    bearer_token: str,
    cluster_id: str,
    namespace: str | None,
    timeout_seconds: int,
    cluster_wide_fallback: bool = False,
    log_probe_namespaces: Sequence[str] = (),
) -> dict[str, dict[str, Any] | None]:
    """Run the read-permission probes for one namespace concurrently.

    list_events/list_deployments/list_services run in parallel with the
    list_pods -> get_pod_logs chain (logs need a pod name), so the critical path
    is two agent round trips instead of five sequential ones.
    """
    results: dict[str, dict[str, Any] | None] = dict.fromkeys(_PERMISSION_PROBE_KEYS)
    if not namespace and not cluster_wide_fallback:
        return results
    scope: dict[str, Any] = {"namespace": namespace} if namespace else {}

    async def _send(action: str, params: dict[str, Any]) -> dict[str, Any]:
        return await _send_k8s_command(
            client=client,
            bearer_token=bearer_token,
            cluster_id=cluster_id,
            action=action,
            params=params,
            timeout_seconds=timeout_seconds,
        )

    async def _pods_then_logs() -> tuple[dict[str, Any], dict[str, Any] | None]:
        pods_response = await _send("k8s.list_pods", dict(scope))
        pod = _log_probe_pod(_command_data(pods_response, "pods"), namespace)
        # The first namespace often has no pods (e.g. an empty default namespace):
        # look for a pod in the next visible namespaces, a few at most.
        others = [name for name in log_probe_namespaces if name != namespace]
        for other in others[:_LOG_PROBE_EXTRA_NAMESPACES]:
            if pod is not None or not _command_ok(pods_response):
                break
            other_pods = await _send("k8s.list_pods", {"namespace": other})
            pod = _log_probe_pod(_command_data(other_pods, "pods"), other)
        if pod is None:
            return pods_response, None
        logs_response = await _send(
            "k8s.get_pod_logs",
            {"namespace": pod[0], "pod": pod[1], "tail_lines": 1},
        )
        return pods_response, logs_response

    (pods_response, logs_response), events, deployments, services = await asyncio.gather(
        _pods_then_logs(),
        _send("k8s.list_events", dict(scope)),
        _send("k8s.list_deployments", dict(scope)),
        _send("k8s.list_services", dict(scope)),
    )
    results.update(
        {
            "list_pods": pods_response,
            "get_logs": logs_response,
            "list_events": events,
            "list_deployments": deployments,
            "list_services": services,
        }
    )
    return results


async def _k8s_agent_status_payload(
    *,
    client: PlatformAPIAgentCommandsClient,
    bearer_token: str,
    cluster_id: str | None = None,
    environment: str | None = None,
    cluster_name: str | None = None,
) -> dict[str, Any]:
    try:
        clusters = await client.list_clusters(bearer_token=bearer_token)
    except httpx.HTTPError as exc:
        # Cannot reach the agent platform → hoist to the envelope error (review #6).
        return tool_error(
            ErrorCode.INTEGRATION_UNAVAILABLE,
            f"Kubernetes agent platform is unavailable: {exc}",
            details={"cluster_id": cluster_id, "environment": environment},
        )
    cluster = _select_k8s_cluster_summary(
        clusters,
        cluster_id=cluster_id,
        environment=environment,
        cluster_name=cluster_name,
        connected_only=False,
    )
    if cluster is None:
        return tool_error(
            ErrorCode.NOT_FOUND,
            "No Kubernetes cluster matched the requested selector.",
            details={
                "cluster_id": cluster_id,
                "environment": environment,
                "cluster_name": cluster_name,
            },
        )
    return {
        "status": "connected" if cluster.get("connected") is True else "offline",
        "cluster_id": cluster.get("cluster_id"),
        "cluster_name": cluster.get("name"),
        "environment": cluster.get("environment"),
        "agent_id": cluster.get("agent_id"),
        "agent_version": cluster.get("agent_version"),
        "agent_status": cluster.get("agent_status"),
        "healthy": cluster.get("connected") is True,
        "last_seen_at": cluster.get("last_seen_at"),
        "last_heartbeat_at": cluster.get("last_heartbeat_at"),
        "checked_at": _checked_at(),
    }


async def _k8s_connection_health_payload(
    *,
    client: PlatformAPIAgentCommandsClient,
    bearer_token: str,
    cluster_id: str | None = None,
    environment: str | None = None,
    cluster_name: str | None = None,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    _health_start = time.perf_counter()
    command_responses: list[dict[str, Any]] = []
    status = await _k8s_agent_status_payload(
        client=client,
        bearer_token=bearer_token,
        cluster_id=cluster_id,
        environment=environment,
        cluster_name=cluster_name,
    )
    resolved_cluster_id = status.get("cluster_id")
    if not resolved_cluster_id or status.get("healthy") is not True:
        status.update(
            {
                "latency_ms": None,
                "namespaces_visible": 0,
                "namespaces": [],
                "permissions": {
                    "list_namespaces": False,
                    "list_pods": None,
                    "get_logs": None,
                    "list_events": None,
                    "list_deployments": None,
                    "list_services": None,
                },
                "read_only": True,
            }
        )
        return status

    agent_lookup_ms = round((time.perf_counter() - _health_start) * 1000, 2)
    started = time.perf_counter()
    namespaces_response = await _send_k8s_command(
        client=client,
        bearer_token=bearer_token,
        cluster_id=str(resolved_cluster_id),
        action="k8s.list_namespaces",
        params={},
        timeout_seconds=timeout_seconds,
    )
    command_responses.append(namespaces_response)
    list_namespaces_ms = round((time.perf_counter() - started) * 1000, 2)
    latency_ms = list_namespaces_ms
    namespaces = _namespace_names(_command_data(namespaces_response, "namespaces"))
    probes = await _probe_namespace_permissions(
        client=client,
        bearer_token=bearer_token,
        cluster_id=str(resolved_cluster_id),
        namespace=namespaces[0] if namespaces else None,
        timeout_seconds=timeout_seconds,
        log_probe_namespaces=namespaces,
    )
    command_responses.extend(response for response in probes.values() if response is not None)
    permissions: dict[str, bool | None] = {"list_namespaces": _command_ok(namespaces_response)}
    for key in _PERMISSION_PROBE_KEYS:
        response = probes.get(key)
        permissions[key] = _command_ok(response) if response is not None else None
    probes_ms = round((time.perf_counter() - started) * 1000 - list_namespaces_ms, 2)

    total_health_ms = round((time.perf_counter() - _health_start) * 1000, 2)
    latency_interpretation = (
        "latency_ms reflects the platform→gateway→k8s-agent roundtrip for "
        "k8s.list_namespaces. MCP HTTP handler latency is logged separately "
        "by the observability middleware (see duration_ms in http_request logs)."
    )
    status.update(
        {
            "status": "connected" if _command_ok(namespaces_response) else "degraded",
            "latency_ms": latency_ms,
            "latency_breakdown": {
                "agent_lookup_ms": agent_lookup_ms,
                "list_namespaces_ms": list_namespaces_ms,
                "permission_probes_ms": probes_ms,
                "total_health_check_ms": total_health_ms,
                "mcp_handler_ms": None,  # measured by HTTP middleware, not available here
            },
            "meta": _performance_metadata(_health_start, command_responses),
            "latency_interpretation": latency_interpretation,
            "namespaces_visible": len(namespaces),
            "namespaces": namespaces,
            "permissions": permissions,
            "read_only": True,
            "checked_at": _checked_at(),
        }
    )
    # Raw probe results stay internal so include_rbac can reuse them instead of
    # re-running every agent command (it used to double the round trips).
    status[_K8S_INTERNAL_PROBES_KEY] = {"list_namespaces": namespaces_response, **probes}
    return status


def _rbac_payload_from_probes(probes: dict[str, dict[str, Any] | None]) -> dict[str, Any]:
    """Build the `rbac` section from the responses the health probe already collected."""
    started = time.perf_counter()
    results: dict[str, dict[str, Any]] = {}
    for key in ("list_namespaces", *_PERMISSION_PROBE_KEYS):
        response = probes.get(key)
        if response is not None:
            results[key] = _permission_result(response)
        elif key == "get_logs":
            results[key] = {
                "allowed": None,
                "error_code": None,
                "message": ("No pod found in the first visible namespaces to verify log access."),
            }
        else:
            results[key] = {
                "allowed": None,
                "error_code": None,
                "message": "No visible namespace available to verify this permission.",
            }
    responses = [response for response in probes.values() if response is not None]
    return {
        "read_only": True,
        "permissions": results,
        "checked_at": _checked_at(),
        "meta": _performance_metadata(started, responses),
    }


_AGENT_STATUS_FIELDS = (
    "cluster_id",
    "cluster_name",
    "environment",
    "agent_id",
    "agent_version",
    "agent_status",
    "healthy",
    "last_seen_at",
    "last_heartbeat_at",
    "checked_at",
)


def agent_status_from_health(health: dict[str, Any]) -> dict[str, Any]:
    """Return the `agent` section from the cluster lookup the health check already did."""
    if is_tool_error(health):
        return copy.deepcopy(health)
    agent = {key: health.get(key) for key in _AGENT_STATUS_FIELDS}
    agent["status"] = "connected" if health.get("healthy") is True else "offline"
    return agent


def pop_internal_probes(payload: dict[str, Any]) -> dict[str, dict[str, Any] | None]:
    probes = payload.pop(_K8S_INTERNAL_PROBES_KEY, None)
    return probes if isinstance(probes, dict) else {}


def _overview_payload(
    *,
    namespaces: list[str],
    pods: list[Any],
    deployments: list[Any],
    services: list[Any],
    events: list[Any],
    namespace: str | None = None,
) -> dict[str, Any]:
    running_pods = [
        pod
        for pod in pods
        if isinstance(pod, dict) and str(pod.get("phase") or "").lower() == "running"
    ]
    completed = [pod for pod in pods if isinstance(pod, dict) and _is_completed_pod(pod)]
    unhealthy = [
        pod
        for pod in pods
        if isinstance(pod, dict) and not _is_completed_pod(pod) and _is_unhealthy_pod(pod)
    ]
    warnings = _warning_events(events)
    warning_summary = _warning_event_summary(events, pods)
    return {
        "namespace": namespace,
        "namespaces": len(namespaces),
        "pods_total": len(pods),
        "pods_running": len(running_pods),
        "pods_unhealthy": len(unhealthy),
        "deployments": len(deployments),
        "services": len(services),
        "recent_warning_events": len(
            [
                event
                for event in events
                if isinstance(event, dict) and str(event.get("type") or "").lower() == "warning"
            ]
        ),
        "top_restarts": _top_restarts(pods),
        "unhealthy_pods": [_pod_brief(pod) for pod in unhealthy[:20]],
        "completed_jobs": [_pod_brief(pod) for pod in completed[:20]],
        "warning_events": warnings,
        "warning_event_summary": warning_summary,
        "checked_at": _checked_at(),
    }


async def _reuse_or_send(
    prefetched: Awaitable[dict[str, Any]] | None, **kwargs: Any
) -> dict[str, Any]:
    """Use a response the caller already requested for exactly this command."""
    if prefetched is not None:
        return await prefetched
    return await _send_k8s_command(**kwargs)


async def _k8s_cluster_overview_payload(
    *,
    client: PlatformAPIAgentCommandsClient,
    bearer_token: str,
    cluster_id: str,
    namespace: str | None = None,
    timeout_seconds: int = 30,
    prefetched_pods: Awaitable[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    if namespace:
        # One namespace: listing every namespace first was a wasted round trip.
        namespaces_response: dict[str, Any] = {"status": "succeeded", "error": None}
        namespaces = [namespace]
    else:
        namespaces_response = await _send_k8s_command(
            client=client,
            bearer_token=bearer_token,
            cluster_id=cluster_id,
            action="k8s.list_namespaces",
            params={},
            timeout_seconds=timeout_seconds,
        )
        namespaces = _namespace_names(_command_data(namespaces_response, "namespaces"))

    pods: list[Any] = []
    deployments: list[Any] = []
    services: list[Any] = []
    events: list[Any] = []
    semaphore = asyncio.Semaphore(5)

    async def _namespace_overview_commands(
        item: str,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
        async with semaphore:
            (
                pods_response,
                deployments_response,
                services_response,
                events_response,
            ) = await asyncio.gather(
                _reuse_or_send(
                    prefetched_pods if item == namespace else None,
                    client=client,
                    bearer_token=bearer_token,
                    cluster_id=cluster_id,
                    action="k8s.list_pods",
                    params={"namespace": item},
                    timeout_seconds=timeout_seconds,
                ),
                _send_k8s_command(
                    client=client,
                    bearer_token=bearer_token,
                    cluster_id=cluster_id,
                    action="k8s.list_deployments",
                    params={"namespace": item},
                    timeout_seconds=timeout_seconds,
                ),
                _send_k8s_command(
                    client=client,
                    bearer_token=bearer_token,
                    cluster_id=cluster_id,
                    action="k8s.list_services",
                    params={"namespace": item},
                    timeout_seconds=timeout_seconds,
                ),
                _send_k8s_command(
                    client=client,
                    bearer_token=bearer_token,
                    cluster_id=cluster_id,
                    action="k8s.list_events",
                    params={"namespace": item},
                    timeout_seconds=timeout_seconds,
                ),
            )
            return pods_response, deployments_response, services_response, events_response

    namespace_responses = await asyncio.gather(
        *(_namespace_overview_commands(item) for item in namespaces)
    )
    all_responses = [namespaces_response]
    for (
        pods_response,
        deployments_response,
        services_response,
        events_response,
    ) in namespace_responses:
        all_responses.extend(
            [pods_response, deployments_response, services_response, events_response]
        )
        pods.extend(_command_data(pods_response, "pods"))
        deployments.extend(_command_data(deployments_response, "deployments"))
        services.extend(_command_data(services_response, "services"))
        events.extend(_command_data(events_response, "events"))

    overview = _overview_payload(
        namespaces=namespaces,
        pods=pods,
        deployments=deployments,
        services=services,
        events=events,
        namespace=namespace,
    )
    overview["meta"] = _performance_metadata(started, all_responses)
    return overview


async def _k8s_rbac_check_payload(
    *,
    client: PlatformAPIAgentCommandsClient,
    bearer_token: str,
    cluster_id: str,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    started = time.perf_counter()
    namespaces_response = await _send_k8s_command(
        client=client,
        bearer_token=bearer_token,
        cluster_id=cluster_id,
        action="k8s.list_namespaces",
        params={},
        timeout_seconds=timeout_seconds,
    )
    names = _namespace_names(_command_data(namespaces_response, "namespaces"))
    probes = await _probe_namespace_permissions(
        client=client,
        bearer_token=bearer_token,
        cluster_id=cluster_id,
        namespace=names[0] if names else None,
        timeout_seconds=timeout_seconds,
        cluster_wide_fallback=True,
        log_probe_namespaces=names,
    )
    payload = _rbac_payload_from_probes({"list_namespaces": namespaces_response, **probes})
    responses = [namespaces_response, *(r for r in probes.values() if r is not None)]
    payload["meta"] = _performance_metadata(started, responses)
    return payload
