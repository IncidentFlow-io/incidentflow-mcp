"""Slack access resolution for MCP Slack tools."""

from __future__ import annotations

import json
from dataclasses import dataclass

from incidentflow_mcp.config import Settings
from incidentflow_mcp.mcp.errors import tool_error
from incidentflow_mcp.mcp.services.async_jobs import resolve_job_workspace_id
from incidentflow_mcp.platform_api.slack_client import PlatformSlackAPIError, PlatformSlackClient
from incidentflow_mcp.slack.slack_client import SlackAPIError


def platform_slack_mode_enabled(settings: Settings) -> bool:
    return bool(settings.platform_api_base_url and settings.platform_api_internal_api_key)


def resolve_slack_tool_access(
    settings: Settings,
    *,
    workspace_id: str | None,
    token_workspace_id: str,
) -> tuple[str | None, PlatformSlackClient | None]:
    resolved_workspace_id = resolve_job_workspace_id(
        workspace_id,
        token_workspace_id=token_workspace_id,
        default_workspace_id=settings.mcp_default_workspace_id,
    )

    if platform_slack_mode_enabled(settings):
        return None, PlatformSlackClient(settings, workspace_id=resolved_workspace_id)

    if settings.runtime_environment() == "production":
        raise ValueError(
            "slack_platform_mode_required: configure PLATFORM_API_BASE_URL and "
            "PLATFORM_API_INTERNAL_TOKEN for Slack MCP tools in production"
        )

    token = settings.slack_bot_token
    if token is None:
        raise ValueError(
            "slack_token_missing: configure platform Slack mode or local SLACK_BOT_TOKEN"
        )

    return token.get_secret_value(), None


@dataclass(frozen=True, slots=True)
class SlackAccessResolver:
    settings: Settings

    def resolve(
        self,
        workspace_id: str | None,
        token_workspace_id: str,
    ) -> tuple[str | None, PlatformSlackClient | None]:
        return resolve_slack_tool_access(
            self.settings,
            workspace_id=workspace_id,
            token_workspace_id=token_workspace_id,
        )


def tool_error_json(code: str, message: str, **details: object) -> str:
    payload: dict[str, object] = {"error": code, "code": code, "message": message}
    if details:
        payload["details"] = details
    return json.dumps(payload, indent=2)


def workspace_context_required_error() -> str:
    return tool_error_json(
        "mcp_workspace_context_required",
        (
            "MCP Slack tools require an OAuth or workspace token with workspace_id. "
            "Authorize the MCP client through IncidentFlow OAuth and retry."
        ),
    )


# Upstream Slack/platform codes -> (granular code, top-level ErrorCode, remediation).
# The top-level code stays a canonical ErrorCode (INTEGRATION_UNAVAILABLE for
# configuration problems, as before); the granular code is in
# ``error.details.slack_error_code``.
_SLACK_ERRORS: dict[str, tuple[str, str, str]] = {
    "slack_channel_not_found": (
        "SLACK_CHANNEL_NOT_FOUND",
        "INTEGRATION_UNAVAILABLE",
        "The approved channel no longer exists for the bot (deleted, archived or "
        "converted). Update the approved alert channel in IncidentFlow Slack settings.",
    ),
    "channel_not_found": (
        "SLACK_CHANNEL_NOT_FOUND",
        "INTEGRATION_UNAVAILABLE",
        "Check the channel name; for a private channel, invite the IncidentFlow bot.",
    ),
    "slack_channel_id_invalid": (
        "SLACK_CHANNEL_ID_INVALID",
        "INVALID_ARGUMENT",
        "Pass a Slack channel id such as C0123456789 from slack_alerts_list results.",
    ),
    "slack_channel_not_in_allowlist": (
        "SLACK_CHANNEL_NOT_APPROVED",
        "PERMISSION_DENIED",
        "Use an approved alert channel, or ask a workspace admin to approve this "
        "channel in IncidentFlow Slack settings.",
    ),
    "no_enabled_alert_channel_for_workspace": (
        "SLACK_CHANNEL_NOT_APPROVED",
        "INTEGRATION_UNAVAILABLE",
        "Approve an alert channel in IncidentFlow Slack settings.",
    ),
    "slack_bot_not_in_channel": (
        "SLACK_BOT_NOT_IN_CHANNEL",
        "INTEGRATION_UNAVAILABLE",
        "Invite the IncidentFlow bot to the channel in Slack (/invite @IncidentFlow).",
    ),
    "not_in_channel": (
        "SLACK_BOT_NOT_IN_CHANNEL",
        "INTEGRATION_UNAVAILABLE",
        "Invite the IncidentFlow bot to the channel in Slack (/invite @IncidentFlow).",
    ),
    "slack_token_missing_scope": (
        "SLACK_MISSING_SCOPE",
        "INTEGRATION_UNAVAILABLE",
        "Reconnect Slack in IncidentFlow settings to grant the missing scope.",
    ),
    "missing_scope": (
        "SLACK_MISSING_SCOPE",
        "INTEGRATION_UNAVAILABLE",
        "Reconnect Slack in IncidentFlow settings to grant the missing scope.",
    ),
    "slack_reinstall_required": (
        "SLACK_MISSING_SCOPE",
        "INTEGRATION_UNAVAILABLE",
        "Reconnect Slack in IncidentFlow settings to grant the missing scope.",
    ),
    "slack_auth_expired": (
        "SLACK_AUTH_EXPIRED",
        "INTEGRATION_UNAVAILABLE",
        "Reconnect Slack in IncidentFlow settings; the bot token was revoked or expired.",
    ),
    "invalid_auth": (
        "SLACK_AUTH_EXPIRED",
        "INTEGRATION_UNAVAILABLE",
        "Reconnect Slack in IncidentFlow settings; the bot token was revoked or expired.",
    ),
    "token_revoked": (
        "SLACK_AUTH_EXPIRED",
        "INTEGRATION_UNAVAILABLE",
        "Reconnect Slack in IncidentFlow settings; the bot token was revoked or expired.",
    ),
    "slack_rate_limited": ("SLACK_RATE_LIMITED", "RATE_LIMITED", "Retry after the delay."),
    "ratelimited": ("SLACK_RATE_LIMITED", "RATE_LIMITED", "Retry after the delay."),
    "slack_not_connected_for_workspace": (
        "SLACK_NOT_CONNECTED",
        "INTEGRATION_UNAVAILABLE",
        "Connect Slack in IncidentFlow settings.",
    ),
}


def slack_error_fields(
    upstream_code: str,
    message: str,
    *,
    details: dict[str, object] | None = None,
    retry_after_seconds: int | None = None,
) -> dict[str, object]:
    """Canonical Slack tool error with a granular code and remediation in details.

    Only rate limits are retryable: a missing channel, membership, scope or
    expired authorization needs a configuration change first.
    """

    granular, code, remediation = _SLACK_ERRORS.get(
        upstream_code, ("SLACK_ERROR", "INTEGRATION_UNAVAILABLE", "")
    )
    merged: dict[str, object] = {
        "integration": "slack",
        "slack_error_code": granular,
        "upstream_code": upstream_code,
    }
    if remediation:
        merged["remediation"] = remediation
    for key, value in (details or {}).items():
        if key not in merged and "token" not in key.lower():
            merged[key] = value
    if retry_after_seconds is not None:
        merged["retry_after_seconds"] = retry_after_seconds
    return {
        "code": code,
        "message": message,
        "retryable": code == "RATE_LIMITED",
        "details": merged,
    }


def slack_tool_error(exc: PlatformSlackAPIError | SlackAPIError) -> dict[str, object]:
    """Inline tool error for a platform-api or local Slack failure."""

    if isinstance(exc, PlatformSlackAPIError):
        fields = slack_error_fields(
            exc.code,
            exc.message,
            details=exc.details,
            retry_after_seconds=exc.retry_after_seconds,
        )
    else:
        fields = slack_error_fields(
            exc.error,
            f"Slack {exc.method} failed: {exc.error}",
            details={"slack_method": exc.method},
            retry_after_seconds=exc.retry_after_seconds,
        )
    return tool_error(
        str(fields["code"]),
        str(fields["message"]),
        retryable=bool(fields["retryable"]),
        details=fields["details"],
    )


def platform_slack_error_json(exc: PlatformSlackAPIError) -> str:
    """JSON form of the Slack error (kept for callers that expect a string)."""

    fields = slack_error_fields(
        exc.code,
        exc.message,
        details=exc.details,
        retry_after_seconds=exc.retry_after_seconds,
    )
    return json.dumps({"error": exc.code, **fields}, indent=2)
