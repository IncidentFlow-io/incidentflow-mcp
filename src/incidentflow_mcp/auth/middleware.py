"""Bearer authentication middleware with dual OAuth+PAT mode."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import time
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from incidentflow_mcp.auth.context import (
    AuthContext,
    clear_current_auth_context,
    set_current_auth_context,
)
from incidentflow_mcp.auth.oauth import validate_oauth_access_token
from incidentflow_mcp.auth.repository import get_token_repository
from incidentflow_mcp.auth.scopes import (
    MCP_SCOPES,
    SCOPE_TOOLS_WRITE,
    ScopeRequirement,
    challenge_scope,
    decide,
    requirement_for_payload,
)
from incidentflow_mcp.auth.tokens import parse_token_id, verify_token
from incidentflow_mcp.config import get_settings
from incidentflow_mcp.logging_config import compact_log_fields
from incidentflow_mcp.observability.metrics import (
    mcp_auth_failures_total,
    mcp_auth_success_total,
    mcp_scope_decisions_total,
)

logger = logging.getLogger(__name__)

_PUBLIC_PATHS: frozenset[str] = frozenset(
    {
        "/healthz",
        "/readyz",
        "/version",
        "/schemas",
        "/install.sh",
        "/docs",
        "/openapi.json",
        "/redoc",
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/mcp",
        "/.well-known/oauth-authorization-server",
        "/.well-known/openid-configuration",
        "/.well-known/jwks.json",
        "/authorize",
        "/token",
        "/register",
        "/oauth/register",
        "/revoke",
    }
)

_MCP_ALLOWED_METHODS: frozenset[str] = frozenset({"GET", "POST", "OPTIONS"})

_SCOPE_POLICY: list[tuple[str, str]] = [
    ("/admin", "admin"),
    ("/mcp/tools", "mcp:tools:run"),
    ("/mcp/resources", "mcp:read"),
    ("/mcp", "mcp:read"),
]


def _required_scope_for_request(request: Request) -> str | None:
    path = request.url.path
    for prefix, scope in _SCOPE_POLICY:
        if path.startswith(prefix):
            return scope
    return None


def _record_auth_failure(reason: str) -> None:
    mcp_auth_failures_total.labels(reason=reason).inc()


def _log_auth_failure(request: Request, *, reason: str, **scope_fields: Any) -> None:
    logger.warning(
        "auth_failed",
        extra=compact_log_fields(
            error_code=f"auth_{reason}",
            error_type="AuthFailure",
            auth_failure_reason=reason,
            http_method=request.method,
            http_route=request.url.path,
            request_id=getattr(request.state, "request_id", None),
            forwarded_ip=_client_ip(request),
            user_agent=request.headers.get("user-agent", "")[:200],
            **scope_fields,
        ),
    )


def _safe_client_id_label(client_id: object) -> str:
    raw = str(client_id or "").strip()
    if not raw:
        return "unknown"
    lowered = raw.lower()
    if lowered.startswith(("if_oac_", "if_pat_", "sk-", "xoxb-", "xoxp-")):
        return "redacted"
    if len(raw) > 80:
        return "redacted"
    return raw


def _record_auth_success(*, client_id: object, auth_method: str) -> None:
    mcp_auth_success_total.labels(
        client_id=_safe_client_id_label(client_id),
        auth_method=auth_method,
    ).inc()


def _oauth_failure_reason(*, code: str, detail: str) -> str:
    if code == "insufficient_scope":
        return "insufficient_scope"
    if "expired" in detail.lower():
        return "expired_token"
    return "invalid_token"


def _is_openai_domain_verification_path(path: str) -> bool:
    settings = get_settings()
    if not settings.openai_domain_verification_path:
        return False
    return path == settings.openai_domain_verification_path


class BearerAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        clear_current_auth_context()
        try:
            if request.url.path == "/mcp" and request.method.upper() not in _MCP_ALLOWED_METHODS:
                return await call_next(request)

            if (
                request.url.path in _PUBLIC_PATHS
                or request.url.path.startswith("/schemas/")
                or _is_openai_domain_verification_path(request.url.path)
            ):
                return await call_next(request)

            error = await _verify_bearer(request)
            if error is not None:
                return error

            return await call_next(request)
        finally:
            clear_current_auth_context()


async def _verify_bearer(request: Request) -> JSONResponse | None:
    _set_auth_context(request, authenticated=False)

    if "token" in request.query_params or "access_token" in request.query_params:
        _record_auth_failure("query_token")
        _log_auth_failure(request, reason="query_token")
        return _unauthorized(
            "Tokens must be sent in the Authorization header, not as query parameters."
        )

    requirement = await _mcp_scope_requirement(request)

    auth_header = request.headers.get("Authorization", "")
    if not auth_header:
        if request.url.path == "/metrics" and _is_metrics_request_allowed_without_auth(request):
            return None
        if not _any_auth_configured():
            logger.warning("auth: no auth provider configured — MCP endpoint is UNPROTECTED")
            return None
        _record_auth_failure("missing_header")
        _log_auth_failure(request, reason="missing_header")
        return _unauthorized(
            "Missing or malformed Authorization: Bearer <token>.",
            required_scope=_challenge(request, requirement),
        )

    if not auth_header.lower().startswith("bearer "):
        _record_auth_failure("malformed_header")
        _log_auth_failure(request, reason="malformed_header")
        return _unauthorized("Missing or malformed Authorization: Bearer <token>.")

    token = auth_header[len("bearer ") :].strip()
    if not token:
        _record_auth_failure("empty_bearer")
        _log_auth_failure(request, reason="empty_bearer")
        return _unauthorized("Empty Bearer token.")

    # /mcp: validators only authenticate and report granted scopes; the MCP
    # permission model decides afterwards. Other paths keep a fixed URL scope.
    required_scope = None if requirement is not None else _required_scope_for_request(request)

    oauth_check = await _attempt_oauth_validation(
        request=request,
        token=token,
        required_scope=required_scope,
    )
    if oauth_check is not None:
        if oauth_check.status_code == 200:
            return await _authorize_scopes(request, requirement)
        return oauth_check

    pat_check = await introspect_managed_pat(
        request=request,
        token=token,
        required_scope=required_scope,
    )
    if pat_check is not None:
        if pat_check.status_code == 200:
            return await _authorize_scopes(request, requirement)
        if pat_check.status_code != 404:
            return pat_check

    local_check = validate_local_pat(request=request, token=token, required_scope=required_scope)
    if local_check is not None:
        if local_check.status_code == 200:
            return await _authorize_scopes(request, requirement)
        if local_check.status_code != 404:
            return local_check

    static_check = validate_static_pat(request=request, token=token)
    if static_check is not None:
        if static_check.status_code == 200:
            return await _authorize_scopes(request, requirement)
        return static_check

    if not _any_auth_configured():
        logger.warning("auth: no auth provider configured — MCP endpoint is UNPROTECTED")
        return None

    _record_auth_failure("invalid_token")
    _log_auth_failure(request, reason="invalid_token")
    return _unauthorized("Invalid token.", required_scope=_challenge(request, requirement))


async def _mcp_scope_requirement(request: Request) -> ScopeRequirement | None:
    """Scope the MCP request needs, from its JSON-RPC method; None for non-MCP paths."""

    if request.url.path != "/mcp":
        return None
    if request.method.upper() != "POST":
        return requirement_for_payload({"method": f"{request.method.upper()} stream"})
    try:
        payload = await request.json()
    except Exception:
        payload = None
    return requirement_for_payload(payload)


def _challenge(request: Request, requirement: ScopeRequirement | None) -> str | None:
    if requirement is not None:
        return challenge_scope(requirement)
    return _required_scope_for_request(request)


async def _authorize_scopes(
    request: Request, requirement: ScopeRequirement | None
) -> JSONResponse | None:
    """Apply the MCP permission model to an authenticated request."""

    if requirement is None:
        return None
    context = getattr(request.state, "auth_context", None) or {}
    granted = context.get("scopes")
    auth_method = str(context.get("auth_method") or "unknown")
    decision = decide(granted, requirement)
    mcp_scope_decisions_total.labels(
        required_scope=requirement.scope, decision=decision, auth_method=auth_method
    ).inc()
    if decision == "allow":
        return None
    _record_auth_failure("insufficient_scope")
    _log_auth_failure(
        request,
        reason="insufficient_scope",
        required_scope=requirement.scope,
        granted_scopes=[scope for scope in MCP_SCOPES if scope in (granted or [])],
    )
    detail = insufficient_scope_message(requirement, granted)
    response = _insufficient_scope(detail, scope=challenge_scope(requirement))
    if (
        requirement.scope == SCOPE_TOOLS_WRITE
        and auth_method == "oauth"
        and request.headers.get("user-agent", "").startswith("openai-mcp/")
    ):
        # OpenAI's connector expects a tool result for incremental OAuth. Other
        # MCP clients use the HTTP challenge. Neither path dispatches the tool.
        payload = await request.json()
        rpc_id = payload.get("id") if isinstance(payload, dict) else None
        if type(rpc_id) in (str, int) and payload.get("jsonrpc") == "2.0":
            return JSONResponse(
                content={
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": detail}],
                        "_meta": {"mcp/www_authenticate": [response.headers["WWW-Authenticate"]]},
                    },
                }
            )
    return response


async def _attempt_oauth_validation(
    *,
    request: Request,
    token: str,
    required_scope: str | None,
) -> JSONResponse | None:
    settings = get_settings()
    if not settings.oauth_validation_enabled():
        return None

    try:
        result = await validate_oauth_access_token(
            token=token,
            jwks_url=str(settings.oauth_jwks_url),
            issuer=str(settings.oauth_expected_issuer),
            audience=settings.mcp_canonical_resource,
            required_scope=required_scope,
            timeout_seconds=settings.platform_api_timeout_seconds,
        )
    except httpx.HTTPError as exc:
        logger.warning("auth: oauth jwks validation failed: %s", str(exc))
        return _service_unavailable("Token verification service unavailable")

    if result.ok:
        claims = result.claims or {}
        downstream_token = await _platform_bearer_token(token)
        if downstream_token is None:
            return _service_unavailable("Platform token exchange unavailable")
        _record_auth_success(
            client_id=claims.get("client_id") or "oauth_client",
            auth_method="oauth",
        )
        _set_auth_context(
            request,
            authenticated=True,
            auth_method="oauth",
            bearer_token=downstream_token,
            client_id=str(claims.get("client_id") or "oauth_client"),
            workspace_id=(str(claims.get("workspace_id")) if claims.get("workspace_id") else None),
            workspace_name=(
                str(claims.get("workspace_name")) if claims.get("workspace_name") else None
            ),
            workspace_slug=(
                str(claims.get("workspace_slug")) if claims.get("workspace_slug") else None
            ),
            workspace_role=(
                str(claims.get("workspace_role")) if claims.get("workspace_role") else None
            ),
            user_id=(str(claims.get("user_id")) if claims.get("user_id") else None),
            email=(str(claims.get("email")) if claims.get("email") else None),
            plan=None,
            scopes=_claim_scopes(claims),
            user_verified=True,
        )
        return JSONResponse(status_code=200, content={})

    if result.code == "insufficient_scope":
        _record_auth_failure("insufficient_scope")
        _log_auth_failure(request, reason="insufficient_scope")
        return _insufficient_scope("Insufficient token scope", scope=required_scope)

    # This looks like OAuth but failed validation; do not downcast to PAT.
    if result.code == "oauth_invalid":
        reason = _oauth_failure_reason(code=result.code, detail=result.detail)
        _record_auth_failure(reason)
        _log_auth_failure(request, reason=reason)
        return _unauthorized(result.detail, required_scope=required_scope)

    # not_oauth -> continue with PAT fallback.
    return None


# Exchanged Platform tokens, keyed by a hash of the MCP access token. A token is
# reused only until shortly before the expiry Platform reported, so caching never
# extends its validity; the MCP token itself is still validated on every request.
_EXCHANGE_CACHE_MAX_ENTRIES = 1024
_EXCHANGE_EXPIRY_MARGIN_SECONDS = 30.0
_EXCHANGE_DEFAULT_TTL_SECONDS = 60.0
_exchange_cache: dict[str, tuple[float, str]] = {}


def clear_token_exchange_cache() -> None:
    _exchange_cache.clear()


def _exchange_cache_key(source_token: str, scope: str) -> str:
    return hashlib.sha256(f"{scope}|{source_token}".encode()).hexdigest()


def _exchange_ttl_seconds(payload: dict[str, Any]) -> float:
    expires_in = payload.get("expires_in")
    if isinstance(expires_in, (int, float)) and expires_in > 0:
        return float(expires_in) - _EXCHANGE_EXPIRY_MARGIN_SECONDS
    return _EXCHANGE_DEFAULT_TTL_SECONDS


async def _platform_bearer_token(source_token: str) -> str | None:
    """Return a Platform-audience token when exchange is explicitly enabled."""

    settings = get_settings()
    if not settings.mcp_platform_token_exchange_enabled:
        # TODO(auth-migration): remove this legacy bearer forwarding branch
        # after exchange is enabled for 100% of traffic for 30 days.
        return source_token
    if not settings.platform_api_base_url or settings.platform_api_token_exchange_api_key is None:
        logger.error("auth: token exchange enabled without Platform URL or internal credential")
        return None

    cache_key = _exchange_cache_key(source_token, settings.platform_api_token_exchange_scope)
    now = time.monotonic()
    cached = _exchange_cache.get(cache_key)
    if cached is not None and cached[0] > now:
        return cached[1]

    url = f"{settings.platform_api_base_url.rstrip('/')}{settings.platform_api_token_exchange_path}"
    try:
        async with httpx.AsyncClient(timeout=settings.platform_api_timeout_seconds) as client:
            response = await client.post(
                url,
                data={
                    "subject_token": source_token,
                    "scope": settings.platform_api_token_exchange_scope,
                },
                headers={
                    "X-MCP-Internal-Api-Key": (
                        settings.platform_api_token_exchange_api_key.get_secret_value()
                    )
                },
            )
        response.raise_for_status()
        payload = response.json()
        access_token = payload.get("access_token") if isinstance(payload, dict) else None
        if not isinstance(access_token, str) or not access_token:
            return None
        ttl = _exchange_ttl_seconds(payload)
        if ttl > 0:
            if len(_exchange_cache) >= _EXCHANGE_CACHE_MAX_ENTRIES:
                _exchange_cache.clear()
            _exchange_cache[cache_key] = (now + ttl, access_token)
        return access_token
    except (httpx.HTTPError, ValueError):
        logger.warning("auth: MCP to Platform token exchange failed")
        return None


# Successful API-key introspections, keyed by a hash of the key. Every MCP request
# is authenticated; this removes the Platform round-trip (and its last-used write)
# from back-to-back calls. A revoked or expired key stops working within the TTL.
_INTROSPECTION_CACHE_TTL_SECONDS = 30.0
_INTROSPECTION_CACHE_MAX_ENTRIES = 2048
_introspection_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def clear_introspection_cache() -> None:
    _introspection_cache.clear()


def _introspection_cache_key(token: str, required_scope: str | None) -> str:
    return hashlib.sha256(f"{required_scope or ''}|{token}".encode()).hexdigest()


def _introspection_cache_get(token: str, required_scope: str | None) -> dict[str, Any] | None:
    entry = _introspection_cache.get(_introspection_cache_key(token, required_scope))
    if entry is None or entry[0] <= time.monotonic():
        return None
    return dict(entry[1])


def _seconds_until(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return (moment - datetime.now(UTC)).total_seconds()


def _introspection_cache_put(token: str, required_scope: str | None, data: Any) -> None:
    if not isinstance(data, dict):
        return
    ttl = _INTROSPECTION_CACHE_TTL_SECONDS
    # Never serve a cached result past the key's own expiry.
    remaining = _seconds_until(data.get("expires_at"))
    if remaining is not None:
        ttl = min(ttl, remaining)
    if ttl <= 0:
        return
    if len(_introspection_cache) >= _INTROSPECTION_CACHE_MAX_ENTRIES:
        _introspection_cache.clear()
    _introspection_cache[_introspection_cache_key(token, required_scope)] = (
        time.monotonic() + ttl,
        dict(data),
    )


async def introspect_managed_pat(
    *,
    request: Request,
    token: str,
    required_scope: str | None,
) -> JSONResponse | None:
    settings = get_settings()
    base_url = settings.platform_api_base_url
    if not settings.managed_token_introspection_enabled() or not base_url:
        return JSONResponse(status_code=404, content={})

    cached = _introspection_cache_get(token, required_scope)
    if cached is not None:
        return await _accept_introspected_token(request, token, cached)

    url = f"{base_url.rstrip('/')}{settings.platform_api_introspect_path}"
    payload = {"required_scope": required_scope}

    try:
        async with httpx.AsyncClient(timeout=settings.platform_api_timeout_seconds) as client:
            response = await client.post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                json=payload,
            )
    except httpx.HTTPError as exc:
        logger.warning("auth: platform-api introspection failed (%s): %s", url, str(exc))
        return _service_unavailable("Token verification service unavailable")

    if response.status_code == 200:
        data = response.json()
        _introspection_cache_put(token, required_scope, data)
        return await _accept_introspected_token(request, token, data)

    if response.status_code == 403:
        _record_auth_failure("insufficient_scope")
        _log_auth_failure(request, reason="insufficient_scope")
        return _insufficient_scope("Insufficient token scope", scope=required_scope)

    if response.status_code == 401:
        return JSONResponse(status_code=404, content={})

    logger.warning(
        "auth: platform-api introspection returned unexpected status %s: %s",
        response.status_code,
        response.text,
    )
    return _service_unavailable("Token verification service error")


async def _accept_introspected_token(
    request: Request, token: str, data: dict[str, Any]
) -> JSONResponse:
    # API keys never reach Platform APIs as raw keys when exchange is on: Platform
    # mints a short-lived JWT for them. Older Platform builds reject the exchange
    # for API keys, so fall back to the key itself (previous behavior).
    downstream_token = await _platform_bearer_token(token) or token
    _record_auth_success(client_id=data.get("credential_id"), auth_method="api_token")
    raw_scopes = data.get("scopes")
    scopes = [str(item) for item in raw_scopes] if isinstance(raw_scopes, list) else []
    _set_auth_context(
        request,
        authenticated=True,
        auth_method="api_token",
        bearer_token=downstream_token,
        scopes=scopes,
        client_id=data.get("credential_id"),
        workspace_id=data.get("workspace_id"),
        workspace_name=data.get("workspace_name"),
        workspace_slug=data.get("workspace_slug"),
        workspace_role=data.get("workspace_role"),
        user_id=data.get("user_id"),
        email=data.get("email"),
        plan=None,
        user_verified=True,
    )
    return JSONResponse(status_code=200, content={})


def validate_local_pat(
    *,
    request: Request,
    token: str,
    required_scope: str | None,
) -> JSONResponse | None:
    token_id = parse_token_id(token)
    if token_id is None:
        return JSONResponse(status_code=404, content={})

    repo = get_token_repository()
    record = repo.find_by_id(token_id)
    if record is None:
        _record_auth_failure("invalid_token")
        _log_auth_failure(request, reason="invalid_token")
        return _unauthorized("Invalid token.", required_scope=required_scope)

    if record.revoked_at is not None:
        _record_auth_failure("revoked_token")
        _log_auth_failure(request, reason="revoked_token")
        return _unauthorized("Token has been revoked.", required_scope=required_scope)

    now = datetime.now(UTC)
    if record.expires_at is not None and record.expires_at < now:
        _record_auth_failure("expired_token")
        _log_auth_failure(request, reason="expired_token")
        return _unauthorized("Token has expired.", required_scope=required_scope)

    if not verify_token(token, record.token_hash):
        _record_auth_failure("invalid_token")
        _log_auth_failure(request, reason="invalid_token")
        return _unauthorized("Invalid token.", required_scope=required_scope)

    if required_scope is not None and required_scope not in record.scopes:
        _record_auth_failure("insufficient_scope")
        _log_auth_failure(request, reason="insufficient_scope")
        return _insufficient_scope("Insufficient token scope", scope=required_scope)

    repo.update_last_used(token_id, now)
    _record_auth_success(client_id=token_id, auth_method="api_token")
    _set_auth_context(
        request,
        authenticated=True,
        auth_method="api_token",
        bearer_token=token,
        scopes=list(record.scopes),
        client_id=token_id,
        workspace_id=record.workspace_id,
        user_id=request.headers.get("x-user-id"),
        email=request.headers.get("x-user-email"),
        workspace_name=request.headers.get("x-workspace-name"),
        workspace_slug=request.headers.get("x-workspace-slug"),
        workspace_role=request.headers.get("x-workspace-role"),
        # Billing authority lives in Platform's entitlement projection. A client
        # header must never be able to opt itself into a more permissive plan.
        plan=None,
    )
    return JSONResponse(status_code=200, content={})


def validate_static_pat(*, request: Request, token: str) -> JSONResponse | None:
    settings = get_settings()
    expected_pat = settings.incidentflow_pat
    if expected_pat is None:
        return None

    expected = expected_pat.get_secret_value()
    if not hmac.compare_digest(token.encode(), expected.encode()):
        _record_auth_failure("invalid_token")
        _log_auth_failure(request, reason="invalid_token")
        return _unauthorized("Invalid token.")

    _record_auth_success(client_id="legacy_pat", auth_method="api_token")
    _set_auth_context(
        request,
        authenticated=True,
        auth_method="api_token",
        bearer_token=token,
        client_id="legacy_pat",
    )
    return JSONResponse(status_code=200, content={})


def _any_auth_configured() -> bool:
    settings = get_settings()
    if settings.oauth_validation_enabled():
        return True
    if settings.managed_token_introspection_enabled():
        return True
    if settings.incidentflow_pat is not None:
        return True
    return bool(get_token_repository().list_all())


def _www_authenticate_value(required_scope: str | None = None) -> str:
    settings = get_settings()
    base = f'Bearer resource_metadata="{settings.mcp_resource_metadata_url}"'
    if required_scope:
        return f'{base}, scope="{required_scope}"'
    return base


def _unauthorized(detail: str, *, required_scope: str | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=401,
        content={"detail": detail},
        headers={"WWW-Authenticate": _www_authenticate_value(required_scope)},
    )


def insufficient_scope_message(requirement: ScopeRequirement, granted: Any) -> str:
    """Human-readable refusal that tells the user how to proceed."""

    granted_list = [scope for scope in MCP_SCOPES if scope in (granted or [])]
    granted_text = " ".join(granted_list) or "no MCP scopes"
    base = (
        f"Insufficient token scope: {requirement.scope} is required for {requirement.target}; "
        f"this authorization grants {granted_text}."
    )
    if requirement.scope != SCOPE_TOOLS_WRITE:
        return base
    tool = requirement.target.removeprefix("tools/call:")
    return (
        f"{base} {tool} changes workspace data, so it needs write access even with "
        "dry_run=true (previews are authorized like writes). Re-authorize the IncidentFlow "
        "connector and approve the additional mcp:tools:write permission, then retry. "
        "Workspace roles do not extend the OAuth grant, and refreshing the token keeps "
        "the original scope."
    )


def _insufficient_scope(detail: str, *, scope: str | None) -> JSONResponse:
    """RFC 6750 §3.1: a valid token without the needed scope is 403, not 401.

    401 would make MCP clients treat the token as invalid and restart sign-in;
    403 with ``error="insufficient_scope"`` lets them request the missing scope.
    """

    settings = get_settings()
    challenge = (
        'Bearer error="insufficient_scope", error_description="Additional OAuth scope required", '
        f'resource_metadata="{settings.mcp_resource_metadata_url}"'
    )
    if scope:
        challenge += f', scope="{scope}"'
    return JSONResponse(
        status_code=403,
        content={"detail": detail, "error": "insufficient_scope", "required_scope": scope},
        headers={"WWW-Authenticate": challenge},
    )


def _claim_scopes(claims: dict[str, Any]) -> list[str]:
    raw = claims.get("scope", claims.get("scp", ""))
    if isinstance(raw, str):
        return [item for item in raw.split() if item]
    if isinstance(raw, list):
        return [str(item) for item in raw]
    return []


def _service_unavailable(detail: str) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": detail})


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client:
        if request.client.host == "testclient":
            return "127.0.0.1"
        return request.client.host
    return "unknown"


def _metrics_source_ip(request: Request) -> str:
    """Source IP for the unauthenticated ``/metrics`` allowlist.

    Never trusts the LEFT-most ``X-Forwarded-For`` entry (it is client-supplied
    and therefore spoofable — sending ``X-Forwarded-For: 127.0.0.1`` must not
    grant the bypass). A pod-direct Prometheus scrape carries no XFF, so the
    socket peer is authoritative; a request that reached us through the mesh edge
    has the real client appended by the trusted gateway, so the RIGHT-most hop is
    used. The ingress ``AuthorizationPolicy`` that denies ``/metrics`` on public
    hosts is the primary control — this is defense-in-depth.
    """
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        hops = [part.strip() for part in forwarded.split(",") if part.strip()]
        if hops:
            return hops[-1]
    if request.client:
        if request.client.host == "testclient":
            return "127.0.0.1"
        return request.client.host
    return "unknown"


def _is_metrics_request_allowed_without_auth(request: Request) -> bool:
    client_ip = _metrics_source_ip(request)
    try:
        ip_obj = ipaddress.ip_address(client_ip)
    except ValueError:
        return False

    settings = get_settings()
    for cidr in settings.metrics_trusted_cidrs_list():
        try:
            if ip_obj in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError:
            logger.warning("auth: invalid CIDR in METRICS_TRUSTED_CIDRS: %s", cidr)
            continue
    return False


def _set_auth_context(
    request: Request,
    *,
    authenticated: bool,
    auth_method: str | None = None,
    bearer_token: str | None = None,
    client_id: str | None = None,
    workspace_id: str | None = None,
    workspace_name: str | None = None,
    workspace_slug: str | None = None,
    workspace_role: str | None = None,
    user_id: str | None = None,
    email: str | None = None,
    plan: str | None = None,
    scopes: list[str] | None = None,
    user_verified: bool = False,
) -> None:
    """``scopes=None`` marks an unscoped credential (legacy static PAT)."""
    context: AuthContext = {
        "authenticated": authenticated,
        "auth_method": auth_method,
        "bearer_token": bearer_token,
        "client_id": client_id,
        "workspace_id": workspace_id,
        "workspace_name": workspace_name,
        "workspace_slug": workspace_slug,
        "workspace_role": workspace_role,
        "user_id": user_id,
        "email": email,
        "plan": plan,
        "scopes": scopes,
        "user_verified": user_verified and bool(user_id),
    }
    request.state.auth_context = context
    set_current_auth_context(context)
