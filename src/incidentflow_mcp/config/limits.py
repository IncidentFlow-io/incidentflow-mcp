from typing import Literal

from pydantic import AliasChoices, BaseModel, Field

BucketScope = Literal["ip", "principal", "workspace"]


class LimitSettings(BaseModel):
    redis_url: str = Field(
        default="redis://localhost:6379/0",
        repr=False,
        description="Redis connection URL used for distributed rate limiting state",
    )
    rate_limit_unauth_per_min: int = Field(
        default=20,
        ge=1,
        le=100000,
        description="Transport-level requests per minute for unauthenticated IPs",
    )
    rate_limit_authenticated_per_min: int = Field(
        default=60,
        ge=1,
        le=100000,
        validation_alias=AliasChoices(
            "RATE_LIMIT_AUTHENTICATED_PER_MIN",
            "RATE_LIMIT_FREE_PER_MIN",
        ),
        description="Transport-level requests per minute for authenticated identities",
    )
    tool_limit_authenticated_per_min: int = Field(
        default=20,
        ge=1,
        le=100000,
        validation_alias=AliasChoices(
            "TOOL_LIMIT_AUTHENTICATED_PER_MIN",
            "TOOL_LIMIT_FREE_PER_MIN",
        ),
        description="MCP tools/call requests per minute for authenticated identities",
    )
    expensive_tool_limit_per_min: int = Field(
        default=5,
        ge=1,
        le=100000,
        description="Per-minute limit for expensive tools (per identity)",
    )
    tool_concurrency_authenticated: int = Field(
        default=2,
        ge=1,
        le=1000,
        validation_alias=AliasChoices("TOOL_CONCURRENCY_AUTHENTICATED", "TOOL_CONCURRENCY_FREE"),
        description="Max concurrent tool executions for authenticated identities",
    )
    tool_concurrency_queue_timeout_seconds: float = Field(
        default=5.0,
        ge=0.0,
        le=30.0,
        description=(
            "How long a tool call waits for a free concurrency slot before it is "
            "rejected with RATE_LIMITED/concurrency_limit (0 = reject immediately). "
            "The execution timeout starts after admission."
        ),
    )
    tool_timeout_seconds: int = Field(
        default=30,
        ge=1,
        le=3600,
        description="Default timeout (seconds) for tool execution",
    )
    tool_concurrency_max_queued: int = Field(default=8, ge=0, le=1000)
    expensive_tools: str | None = Field(
        default=None,
        description="Comma-separated list of expensive MCP tools",
    )
    tool_timeout_overrides: str = Field(
        default="",
        description="Comma-separated per-tool timeout overrides, e.g. 'tool_a=15,tool_b=45'",
    )
    rate_limit_auth_endpoints: str = Field(
        default="/authorize,/token,/register,/oauth/register",
        description=(
            "Comma-separated auth endpoint prefixes to protect with transport-level rate limiting"
        ),
    )
    rate_limit_authenticated_bucket_scope: BucketScope = Field(
        default="principal",
        description="Bucket scope for authenticated identities: ip | principal | workspace",
    )
    rate_limit_unauthenticated_bucket_scope: BucketScope = Field(
        default="ip",
        description="Bucket scope for unauthenticated identities: ip | principal | workspace",
    )

    def expensive_tools_set(self) -> set[str]:
        if self.expensive_tools is None:
            return set()
        names = [name.strip() for name in self.expensive_tools.split(",") if name.strip()]
        if len(set(names)) != len(names):
            raise ValueError("EXPENSIVE_TOOLS contains duplicate names")
        return set(names)

    def tool_timeout_overrides_map(self) -> dict[str, int]:
        overrides: dict[str, int] = {}
        if not self.tool_timeout_overrides.strip():
            return overrides
        for raw in self.tool_timeout_overrides.split(","):
            name, _separator, value = (part.strip() for part in raw.partition("="))
            if not name or not value.isascii() or not value.isdecimal() or len(value) > 4:
                raise ValueError("TOOL_TIMEOUT_OVERRIDES expects tool=seconds entries")
            if name in overrides:
                raise ValueError("TOOL_TIMEOUT_OVERRIDES contains a duplicate tool")
            seconds = int(value)
            if not 1 <= seconds <= 3600:
                raise ValueError("tool timeout overrides must be between 1 and 3600 seconds")
            overrides[name] = seconds
        return overrides

    def rate_limited_auth_endpoints(self) -> list[str]:
        return [item.strip() for item in self.rate_limit_auth_endpoints.split(",") if item.strip()]
