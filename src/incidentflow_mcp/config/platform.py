from pydantic import AliasChoices, BaseModel, Field, SecretStr


class PlatformSettings(BaseModel):
    platform_api_base_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("PLATFORM_API_BASE_URL", "INCIDENTFLOW_API_BASE_URL"),
        description="Base URL for managed token introspection (e.g. http://127.0.0.1:8000)",
    )
    platform_api_introspect_path: str = Field(
        default="/api/v1/tokens/introspect",
        description="Path to managed token introspection endpoint on platform-api",
    )
    platform_api_timeout_seconds: float = Field(
        default=5.0,
        gt=0,
        le=300,
        description="HTTP timeout for token introspection calls",
    )
    platform_api_internal_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "PLATFORM_API_INTERNAL_TOKEN",
            "PLATFORM_API_INTERNAL_API_KEY",
        ),
        description="Optional service-to-service API key for MCP -> platform-api calls",
    )
    platform_api_ai_jobs_path: str = Field(
        default="/api/v1/ai/jobs",
        description="Path for MCP async job submit/poll endpoints on platform-api",
    )
    platform_api_ai_poll_after_seconds: int = Field(
        default=2,
        ge=1,
        le=60,
        description="Suggested poll interval in async MCP tool responses",
    )
    mcp_default_workspace_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "INCIDENTFLOW_WORKSPACE_ID",
            "MCP_DEFAULT_WORKSPACE_ID",
            "DEFAULT_WORKSPACE_ID",
        ),
        description=(
            "Optional default workspace_id used for async job orchestration "
            "when tool input omits workspace_id."
        ),
    )
