from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .auth import AuthSettings
from .build import BuildSettings
from .environment import EnvironmentSettings
from .limits import LimitSettings
from .observability import ObservabilitySettings
from .platform import PlatformSettings
from .server import ServerSettings
from .tools import OutputValidationMode, ToolSettings
from .validators import (
    parse_cidrs,
    validate_endpoint_path,
    validate_otlp_endpoint,
    validate_startup_policy,
    validate_url,
)


class Settings(
    ServerSettings,
    EnvironmentSettings,
    AuthSettings,
    PlatformSettings,
    LimitSettings,
    ToolSettings,
    ObservabilitySettings,
    BuildSettings,
    BaseSettings,
):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        populate_by_name=True,
        hide_input_in_errors=True,
    )

    @field_validator("incidentflow_pat", mode="before")
    @classmethod
    def empty_local_pat(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator(
        "platform_api_base_url",
        "oauth_expected_issuer",
        "oauth_jwks_url",
        "mcp_canonical_resource",
        "mcp_resource_metadata_url",
        "grafana_public_base_url",
    )
    @classmethod
    def validate_http_url(cls, value: str | None) -> str | None:
        return validate_url(value, {"http", "https"}) if value is not None else None

    @field_validator("observability_otlp_endpoint")
    @classmethod
    def validate_tracing_endpoint(cls, value: str) -> str:
        return validate_otlp_endpoint(value)

    @field_validator("redis_url")
    @classmethod
    def validate_redis_url(cls, value: str) -> str:
        return validate_url(value, {"redis", "rediss"}, credentials=True)

    @field_validator(
        "platform_api_introspect_path",
        "platform_api_token_exchange_path",
        "platform_api_ai_jobs_path",
        "openai_domain_verification_path",
    )
    @classmethod
    def validate_path(cls, value: str | None) -> str | None:
        return validate_endpoint_path(value) if value is not None else None

    @field_validator("metrics_trusted_cidrs", "metrics_trusted_proxy_cidrs")
    @classmethod
    def validate_networks(cls, value: str) -> str:
        return ",".join(parse_cidrs(value))

    @field_validator("platform_api_token_exchange_scope")
    @classmethod
    def validate_exchange_scopes(cls, value: str) -> str:
        supported = {"incidents:read", "integrations:read"}
        scopes = value.split()
        if not scopes or len(scopes) != len(set(scopes)) or not set(scopes) <= supported:
            raise ValueError("token exchange scopes must be unique and read-only")
        return " ".join(scopes)

    @field_validator(
        "auth_mode",
        "rate_limit_authenticated_bucket_scope",
        "rate_limit_unauthenticated_bucket_scope",
        "mcp_output_validation_mode",
        mode="before",
    )
    @classmethod
    def normalize_enum(cls, value: str | None) -> str | None:
        return value.strip().lower() if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_policy_names(self) -> "Settings":
        from incidentflow_mcp.tools.registry import get_tool_specs

        overrides = self.tool_timeout_overrides_map()
        configured = self.expensive_tools_set() | overrides.keys()
        if configured and configured - {spec.name for spec in get_tool_specs()}:
            raise ValueError("expensive tools and timeout overrides must name registered MCP tools")
        if self.mcp_build_environment:
            self.build_environment()
        return self

    def build_environment_mismatch(self) -> bool:
        build_environment = self.build_environment()
        return build_environment is not None and build_environment != self.runtime_environment()

    def validate_startup(self, *, local_tokens_available: bool = False) -> None:
        validate_startup_policy(self, local_tokens_available=local_tokens_available)

    def managed_token_introspection_enabled(self) -> bool:
        return bool(self.auth_mode != "oauth" and self.platform_api_base_url)

    def shared_dev_kubernetes_allowed(self) -> bool:
        return (
            self.runtime_environment() == "dev"
            and self.shared_dev_kubernetes_enabled
            and bool(self.shared_dev_kubernetes_agent_id)
        )

    def async_tools_enabled(self) -> bool:
        if self.mcp_async_tools_enabled is not None:
            return self.mcp_async_tools_enabled
        return self.runtime_environment() == "production"

    def output_validation_mode(self) -> OutputValidationMode:
        if self.mcp_output_validation_mode is not None:
            return self.mcp_output_validation_mode
        if self.mcp_strict_output_validation is not None:
            return "enforce" if self.mcp_strict_output_validation else "off"
        return "observe" if self.runtime_environment() == "production" else "enforce"

    def strict_output_validation_enabled(self) -> bool:
        return self.output_validation_mode() == "enforce"


_settings: Settings | None = None


def get_settings() -> Settings:
    """Return the cached settings singleton."""
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings
