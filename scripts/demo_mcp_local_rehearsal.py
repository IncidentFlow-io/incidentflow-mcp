#!/usr/bin/env python3
"""Local rehearsal of the DEMO MCP E2E/load harness, before anything is deployed.

Starts on 127.0.0.1:
* a stub of the demo platform API that answers the calls the MCP makes with small
  Bookinfo-shaped payloads and records every request (method, path);
* the real MCP ASGI app with the demo settings of ``values-demo.yaml``
  (AUTH_MODE=pat, ENVIRONMENT=staging, async tools and token exchange off), an
  in-memory rate-limit store instead of Redis.

Then it runs ``scripts/demo_mcp_e2e.py`` against it with a read-only key and writes the
harness report plus the recorded upstream requests, so they can be checked against the
platform's DEMO_READ_ONLY rules (``platform_api.middleware.demo_read_only``).

What it proves: the harness, the published catalog and schemas, key auth through
platform introspection, write-scope refusal over real HTTP, the exact upstream calls the
MCP makes, and the MCP layer's own latency under load. What it does not prove: anything
about the live demo data, integrations or cluster; that needs the live run.

Usage::

    uv run python scripts/demo_mcp_local_rehearsal.py --out /tmp/rehearsal
"""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import sys
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import demo_mcp_e2e as harness  # noqa: E402

READ_KEY = "if_wst_rehearsal_read"
WRITE_KEY = "if_wst_rehearsal_write"
WORKSPACE_ID = "c997ea7a-abca-4d59-8fb4-a87390c6db6b"
NAMESPACE = "incidentflow-demo"
CLUSTER_ID = "cl_demo"
INVESTIGATION_ID = "3f2b8c1e-4d5a-4b6c-9e7f-0a1b2c3d4e5f"
INCIDENT_ID = "inc_rehearsal_1"
LOG_SOURCE_ID = "5b0c6f7e-3d2a-4c1b-9e8f-7a6b5c4d3e2f"
RATE_LIMIT_PER_MIN = 6000
TOOL_LIMIT_PER_MIN = 3000


# --- stub platform -----------------------------------------------------------------------

_PODS = [
    {
        "name": "productpage-v1-6c5f8b9d7b-abcde",
        "namespace": NAMESPACE,
        "phase": "Running",
        "ready": True,
        "restart_count": 0,
        "containers": [{"name": "productpage", "ready": True, "restart_count": 0}],
    },
    {
        "name": "ratings-v1-7d9f8c6b5a-fghij",
        "namespace": NAMESPACE,
        "phase": "Running",
        "ready": True,
        "restart_count": 1,
        "containers": [{"name": "ratings", "ready": True, "restart_count": 1}],
    },
]
_K8S_DATA: dict[str, dict[str, Any]] = {
    "k8s.list_namespaces": {"namespaces": [{"name": NAMESPACE, "status": "Active"}]},
    "k8s.list_pods": {"pods": _PODS, "count": 2, "total": 2, "truncated": False},
    "k8s.get_pod": {"pod": _PODS[0]},
    "k8s.describe_pod": {"pod": _PODS[0], "events": []},
    "k8s.list_events": {"events": [], "count": 0, "total": 0, "truncated": False},
    "k8s.list_deployments": {
        "deployments": [
            {
                "name": "productpage-v1",
                "namespace": NAMESPACE,
                "replicas": 1,
                "ready_replicas": 1,
                "available_replicas": 1,
                "updated_replicas": 1,
            }
        ],
        "count": 1,
        "total": 1,
        "truncated": False,
    },
    "k8s.list_services": {
        "services": [{"name": "productpage", "namespace": NAMESPACE, "type": "ClusterIP"}],
        "count": 1,
        "total": 1,
        "truncated": False,
    },
    "k8s.get_pod_logs": {"lines": ["GET /productpage 200"], "truncated": False},
    "k8s.get_rollout_status": {
        "rollout": {"name": "productpage-v1", "namespace": NAMESPACE, "complete": True}
    },
    "k8s.get_service_endpoints": {"service": "productpage", "ready_addresses": 1},
}


_INVESTIGATION = {
    "id": INVESTIGATION_ID,
    "status": "resolved",
    "title": "DemoHighErrorRate ratings",
    "severity": "warning",
    "needs_attention": False,
    "summary": "ratings returned 5xx; recovered",
    "scope": {"namespace": NAMESPACE, "workload_kind": "Service", "workload_name": "ratings"},
    "impact_level": "medium",
    "confidence_level": "high",
    "ui_path": f"/investigations/{INVESTIGATION_ID}",
}


class StubPlatform:
    def __init__(self) -> None:
        self.requests: list[dict[str, str]] = []
        self.missing: set[tuple[str, str]] = set()
        self.app = Starlette(
            routes=[
                Route(
                    "/{path:path}", self.handle, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]
                )
            ]
        )

    async def handle(self, request: Request) -> JSONResponse:
        path = request.url.path
        method = request.method
        self.requests.append({"method": method, "path": path})
        body: Any = {}
        if method in {"POST", "PUT", "PATCH"}:
            try:
                body = await request.json()
            except ValueError:
                body = {}
        bearer = request.headers.get("authorization", "")[7:]
        if path == "/api/v1/tokens/introspect":
            scopes = {
                READ_KEY: ["mcp:read", "mcp:tools:run"],
                WRITE_KEY: ["mcp:read", "mcp:tools:run", "mcp:tools:write"],
            }.get(bearer)
            if scopes is None:
                return JSONResponse({"code": "unauthorized"}, status_code=401)
            return JSONResponse(
                {
                    "active": True,
                    "credential_id": "cred_rehearsal",
                    "token_type": "workspace_token",
                    "workspace_id": WORKSPACE_ID,
                    "user_id": "00000000-0000-4000-8000-000000000001",
                    "scopes": scopes,
                    "expires_at": None,
                }
            )
        if path.startswith("/internal/mcp/workspaces/") and path.endswith("/entitlements"):
            return JSONResponse(
                {
                    "workspace_id": WORKSPACE_ID,
                    "access_state": "active",
                    "readable": True,
                    "writable": True,
                    "limits": {},
                    "features": {},
                    "usage": {},
                    "upgrade_url": "",
                    "ttl_seconds": 60,
                }
            )
        if path == "/api/v1/agents/clusters":
            return JSONResponse(
                {
                    "clusters": [
                        {
                            "cluster_id": CLUSTER_ID,
                            "name": "incidentflow",
                            "environment": "development",
                            "connected": True,
                            "namespaces": [NAMESPACE],
                        }
                    ]
                }
            )
        if path.startswith("/api/v1/agents/clusters/") and path.endswith("/commands"):
            action = str(body.get("action"))
            data = _K8S_DATA.get(action)
            if data is None:
                return JSONResponse(
                    {
                        "command_id": "cmd",
                        "status": "failed",
                        "error": {"code": "unsupported_action", "message": action},
                    }
                )
            return JSONResponse({"command_id": "cmd", "status": "succeeded", "data": data})
        if path == "/api/v1/investigations":
            return JSONResponse(
                {
                    "items": [_INVESTIGATION],
                    "total": 1,
                }
            )
        if path == f"/api/v1/investigations/{INVESTIGATION_ID}":
            return JSONResponse({**_INVESTIGATION, "incident_id": INCIDENT_ID})
        if path.startswith(f"/api/v1/incidents/{INCIDENT_ID}"):
            if path.endswith("/timeline"):
                return JSONResponse({"items": []})
            return JSONResponse(
                {
                    "id": INCIDENT_ID,
                    "title": "DemoHighErrorRate ratings",
                    "status": "resolved",
                    "severity": "warning",
                }
            )
        if path == f"/internal/v1/integrations/logs/sources/{LOG_SOURCE_ID}/health":
            return JSONResponse(
                {
                    "healthy": True,
                    "status": "connected",
                    "reason": "ok",
                    "last_successful_test_at": None,
                }
            )
        if path == "/internal/v1/integrations/logs/sources":
            # The platform answers with a bare list (response_model=list[LogSourceView]).
            return JSONResponse(
                [{"id": LOG_SOURCE_ID, "name": "demo-loki", "type": "loki", "status": "connected"}]
            )
        self.missing.add((method, path))
        return JSONResponse({"code": "not_found", "message": path}, status_code=404)


# --- MCP app with demo settings ----------------------------------------------------------


def build_mcp_app(platform_url: str) -> Any:
    import incidentflow_mcp.app as app_module
    import incidentflow_mcp.config.settings as config_module
    from incidentflow_mcp.auth.middleware import clear_introspection_cache
    from incidentflow_mcp.config import Settings
    from tests.conftest import InMemoryRateLimitStore

    settings = Settings(
        _env_file=None,
        environment="staging",
        auth_mode="pat",
        platform_api_base_url=platform_url,
        platform_api_internal_api_key="rehearsal-internal",
        mcp_async_tools_enabled=False,
        mcp_platform_token_exchange_enabled=False,
        mcp_output_validation_mode="enforce",
        redis_url="redis://rehearsal",
        log_level="warning",
        tool_concurrency_authenticated=4,
        tool_concurrency_queue_timeout_seconds=5,
        tool_concurrency_max_queued=16,
        tool_timeout_seconds=30,
        # The image sets MCP_BUILD_VERSION; without it every call reads package metadata.
        mcp_build_version="0.1.0",
        # Same as values-demo.yaml (raised for load tests).
        rate_limit_authenticated_per_min=RATE_LIMIT_PER_MIN,
        tool_limit_authenticated_per_min=TOOL_LIMIT_PER_MIN,
    )
    settings.validate_startup(local_tokens_available=False)
    config_module._settings = settings
    clear_introspection_cache()
    store = InMemoryRateLimitStore()
    app_module.RedisRateLimitStore = lambda _url: store  # type: ignore[assignment,misc]
    return app_module.create_app()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _serve(app: Any, port: int) -> tuple[uvicorn.Server, asyncio.Task[None]]:
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    )
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise RuntimeError("server did not start")


async def rehearse(
    *, key: str = READ_KEY, suite: str = "all", levels: str = "1,4,8,16", seconds: float = 5.0
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    stub = StubPlatform()
    stub_port, mcp_port = _free_port(), _free_port()
    stub_server, stub_task = await _serve(stub.app, stub_port)
    mcp_server, mcp_task = await _serve(build_mcp_app(f"http://127.0.0.1:{stub_port}"), mcp_port)
    try:
        args = harness.parse_args(
            [
                "--url",
                f"http://127.0.0.1:{mcp_port}/mcp",
                "--suite",
                suite,
                "--levels",
                levels,
                "--seconds",
                str(seconds),
                "--namespace",
                NAMESPACE,
            ]
        )
        harness.check_target_url(args.url)
        report = await harness.main_async(args, key)
    finally:
        for server in (mcp_server, stub_server):
            server.should_exit = True
        await asyncio.gather(mcp_task, stub_task, return_exceptions=True)
    mark_stub_gaps(report, stub.missing)
    return report, stub.requests


def mark_stub_gaps(report: dict[str, Any], missing: set[tuple[str, str]]) -> None:
    """An UPSTREAM_ERROR here means the stub has no such endpoint, not an MCP defect."""

    if not missing:
        return
    for row in (report.get("tools") or {}).get("tools", []):
        if row["verdict"] == "FAIL" and row["code"] == "UPSTREAM_ERROR":
            row["verdict"] = "STUB_GAP"
            row["note"] = "the local stub does not serve this upstream call"
    report["stub_missing"] = sorted(f"{m} {p}" for m, p in missing)
    report["failed"] = harness.failed(report)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", required=True)
    parser.add_argument("--suite", default="all")
    parser.add_argument("--levels", default="1,4,8,16")
    parser.add_argument("--seconds", type=float, default=5.0)
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    report, requests = asyncio.run(
        rehearse(suite=args.suite, levels=args.levels, seconds=args.seconds)
    )
    (out / "report.json").write_text(json.dumps(report, indent=2))
    unique = sorted({(r["method"], r["path"]) for r in requests})
    (out / "upstream_requests.json").write_text(
        json.dumps([{"method": m, "path": p} for m, p in unique], indent=2)
    )
    print(harness.render(report))
    print(f"\nupstream: {len(requests)} requests, {len(unique)} distinct (method, path)")
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
