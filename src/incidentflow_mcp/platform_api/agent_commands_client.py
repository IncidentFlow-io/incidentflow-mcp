from __future__ import annotations

import copy
import hashlib
import math
import time
from typing import Any, ClassVar

import httpx

from incidentflow_mcp.config import Settings
from incidentflow_mcp.observability.tracing import get_tracer, inject_trace_headers
from incidentflow_mcp.platform_api.http import platform_transport
from incidentflow_mcp.single_flight import SingleFlight


class PlatformAPIAgentCommandsClient:
    """Thin HTTP client for sending read-only Kubernetes agent commands through platform-api."""

    # Every Kubernetes tool resolves its cluster from this list before dispatching.
    # A short per-caller TTL removes that platform round-trip (a full security
    # context resolution upstream) from back-to-back calls; the command dispatch
    # still checks that the agent is online.
    CLUSTERS_CACHE_TTL_SECONDS: ClassVar[float] = 10.0
    _clusters_cache: ClassVar[dict[str, tuple[float, list[dict[str, Any]]]]] = {}
    _clusters_fetch: ClassVar[SingleFlight[list[dict[str, Any]]]] = SingleFlight()

    def __init__(self, settings: Settings) -> None:
        if not settings.platform_api_base_url:
            raise ValueError("PLATFORM_API_BASE_URL is required for Kubernetes agent tools")
        self._base_url = settings.platform_api_base_url.rstrip("/")
        self._timeout = settings.platform_api_timeout_seconds

    @classmethod
    def clear_cache(cls) -> None:
        cls._clusters_cache.clear()

    async def list_clusters(self, *, bearer_token: str) -> list[dict[str, Any]]:
        key = hashlib.sha256(f"{self._base_url}|{bearer_token}".encode()).hexdigest()
        now = time.monotonic()
        cached = self._clusters_cache.get(key)
        if cached is not None and cached[0] > now:
            return copy.deepcopy(cached[1])
        clusters = await self._clusters_fetch.run(
            key, lambda: self._fetch_clusters(bearer_token=bearer_token)
        )
        if len(self._clusters_cache) >= 1024:
            self._clusters_cache.clear()
        self._clusters_cache[key] = (now + self.CLUSTERS_CACHE_TTL_SECONDS, copy.deepcopy(clusters))
        return copy.deepcopy(clusters)

    async def _fetch_clusters(self, *, bearer_token: str) -> list[dict[str, Any]]:
        tracer = get_tracer()
        with tracer.start_as_current_span("platform_api.agent_lookup") as span:
            span.set_attribute("http.method", "GET")
            span.set_attribute("http.url", f"{self._base_url}/api/v1/agents/clusters")
            headers: dict[str, str] = {"Authorization": f"Bearer {bearer_token}"}
            inject_trace_headers(headers)
            try:
                async with httpx.AsyncClient(
                    timeout=self._timeout, transport=platform_transport()
                ) as client:
                    response = await client.get(
                        f"{self._base_url}/api/v1/agents/clusters",
                        headers=headers,
                    )
                response.raise_for_status()
                payload = response.json()
                clusters = payload.get("clusters") if isinstance(payload, dict) else None
                result = clusters if isinstance(clusters, list) else []
                span.set_attribute("clusters.count", len(result))
                span.set_attribute("http.status_code", response.status_code)
                span.set_attribute("response.bytes", len(response.content))
                online = sum(1 for c in result if c.get("connected"))
                span.set_attribute("clusters.online", online)
                return result
            except Exception as exc:
                try:
                    from opentelemetry.trace import StatusCode

                    span.record_exception(exc)
                    span.set_status(StatusCode.ERROR, str(exc))
                except Exception:
                    pass
                raise

    async def send_agent_command(
        self,
        *,
        bearer_token: str,
        cluster_id: str,
        action: str,
        params: dict[str, Any],
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        import json as _json

        tracer = get_tracer()
        _span_name = "platform_api." + action.replace(".", "_")
        with tracer.start_as_current_span(_span_name) as span:
            span.set_attribute("k8s.command", action)
            span.set_attribute("cluster.id", cluster_id)
            span.set_attribute("http.method", "POST")
            _url = f"{self._base_url}/api/v1/agents/clusters/{cluster_id}/commands"
            span.set_attribute("http.url", _url)
            if timeout_seconds is not None:
                span.set_attribute("agent_command.timeout_seconds", timeout_seconds)
            if "namespace" in params:
                span.set_attribute("k8s.namespace.name", str(params["namespace"]))
            if "pod" in params:
                span.set_attribute("k8s.pod.name", str(params["pod"]))
            if "deployment" in params:
                span.set_attribute("k8s.deployment.name", str(params["deployment"]))

            # MCP-003: the agent command never outlives the tool's own deadline.
            # (Imported here: rate_limit imports the tool contracts, which import this module.)
            from incidentflow_mcp.rate_limit.execution import remaining_deadline_seconds

            if timeout_seconds is not None:
                timeout_seconds = max(
                    1, math.floor(remaining_deadline_seconds(float(timeout_seconds)))
                )
            req_payload: dict[str, Any] = {"action": action, "params": params}
            if timeout_seconds is not None:
                req_payload["timeout_seconds"] = timeout_seconds

            req_bytes = len(_json.dumps(req_payload).encode())
            span.set_attribute("request.bytes", req_bytes)

            headers: dict[str, str] = {"Authorization": f"Bearer {bearer_token}"}
            inject_trace_headers(headers)
            try:
                async with httpx.AsyncClient(
                    timeout=remaining_deadline_seconds(self._timeout + (timeout_seconds or 0)),
                    transport=platform_transport(),
                ) as client:
                    response = await client.post(
                        f"{self._base_url}/api/v1/agents/clusters/{cluster_id}/commands",
                        headers=headers,
                        json=req_payload,
                    )
                response.raise_for_status()
                result = response.json()
                status = result.get("status", "unknown")
                span.set_attribute("agent_command.status", str(status))
                span.set_attribute("http.status_code", response.status_code)
                span.set_attribute("response.bytes", len(response.content))
                if result.get("data") and isinstance(result["data"], dict):
                    items = result["data"].get("items") or result["data"].get("pods") or []
                    if isinstance(items, list):
                        span.set_attribute("response.items", len(items))
                try:
                    from opentelemetry.trace import StatusCode

                    if status == "succeeded":
                        span.set_status(StatusCode.OK)
                    else:
                        span.set_status(StatusCode.ERROR, status)
                except Exception:
                    pass
                return result
            except Exception as exc:
                try:
                    from opentelemetry.trace import StatusCode

                    span.record_exception(exc)
                    span.set_status(StatusCode.ERROR, str(exc))
                except Exception:
                    pass
                raise
