"""
Ops router — liveness and readiness probes.

Use create_ops_router(settings) to get a fully configured APIRouter that can
be included into the FastAPI app via app.include_router(...).
"""

import hashlib
import json
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from incidentflow_mcp.auth.scopes import MCP_SCOPES
from incidentflow_mcp.config import Settings
from incidentflow_mcp.http.install_script import render_install_script
from incidentflow_mcp.observability.metrics import METRICS_CONTENT_TYPE, render_prometheus_metrics
from incidentflow_mcp.tools import contracts
from incidentflow_mcp.version import resolve_service_version


def _contract_headers(payload: object) -> tuple[dict[str, str], str]:
    """Caching + version-mirror headers for the public contract endpoints.

    ETag is a content hash so clients can revalidate cheaply; the X-IncidentFlow-*
    headers mirror the body's api/schema version (the JSON body stays the primary
    source of truth). X-Request-ID is already added by RequestIDMiddleware.
    """
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    etag = f'"{hashlib.sha256(body).hexdigest()[:32]}"'
    headers = {
        "Cache-Control": "no-cache",
        "ETag": etag,
        "X-IncidentFlow-API-Version": contracts.API_VERSION,
        "X-IncidentFlow-Schema-Version": contracts.SCHEMA_VERSION,
    }
    return headers, etag


def _contract_json(request: Request, payload: object, *, media_type: str | None = None) -> Response:
    """JSON response with contract headers, honoring If-None-Match (304)."""
    headers, etag = _contract_headers(payload)
    if_none_match = request.headers.get("if-none-match", "")
    if etag in [tag.strip() for tag in if_none_match.split(",") if tag.strip()]:
        return Response(status_code=304, headers=headers)
    if media_type:
        return JSONResponse(content=payload, headers=headers, media_type=media_type)
    return JSONResponse(content=payload, headers=headers)


def _oauth_authority_base(settings: Settings, request: Request) -> str:
    return (
        # platform-api owns dynamic registration, authorization, and token
        # issuance. oauth_expected_issuer validates issued JWTs; it is not the
        # endpoint to proxy OAuth protocol requests to.
        settings.platform_api_base_url
        or settings.oauth_expected_issuer
        or str(request.base_url).rstrip("/")
    ).rstrip("/")


def _oauth_metadata(settings: Settings, request: Request, *, openid: bool = False) -> dict:
    # Public identity is configured explicitly. Proxy headers and the internal
    # ASGI scheme must not change the issuer advertised to OAuth clients.
    auth_base = _public_oauth_issuer(settings, request)
    scopes_supported = ["openid", "email", "profile", *MCP_SCOPES] if openid else list(MCP_SCOPES)
    payload = {
        "issuer": auth_base,
        "authorization_response_iss_parameter_supported": True,
        "authorization_endpoint": f"{auth_base}/authorize",
        "token_endpoint": f"{auth_base}/token",
        "registration_endpoint": f"{auth_base}/register",
        "jwks_uri": settings.oauth_jwks_url or f"{auth_base}/.well-known/jwks.json",
        "response_types_supported": ["code"],
        "scopes_supported": scopes_supported,
    }
    if openid:
        payload.update(
            {
                "subject_types_supported": ["public"],
                "id_token_signing_alg_values_supported": ["RS256"],
            }
        )
    else:
        payload.update(
            {
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_methods_supported": ["none"],
                "code_challenge_methods_supported": ["S256"],
            }
        )
    return payload


def _public_oauth_issuer(settings: Settings, request: Request) -> str:
    # Unconfigured local development retains the request origin.
    if settings.oauth_expected_issuer:
        return settings.oauth_expected_issuer
    if "mcp_canonical_resource" in settings.model_fields_set:
        resource = urlsplit(settings.mcp_canonical_resource)
        return f"{resource.scheme}://{resource.netloc}"
    return str(request.base_url).rstrip("/")


def _protected_resource_metadata(settings: Settings, request: Request) -> dict:
    issuer = _public_oauth_issuer(settings, request)
    return {
        "resource": settings.mcp_canonical_resource
        if settings.oauth_validation_enabled()
        or "mcp_canonical_resource" in settings.model_fields_set
        else f"{issuer}/mcp",
        "authorization_servers": [issuer],
        "scopes_supported": list(MCP_SCOPES),
    }


async def _proxy_to_oauth_authority(
    request: Request,
    settings: Settings,
    path: str,
) -> Response:
    auth_base = _oauth_authority_base(settings, request)
    if auth_base == str(request.base_url).rstrip("/"):
        raise HTTPException(status_code=404, detail="OAuth authorization server is not configured")

    target_url = f"{auth_base}{path}"
    body = await request.body()
    headers = {}
    for name in ("content-type", "accept"):
        value = request.headers.get(name)
        if value:
            headers[name] = value

    async with httpx.AsyncClient(timeout=settings.platform_api_timeout_seconds) as client:
        upstream = await client.request(
            request.method,
            target_url,
            params=request.query_params,
            content=body,
            headers=headers,
            follow_redirects=False,
        )

    response_headers = {}
    location = upstream.headers.get("location")
    if location:
        response_headers["location"] = location
    media_type = upstream.headers.get("content-type")
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=response_headers,
        media_type=media_type,
    )


def create_ops_router(settings: Settings) -> APIRouter:
    router = APIRouter(tags=["ops"])

    @router.get("/install.sh", summary="Installer script")
    async def install_sh(request: Request) -> Response:
        """Return a curl-able installer script with a URL derived from current host."""
        body = render_install_script(request)
        return Response(
            content=body,
            media_type="text/x-shellscript; charset=utf-8",
            headers={
                "Content-Disposition": 'inline; filename="install.sh"',
                "Cache-Control": "no-store",
            },
        )

    @router.get("/healthz", summary="Liveness probe")
    async def healthz() -> JSONResponse:
        """Returns 200 OK. Used by Docker/Kubernetes liveness probes — no auth required."""
        return JSONResponse(
            content={
                "status": "ok",
                "service": settings.mcp_server_name,
                "version": resolve_service_version(settings),
                "environment": settings.runtime_environment(),
                "build_environment": settings.build_environment(),
                "build_environment_mismatch": settings.build_environment_mismatch(),
            }
        )

    @router.get("/readyz", summary="Readiness probe")
    async def readyz() -> JSONResponse:
        """Returns 200 when the app is ready to serve traffic — no auth required."""
        return JSONResponse(content={"status": "ready"})

    @router.get("/metrics", summary="Prometheus metrics")
    async def metrics() -> Response:
        """Prometheus metrics endpoint."""
        payload = render_prometheus_metrics()
        return Response(content=payload, media_type=METRICS_CONTENT_TYPE)

    @router.get("/version", summary="Service + contract version")
    async def version(request: Request) -> Response:
        """Unauthenticated version/contract block, no secrets. Mirrors incidentflow_status."""
        return _contract_json(
            request,
            {
                "service": settings.mcp_server_name,
                "service_version": resolve_service_version(settings),
                "api_version": contracts.API_VERSION,
                "contract_version": contracts.CONTRACT_VERSION,
                "supported_api_versions": list(contracts.SUPPORTED_API_VERSIONS),
                "supported_schema_versions": list(contracts.SUPPORTED_SCHEMA_VERSIONS),
                "deprecated_api_versions": list(contracts.DEPRECATED_API_VERSIONS),
                "environment": settings.runtime_environment(),
                "build_environment": settings.build_environment(),
                "build_environment_mismatch": settings.build_environment_mismatch(),
            },
        )

    @router.get("/schemas", summary="JSON Schema catalog")
    async def schemas(request: Request) -> Response:
        """Catalog of published JSON Schemas (envelope, error, per-tool responses)."""
        base = _public_oauth_issuer(settings, request)
        return _contract_json(request, contracts.schema_catalog(base_url=base))

    @router.get("/schemas/{schema_id}", summary="One JSON Schema by id")
    async def schema_by_id(schema_id: str, request: Request) -> Response:
        """Return one generated Draft 2020-12 JSON Schema, or 404 if unknown."""
        schema = contracts.get_schema(schema_id)
        if schema is None:
            raise HTTPException(status_code=404, detail=f"Unknown schema_id: {schema_id}")
        return _contract_json(request, schema, media_type="application/schema+json")

    @router.get(
        "/.well-known/oauth-protected-resource",
        summary="OAuth protected resource metadata",
    )
    async def oauth_protected_resource(request: Request) -> JSONResponse:
        return JSONResponse(content=_protected_resource_metadata(settings, request))

    @router.get(
        "/.well-known/oauth-protected-resource/mcp",
        summary="OAuth protected resource metadata (MCP path)",
    )
    async def oauth_protected_resource_mcp(request: Request) -> JSONResponse:
        return JSONResponse(content=_protected_resource_metadata(settings, request))

    @router.get(
        "/.well-known/oauth-authorization-server",
        summary="OAuth authorization server metadata",
    )
    async def oauth_authorization_server_metadata(request: Request) -> JSONResponse:
        return JSONResponse(content=_oauth_metadata(settings, request, openid=False))

    @router.get(
        "/.well-known/openid-configuration",
        summary="OpenID Connect discovery metadata",
    )
    async def openid_configuration(request: Request) -> JSONResponse:
        return JSONResponse(content=_oauth_metadata(settings, request, openid=True))

    @router.get("/.well-known/jwks.json", summary="OAuth JWKS redirect")
    async def oauth_jwks(request: Request) -> RedirectResponse:
        jwks_uri = settings.oauth_jwks_url or (
            f"{_oauth_authority_base(settings, request)}/.well-known/jwks.json"
        )
        if jwks_uri == str(request.url):
            raise HTTPException(status_code=404, detail="OAuth JWKS is not configured")
        return RedirectResponse(url=jwks_uri, status_code=307)

    @router.post("/register", summary="OAuth dynamic client registration bridge")
    @router.post("/oauth/register", summary="OAuth dynamic client registration bridge")
    async def oauth_register(request: Request) -> Response:
        return await _proxy_to_oauth_authority(request, settings, "/register")

    @router.get("/authorize", summary="OAuth authorization redirect")
    async def oauth_authorize(request: Request) -> RedirectResponse:
        auth_base = _oauth_authority_base(settings, request)
        if auth_base == str(request.base_url).rstrip("/"):
            raise HTTPException(
                status_code=404,
                detail="OAuth authorization server is not configured",
            )
        query = request.url.query
        suffix = f"?{query}" if query else ""
        return RedirectResponse(url=f"{auth_base}/authorize{suffix}", status_code=307)

    @router.post("/token", summary="OAuth token endpoint bridge")
    async def oauth_token(request: Request) -> Response:
        return await _proxy_to_oauth_authority(request, settings, "/token")

    @router.post("/revoke", summary="OAuth token revocation bridge")
    async def oauth_revoke(request: Request) -> Response:
        return await _proxy_to_oauth_authority(request, settings, "/revoke")

    @router.get("/.well-known/{challenge_path:path}", summary="OpenAI domain verification")
    async def openai_domain_verification(challenge_path: str) -> Response:
        """Return the configured OpenAI Apps domain-verification token."""
        configured_path = settings.openai_domain_verification_path
        token = settings.openai_domain_verification_token
        request_path = f"/.well-known/{challenge_path}"
        if (
            not configured_path
            or not token
            or not configured_path.startswith("/.well-known/")
            or request_path != configured_path
        ):
            raise HTTPException(status_code=404, detail="Not found")

        return Response(
            content=token.get_secret_value(),
            media_type="text/plain; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    return router
