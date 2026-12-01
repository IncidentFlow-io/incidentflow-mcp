from pydantic import BaseModel, Field, SecretStr


class ServerSettings(BaseModel):
    host: str = Field(default="0.0.0.0", description="Bind host")
    port: int = Field(default=8000, ge=1, le=65535, description="Bind port")
    http_concurrency_limit: int | None = Field(
        default=None,
        ge=1,
        le=100_000,
        description="Optional per-process Uvicorn connection/task cap",
    )
    log_level: str = Field(default="info", description="Logging level")
    log_format: str = Field(
        default="text",
        description="Log format: text or json.",
    )
    library_log_level: str = Field(
        default="warning",
        description="Default log level for noisy third-party libraries.",
    )
    mcp_server_name: str = Field(default="incidentflow-mcp", description="MCP server name")
    mcp_server_version: str = Field(default="0.1.0", description="MCP server version")
    openai_domain_verification_path: str | None = Field(
        default=None,
        description=(
            "Optional absolute /.well-known path used by OpenAI Apps domain verification."
        ),
    )
    openai_domain_verification_token: SecretStr | None = Field(
        default=None,
        description="Optional OpenAI Apps domain verification token returned as plain text.",
    )
