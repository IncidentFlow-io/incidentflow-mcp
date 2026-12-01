"""Cross-field checks for the runtime configuration."""

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from .settings import Settings


def validate_url(value: str, schemes: set[str], *, credentials: bool = False) -> str:
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme in schemes
            and parsed.hostname
            and (parsed.port is None or parsed.port > 0)
            and not parsed.fragment
            and (credentials or not parsed.query)
            and "\\" not in value
            and (credentials or (parsed.username is None and parsed.password is None))
            and not any(char.isspace() or ord(char) < 32 for char in value)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(f"expected a valid {' or '.join(sorted(schemes))} URL")
    return value


def validate_endpoint_path(value: str) -> str:
    if (
        not value.startswith("/")
        or value.startswith("//")
        or any(char.isspace() or char in "?#\\" for char in value)
    ):
        raise ValueError("expected an absolute endpoint path without query or fragment")
    return value


def parse_cidrs(value: str) -> list[str]:
    if not value.strip():
        return []
    try:
        networks = [ipaddress.ip_network(part.strip(), strict=True) for part in value.split(",")]
    except ValueError:
        raise ValueError("expected a list of CIDR networks in canonical form") from None
    if any(network.prefixlen == 0 for network in networks):
        raise ValueError("trust lists cannot include a catch-all CIDR")
    return [str(network) for network in networks]


def validate_otlp_endpoint(value: str) -> str:
    if "://" in value:
        validate_url(value, {"http", "https"})
        return value
    validate_url(f"http://{value}", {"http"})
    parsed = urlsplit(f"//{value}")
    if parsed.port is None or parsed.path:
        raise ValueError("OTLP endpoint must be host:port or an HTTP(S) URL")
    return value


def validate_startup_policy(settings: Settings, *, local_tokens_available: bool) -> None:
    settings.validate_oauth_discovery()
    runtime = settings.runtime_environment()
    local_pat = settings.incidentflow_pat is not None and bool(
        settings.incidentflow_pat.get_secret_value().strip()
    )
    if settings.incidentflow_pat is not None and not local_pat:
        raise RuntimeError("INCIDENTFLOW_PAT must be nonempty when configured")
    if runtime != "dev" and settings.shared_dev_kubernetes_enabled:
        raise RuntimeError("Shared development Kubernetes fallback is allowed only in dev")
    if (
        settings.shared_dev_kubernetes_enabled
        and not (settings.shared_dev_kubernetes_agent_id or "").strip()
    ):
        raise RuntimeError("Shared development Kubernetes requires an agent ID")
    if runtime != "dev" and settings.mcp_default_workspace_id:
        raise RuntimeError("MCP_DEFAULT_WORKSPACE_ID is allowed only in dev")
    if runtime != "dev" and settings.oauth_validation_enabled():
        if not all(
            url and url.startswith("https://")
            for url in (settings.oauth_expected_issuer, settings.oauth_jwks_url)
        ):
            raise RuntimeError("OAuth issuer and JWKS require HTTPS outside dev")
    if runtime != "dev" and local_pat:
        raise RuntimeError("INCIDENTFLOW_PAT is a local-development master token")
    if settings.mcp_allow_unauthenticated_local:
        if runtime != "dev" or settings.host not in {"localhost", "127.0.0.1", "::1"}:
            raise RuntimeError("Unauthenticated local development requires a loopback dev bind")
    if settings.auth_mode == "oauth" and not settings.oauth_validation_enabled():
        raise RuntimeError("AUTH_MODE=oauth requires an OAuth issuer and JWKS URL")
    if settings.auth_mode == "pat" and (settings.oauth_expected_issuer or settings.oauth_jwks_url):
        raise RuntimeError("AUTH_MODE=pat cannot enable OAuth credentials")
    if settings.mcp_platform_token_exchange_enabled and (
        not settings.platform_api_base_url
        or settings.platform_api_token_exchange_api_key is None
        or not settings.platform_api_token_exchange_api_key.get_secret_value().strip()
    ):
        raise RuntimeError("Token exchange requires a Platform API URL and dedicated credential")
    if settings.oauth_validation_enabled() or settings.managed_token_introspection_enabled():
        return
    if runtime == "production":
        raise RuntimeError("Auth must be configured in production")
    if runtime == "dev" and (
        local_pat or local_tokens_available or settings.mcp_allow_unauthenticated_local
    ):
        return
    raise RuntimeError("Configure authentication or explicitly opt in to loopback dev access")
