import httpx
import pytest

from incidentflow_mcp.config import Settings
from incidentflow_mcp.mcp.services.slack_access import (
    platform_slack_error_json,
    resolve_slack_tool_access,
    workspace_context_required_error,
)
from incidentflow_mcp.platform_api.slack_client import PlatformSlackAPIError, PlatformSlackClient


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        platform_api_base_url="https://platform.example",
        platform_api_internal_api_key="internal-token",
        environment="test",
        log_level="warning",
    )


def _client() -> PlatformSlackClient:
    return PlatformSlackClient(_settings(), workspace_id="workspace-1")


def test_platform_slack_error_preserves_platform_code() -> None:
    client = _client()
    response = httpx.Response(
        404,
        json={
            "code": "slack_not_connected_for_workspace",
            "message": "Slack integration is not connected",
        },
        request=httpx.Request("GET", "https://platform.example/internal/integrations/slack"),
    )

    with pytest.raises(PlatformSlackAPIError) as exc_info:
        client._raise_for_platform_error(response)

    assert exc_info.value.code == "slack_not_connected_for_workspace"
    assert str(exc_info.value) == "slack_not_connected_for_workspace"


def test_mcp_platform_slack_error_json_preserves_code() -> None:
    payload = platform_slack_error_json(
        PlatformSlackAPIError(
            "slack_bot_not_in_channel",
            "Invite the IncidentFlow bot to this Slack channel.",
        )
    )

    assert "slack_bot_not_in_channel" in payload
    assert "Invite the IncidentFlow bot" in payload


def test_workspace_context_required_error_is_structured() -> None:
    payload = workspace_context_required_error()

    assert "mcp_workspace_context_required" in payload
    assert "Authorize the MCP client through IncidentFlow OAuth" in payload


def test_production_slack_access_requires_platform_mode() -> None:
    settings = Settings(
        _env_file=None,
        environment="production",
        platform_api_base_url=None,
        platform_api_internal_api_key=None,
        slack_bot_token="xoxb-legacy",
    )

    with pytest.raises(ValueError, match="slack_platform_mode_required"):
        resolve_slack_tool_access(
            settings,
            workspace_id=None,
            token_workspace_id="workspace-1",
        )


def test_production_slack_access_uses_platform_client_even_with_legacy_token() -> None:
    settings = Settings(
        _env_file=None,
        environment="production",
        platform_api_base_url="https://platform.example",
        platform_api_internal_api_key="internal-token",
        slack_bot_token="xoxb-legacy",
    )

    token, platform_client = resolve_slack_tool_access(
        settings,
        workspace_id=None,
        token_workspace_id="workspace-1",
    )

    assert token is None
    assert isinstance(platform_client, PlatformSlackClient)


@pytest.mark.asyncio
async def test_resolve_channel_requires_enabled_alert_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()

    async def allowed_channels(*, purpose: str | None = None) -> list[dict[str, object]]:
        assert purpose == "alerts"
        return []

    monkeypatch.setattr(client, "allowed_channels", allowed_channels)

    with pytest.raises(PlatformSlackAPIError) as exc_info:
        await client.resolve_channel("alerts")
    assert exc_info.value.code == "no_enabled_alert_channel_for_workspace"


@pytest.mark.asyncio
async def test_resolve_channel_rejects_channel_outside_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()

    async def allowed_channels(*, purpose: str | None = None) -> list[dict[str, object]]:
        assert purpose == "alerts"
        return [{"id": "C_ALLOWED", "name": "alerts"}]

    monkeypatch.setattr(client, "allowed_channels", allowed_channels)

    with pytest.raises(PlatformSlackAPIError) as exc_info:
        await client.resolve_channel("ops")
    assert exc_info.value.code == "slack_channel_not_in_allowlist"
    assert exc_info.value.details["requested_channel"] == "ops"
    assert exc_info.value.details["approved_channels"] == ["alerts"]


@pytest.mark.asyncio
async def test_resolve_channel_accepts_allowed_channel_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()

    async def allowed_channels(*, purpose: str | None = None) -> list[dict[str, object]]:
        assert purpose == "alerts"
        return [{"id": "C_ALLOWED", "name": "alerts"}]

    monkeypatch.setattr(client, "allowed_channels", allowed_channels)

    assert await client.resolve_channel("#alerts") == ("C_ALLOWED", "alerts")


@pytest.mark.parametrize(
    ("upstream", "granular", "code", "retryable"),
    [
        ("slack_channel_not_found", "SLACK_CHANNEL_NOT_FOUND", "INTEGRATION_UNAVAILABLE", False),
        (
            "slack_channel_not_in_allowlist",
            "SLACK_CHANNEL_NOT_APPROVED",
            "PERMISSION_DENIED",
            False,
        ),
        ("slack_bot_not_in_channel", "SLACK_BOT_NOT_IN_CHANNEL", "INTEGRATION_UNAVAILABLE", False),
        ("slack_token_missing_scope", "SLACK_MISSING_SCOPE", "INTEGRATION_UNAVAILABLE", False),
        ("slack_auth_expired", "SLACK_AUTH_EXPIRED", "INTEGRATION_UNAVAILABLE", False),
        ("slack_rate_limited", "SLACK_RATE_LIMITED", "RATE_LIMITED", True),
        ("slack_channel_id_invalid", "SLACK_CHANNEL_ID_INVALID", "INVALID_ARGUMENT", False),
    ],
)
def test_slack_errors_keep_canonical_code_and_add_granular_detail(
    upstream: str, granular: str, code: str, retryable: bool
) -> None:
    """MCP-001: granular Slack code in error.details, canonical code at the top."""
    from incidentflow_mcp.mcp.errors import tool_error_fields
    from incidentflow_mcp.mcp.services.slack_access import slack_tool_error

    fields = tool_error_fields(
        slack_tool_error(
            PlatformSlackAPIError(
                upstream,
                "message",
                details={"action": "x", "bot_token": "xoxb-secret"},
                retry_after_seconds=5 if retryable else None,
            )
        )
    )

    assert fields["code"] == code
    assert fields["retryable"] is retryable
    assert fields["details"]["slack_error_code"] == granular
    assert fields["details"]["upstream_code"] == upstream
    assert fields["details"]["integration"] == "slack"
    assert fields["details"]["remediation"]
    assert "bot_token" not in fields["details"]
    if retryable:
        assert fields["details"]["retry_after_seconds"] == 5


def test_platform_error_details_and_retry_after_are_preserved() -> None:
    client = _client()
    response = httpx.Response(
        429,
        headers={"Retry-After": "7"},
        json={
            "code": "slack_rate_limited",
            "message": "Slack rate limited IncidentFlow. Retry later.",
            "details": {"retry_after_seconds": 7},
        },
        request=httpx.Request("POST", "https://platform.example/internal/integrations/slack"),
    )

    with pytest.raises(PlatformSlackAPIError) as exc_info:
        client._raise_for_platform_error(response)

    assert exc_info.value.retry_after_seconds == 7
    assert exc_info.value.details == {"retry_after_seconds": 7}


def test_local_slack_channel_lookup_failure_is_structured() -> None:
    from incidentflow_mcp.mcp.errors import tool_error_fields
    from incidentflow_mcp.mcp.services.slack_access import slack_tool_error
    from incidentflow_mcp.slack.slack_client import SlackAPIError

    fields = tool_error_fields(
        slack_tool_error(SlackAPIError(method="conversations.history", error="not_in_channel"))
    )
    assert fields["code"] == "INTEGRATION_UNAVAILABLE"
    assert fields["details"]["slack_error_code"] == "SLACK_BOT_NOT_IN_CHANNEL"
