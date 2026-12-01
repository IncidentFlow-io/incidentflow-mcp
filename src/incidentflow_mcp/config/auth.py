from typing import Literal
from urllib.parse import SplitResult, urlsplit

from pydantic import BaseModel, Field, SecretStr


class AuthSettings(BaseModel):
    incidentflow_pat: SecretStr | None = Field(
        default=None,
        description="Static Bearer PAT for local dev auth (INCIDENTFLOW_PAT)",
    )

    oauth_expected_issuer: str | None = Field(
        default=None,
        description="Expected issuer for OAuth JWT access tokens",
    )
    oauth_jwks_url: str | None = Field(
        default=None,
        description="JWKS URL for OAuth access token signature verification",
    )
    auth_mode: Literal["dual", "oauth", "pat"] = Field(
        default="dual",
        description="Authentication policy: dual, oauth, or pat.",
    )
    mcp_platform_token_exchange_enabled: bool = Field(
        default=False,
        description="Exchange validated MCP tokens for short-lived Platform audience tokens.",
    )
    platform_api_token_exchange_path: str = Field(
        default="/internal/token-exchange",
        description="Internal Platform API endpoint used for MCP token exchange.",
    )
    platform_api_token_exchange_scope: str = Field(
        default="incidents:read integrations:read",
        description="Bounded Platform scopes requested by MCP during token exchange.",
    )
    platform_api_token_exchange_api_key: SecretStr | None = Field(
        default=None,
        description="Dedicated internal credential for MCP token exchange.",
    )
    mcp_canonical_resource: str = Field(
        default="https://mcp.incidentflow.io/mcp",
        description="Canonical OAuth resource identifier for this MCP server",
    )
    mcp_resource_metadata_url: str = Field(
        default="https://mcp.incidentflow.io/.well-known/oauth-protected-resource",
        description="Canonical OAuth protected resource metadata URL",
    )
    mcp_allow_unauthenticated_local: bool = False

    def oauth_validation_enabled(self) -> bool:
        return bool(self.auth_mode != "pat" and self.oauth_expected_issuer and self.oauth_jwks_url)

    def validate_oauth_discovery(self) -> None:
        """Fail startup when published OAuth identity differs from token validation."""
        if bool(self.oauth_expected_issuer) != bool(self.oauth_jwks_url):
            raise ValueError("OAUTH_EXPECTED_ISSUER and OAUTH_JWKS_URL must be configured together")
        canonical_configured = "mcp_canonical_resource" in self.model_fields_set
        if not self.oauth_validation_enabled() and not canonical_configured:
            return

        resource = self.mcp_canonical_resource
        issuer = self.oauth_expected_issuer or resource.removesuffix("/mcp")
        metadata = self.mcp_resource_metadata_url
        parsed_issuer = urlsplit(issuer)
        parsed_resource = urlsplit(resource)
        parsed_metadata = urlsplit(metadata)
        jwks = self.oauth_jwks_url or ""
        parsed_jwks = urlsplit(jwks)
        local_hosts = {"localhost", "127.0.0.1", "::1"}

        def valid_url(url: str, parsed: SplitResult) -> bool:
            return bool(
                parsed.scheme in {"https", "http"}
                and parsed.hostname
                and (parsed.scheme == "https" or parsed.hostname in local_hosts)
                and not parsed.username
                and not parsed.password
                and not parsed.query
                and not parsed.fragment
                and not url.endswith("/")
            )

        if not valid_url(issuer, parsed_issuer) or parsed_issuer.path:
            raise ValueError(
                "OAUTH_EXPECTED_ISSUER must be a public HTTPS origin or local HTTP origin"
            )
        if (
            not valid_url(resource, parsed_resource)
            or parsed_resource.path != "/mcp"
            or (parsed_resource.scheme, parsed_resource.netloc)
            != (parsed_issuer.scheme, parsed_issuer.netloc)
        ):
            raise ValueError("MCP_CANONICAL_RESOURCE must equal OAUTH_EXPECTED_ISSUER + /mcp")
        if metadata != f"{issuer}/.well-known/oauth-protected-resource" or not valid_url(
            metadata, parsed_metadata
        ):
            raise ValueError("MCP_RESOURCE_METADATA_URL must match OAUTH_EXPECTED_ISSUER")
        if self.oauth_validation_enabled() and not valid_url(jwks, parsed_jwks):
            raise ValueError("OAUTH_JWKS_URL must use HTTPS or local loopback HTTP")
