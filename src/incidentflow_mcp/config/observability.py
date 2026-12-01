from pydantic import BaseModel, Field


class ObservabilitySettings(BaseModel):
    mcp_session_idle_timeout_seconds: int = Field(
        default=1800,
        ge=1,
        le=86400,
        description=(
            "Idle timeout for inferred MCP sessions; expired sessions are "
            "marked as terminated for metrics."
        ),
    )
    observability_enabled: bool = Field(
        default=True,
        description="Enable Prometheus metrics and OTel tracing when True.",
    )
    observability_tracing_enabled: bool = Field(
        default=False,
        description="Enable distributed tracing via OTEL SDK (requires OTEL packages).",
    )
    observability_otlp_endpoint: str = Field(
        default="otel-collector.observability.svc.cluster.local:4317",
        description="gRPC OTLP endpoint for trace export.",
    )
    http_slow_request_threshold_ms: int = Field(
        default=1000,
        ge=1,
        description="Emit a warning when an HTTP request is slower than this threshold.",
    )
    mcp_slow_tool_threshold_ms: int = Field(
        default=3000,
        ge=1,
        description="Emit a warning when an MCP tool call is slower than this threshold.",
    )
    # service_version is intentionally NOT a setting: it is resolved in exactly one
    # place — incidentflow_mcp.version.resolve_service_version(settings) — and passed
    # to the OTEL resource, logs and the FastAPI app from there. See docs/api-versioning.md.
    k8s_namespace_name: str | None = Field(
        default=None,
        description="Kubernetes namespace attached to OTEL resource.",
    )
    analytics_events_enabled: bool = Field(
        default=False,
        description="Publish privacy-safe canonical product events after MCP tool calls.",
    )
    analytics_emit_customer_events: bool = Field(
        default=False,
        description=(
            "Opt in to customer-class analytics outside production. Intended only for "
            "an explicitly configured local/staging analytics environment."
        ),
    )
    analytics_stream_name: str = Field(default="incidentflow.analytics.events.v1")
    analytics_stream_maxlen: int = Field(default=100_000, ge=1_000, le=10_000_000)
    analytics_publish_timeout_ms: int = Field(default=50, ge=1, le=1_000)
    metrics_trusted_cidrs: str = Field(
        default="127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16",
        description=(
            "Comma-separated CIDRs allowed to read /metrics without bearer auth. "
            "Use private cluster CIDRs to keep Prometheus scraping working."
        ),
    )
    metrics_trusted_proxy_cidrs: str = ""

    def metrics_trusted_cidrs_list(self) -> list[str]:
        return self.metrics_trusted_cidrs.split(",") if self.metrics_trusted_cidrs else []
