"""MCP-009: integration health is observed from real tool outcomes, not just configuration."""

from __future__ import annotations

import time
from typing import Any

import pytest

from incidentflow_mcp import integration_health
from incidentflow_mcp.auth.context import clear_current_auth_context, set_current_auth_context
from incidentflow_mcp.auth.principal import require_principal
from incidentflow_mcp.config import Settings
from incidentflow_mcp.integrations import IntegrationStatus, IntegrationStatusService
from incidentflow_mcp.mcp.compatibility.fastmcp_contracts import (
    _error_result,
    _observe_integration_health,
)
from incidentflow_mcp.mcp.errors import tool_error_fields
from incidentflow_mcp.mcp.registration.meta import _incidentflow_integrations_status_payload
from incidentflow_mcp.mcp.services.slack_access import slack_tool_error
from incidentflow_mcp.platform_api.slack_client import PlatformSlackAPIError

_WS = "ws_health"


@pytest.fixture(autouse=True)
def _clean_health():
    integration_health.clear()
    set_current_auth_context(
        {
            "authenticated": True,
            "auth_method": "oauth",
            "bearer_token": "token",
            "workspace_id": _WS,
            "user_id": "user_1",
        }
    )
    yield
    clear_current_auth_context()
    integration_health.clear()


def _slack_failure(code: str) -> Any:
    fields = tool_error_fields(slack_tool_error(PlatformSlackAPIError(code, "Slack failed")))
    return _error_result("slack_alerts_list", fields, "req_test")


def test_unobserved_configured_integration_is_unknown() -> None:
    health = integration_health.health_for(_WS, "slack", configured=True)
    assert health["state"] == "unknown"
    assert health["check_age_seconds"] is None
    assert health["cached"] is True


def test_not_configured_is_unavailable() -> None:
    health = integration_health.health_for(_WS, "slack", configured=False)
    assert health["state"] == "unavailable"
    assert health["failure_reason"] == "not_configured"


def test_inaccessible_slack_channel_is_not_healthy() -> None:
    _observe_integration_health("slack_alerts_list", _slack_failure("slack_channel_not_found"))

    health = integration_health.health_for(_WS, "slack", configured=True)
    assert health["state"] == "unavailable"
    assert health["failure_reason"] == "SLACK_CHANNEL_NOT_FOUND"
    assert "approved alert channel" in health["remediation"]
    assert health["authenticated"] is True


def test_expired_credentials_are_distinguished_from_connectivity() -> None:
    _observe_integration_health("slack_alerts_list", _slack_failure("slack_auth_expired"))
    expired = integration_health.health_for(_WS, "slack", configured=True)
    assert expired["state"] == "unavailable"
    assert expired["authenticated"] is False

    integration_health.clear()
    fields = {
        "code": "INTEGRATION_UNAVAILABLE",
        "message": "Upstream integration is unavailable",
        "retryable": True,
        "details": {"dependency_error": "ConnectError"},
    }
    _observe_integration_health("grafana_list_dashboards", _error_result("x", fields, "r"))
    unreachable = integration_health.health_for(_WS, "grafana", configured=True)
    assert unreachable["state"] == "degraded"
    assert unreachable["failure_reason"] == "INTEGRATION_UNREACHABLE"


def test_success_after_failure_recovers_to_healthy() -> None:
    _observe_integration_health("slack_alerts_list", _slack_failure("slack_bot_not_in_channel"))
    time.sleep(0.01)
    _observe_integration_health("slack_alerts_list", {"status": "success", "data": {}})

    health = integration_health.health_for(_WS, "slack", configured=True)
    assert health["state"] == "healthy"
    assert health["last_success_at"] is not None


def test_caller_errors_and_guard_rejections_do_not_change_health() -> None:
    for fields in (
        {"code": "INVALID_ARGUMENT", "message": "bad", "retryable": False, "details": None},
        {"code": "PERMISSION_DENIED", "message": "no", "retryable": False, "details": None},
        {
            "code": "TIMEOUT",
            "message": "deadline",
            "retryable": True,
            "details": {"source": "mcp_guard", "reason": "timeout"},
        },
    ):
        _observe_integration_health("slack_alerts_list", _error_result("x", fields, "r"))

    assert integration_health.health_for(_WS, "slack", configured=True)["state"] == "unknown"


def test_stale_observation_is_reported_as_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    _observe_integration_health("slack_alerts_list", {"status": "success"})
    later = time.time() + integration_health.HEALTH_FRESHNESS_SECONDS + 5
    monkeypatch.setattr(integration_health.time, "time", lambda: later)

    health = integration_health.health_for(_WS, "slack", configured=True)
    assert health["state"] == "unknown"
    assert health["stale"] is True


def test_workspaces_do_not_share_health() -> None:
    _observe_integration_health("slack_alerts_list", _slack_failure("slack_channel_not_found"))
    assert integration_health.health_for("other_ws", "slack", configured=True)["state"] == (
        "unknown"
    )


async def test_integrations_status_reports_health_next_to_connected_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(_env_file=None, platform_api_base_url=None, environment="test")
    statuses = {
        name: IntegrationStatus(
            type=name, status="connected", source="workspace", display_name=name.title()
        )
        for name in ("kubernetes", "grafana", "slack", "argocd")
    }

    async def fake_statuses(self, principal) -> dict[str, IntegrationStatus]:
        return dict(statuses)

    monkeypatch.setattr(IntegrationStatusService, "get_statuses", fake_statuses)
    _observe_integration_health("slack_alerts_list", _slack_failure("slack_channel_not_found"))

    from incidentflow_mcp.auth.context import get_current_auth_context

    principal = require_principal(get_current_auth_context(), settings=settings)
    payload = await _incidentflow_integrations_status_payload(
        settings=settings, principal=principal
    )

    slack = payload["slack"]
    assert slack["status"] == "connected"  # unchanged meaning: configured
    assert slack["health"]["state"] == "unavailable"
    assert slack["health"]["failure_reason"] == "SLACK_CHANNEL_NOT_FOUND"
    assert payload["grafana"]["health"]["state"] == "unknown"
    assert "token" not in str(slack).lower()


def test_argocd_count_semantics_and_freshness_are_explicit() -> None:
    """MCP-011: the cached app count is labelled and timestamped, not confused with a live total."""
    service = IntegrationStatusService(Settings(_env_file=None, environment="test"))
    status = service._integration_status_from_payload(
        "argocd",
        {
            "connected": True,
            "application_count": 37,
            "last_successful_check_at": "2026-11-29T08:00:00Z",
        },
        display_name="Argo CD",
        not_connected_message="x",
        resource_count=lambda item: item.get("application_count"),
        resource_count_kind="applications_visible_at_last_check",
        count_updated_at=lambda item: item.get("last_successful_check_at"),
    )

    public = status.public_dict()
    assert public["resourceCount"] == 37
    assert public["resourceCountKind"] == "applications_visible_at_last_check"
    assert public["countIsCached"] is True
    assert public["countUpdatedAt"] == "2026-11-29T08:00:00Z"
