from typing import Literal

from pydantic import AliasChoices, BaseModel, Field, SecretStr

OutputValidationMode = Literal["off", "observe", "enforce"]


class ToolSettings(BaseModel):
    shared_dev_kubernetes_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("SHARED_DEV_KUBERNETES_ENABLED"),
        description="Enable shared development Kubernetes fallback outside production.",
    )
    shared_dev_kubernetes_agent_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "SHARED_DEV_KUBERNETES_AGENT_ID",
            "SHARED_DEV_KUBERNETES_CLUSTER_ID",
        ),
        description="Shared development Kubernetes cluster/agent id used by platform-api.",
    )
    shared_dev_kubernetes_cluster_name: str = Field(
        default="incidentflow-dev",
        validation_alias=AliasChoices("SHARED_DEV_KUBERNETES_CLUSTER_NAME"),
        description="Display name for the shared development Kubernetes cluster.",
    )

    mcp_async_tools_enabled: bool | None = Field(
        default=None,
        description="Enable async orchestration for heavy MCP tools (default: True in production).",
    )
    mcp_oms_persist_enabled: bool = Field(
        default=False,
        description=(
            "When true, external status tool requests trigger OMS persistence side-effects."
        ),
    )
    mcp_memory_consult_enabled: bool = Field(
        default=True,
        description=(
            "When true, diagnostic tools consult semantic memory (runbooks/RCAs/similar "
            "incidents) and attach a memory_context block to their response."
        ),
    )
    grafana_public_base_url: str = Field(
        default="https://grafana.incidentflow.io",
        description="Public Grafana origin used by Apps SDK widget redirect CSP.",
    )
    slack_bot_token: SecretStr | None = Field(
        default=None,
        description="Slack Bot User OAuth Token used by Slack read-only MCP tools.",
    )
    slack_alerts_channel: str = Field(
        default="alerts",
        description=(
            "Alert channel for a local SLACK_BOT_TOKEN when the caller names none. "
            "Platform mode ignores it and reads the workspace's approved alert channels."
        ),
    )
    slack_alerts_default_limit: int = Field(
        default=50,
        ge=1,
        le=200,
        description="Default number of recent Slack alert messages to retrieve.",
    )

    # -----------------------------------------------------------------------
    # Example tool knobs (extend as needed)
    # -----------------------------------------------------------------------
    max_alert_correlation_window_minutes: int = Field(
        default=60,
        ge=1,
        le=10080,
        description="Time window used by correlate_alerts tool",
    )
    mcp_strict_output_validation: bool | None = Field(
        default=None,
        validation_alias=AliasChoices("MCP_STRICT_OUTPUT_VALIDATION"),
        description=(
            "Validate every tool response envelope against its published JSON "
            "Schema (with a date-time format checker) at runtime. When unset, "
            "defaults on outside production and off in production so a schema lag "
            "never breaks a live response."
        ),
    )

    mcp_output_validation_mode: OutputValidationMode | None = None
