"""Config validation, migration aliases, and startup boundaries."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from incidentflow_mcp.config import Settings
from incidentflow_mcp.rate_limit.policy import DefaultPolicyResolver


@pytest.mark.parametrize(
    ("alias", "expected"),
    [("test", "dev"), (" LOCAL ", "dev"), ("stg", "staging"), ("PROD", "production")],
)
def test_environment_aliases(alias, expected) -> None:
    assert Settings(_env_file=None, environment=alias).runtime_environment() == expected


def test_runtime_takes_precedence_over_environment_and_build(monkeypatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("INCIDENTFLOW_ENV", "prod")
    monkeypatch.setenv("MCP_BUILD_ENVIRONMENT", "dev")
    settings = Settings(_env_file=None, platform_api_base_url="http://platform.test")
    assert settings.runtime_environment() == "production"
    assert settings.resolved_environment() == "production"
    assert settings.async_tools_enabled()
    assert settings.build_environment() == "dev"
    assert settings.build_environment_mismatch()
    settings.validate_startup()


def test_platform_alias_and_constructor_precedence(monkeypatch) -> None:
    monkeypatch.setenv("INCIDENTFLOW_API_BASE_URL", "http://legacy.test")
    assert Settings(_env_file=None).platform_api_base_url == "http://legacy.test"
    monkeypatch.setenv("PLATFORM_API_BASE_URL", "http://primary.test")
    assert Settings(_env_file=None).platform_api_base_url == "http://primary.test"
    settings = Settings(_env_file=None, platform_api_base_url="http://explicit.test")
    assert settings.platform_api_base_url == "http://explicit.test"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"environment": "prodution"},
        {"incidentflow_env": "qa"},
        {"mcp_build_environment": "unknown"},
        {"auth_mode": "unsupported"},
        {"port": 70000},
        {"tool_concurrency_authenticated": 0},
        {"tool_concurrency_max_queued": -1},
        {"tool_concurrency_queue_timeout_seconds": -1},
        {"tool_timeout_seconds": 0},
        {"platform_api_timeout_seconds": float("inf")},
        {"rate_limit_authenticated_per_min": 0},
        {"expensive_tool_limit_per_min": -1},
        {"rate_limit_authenticated_bucket_scope": "per-user"},
        {"rate_limit_unauthenticated_bucket_scope": "per-workspace"},
        {"expensive_tools": "incident_graph_build"},
        {"expensive_tools": "k8s_workload,k8s_workload"},
        {"tool_timeout_overrides": "incident_summary=4,incident_summary=5"},
        {"tool_timeout_overrides": "incident_summary:4"},
        {"tool_timeout_overrides": "incident_summary=0"},
        {"tool_timeout_overrides": "other_tool=5"},
        {"tool_timeout_overrides": "incident_summary=5,"},
        {"metrics_trusted_cidrs": "10.0.0.0/99"},
        {"metrics_trusted_cidrs": "0.0.0.0/0"},
        {"metrics_trusted_proxy_cidrs": "10.0.0.3/8"},
        {"redis_url": "https://redis.test"},
        {"platform_api_base_url": "https://no-port.test:abc"},
        {"platform_api_token_exchange_path": "//external.test"},
        {"platform_api_token_exchange_scope": "incidents:write"},
        {"platform_api_token_exchange_scope": "incidents:read incidents:read"},
    ],
)
def test_invalid_configuration_is_rejected(kwargs) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **kwargs)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"environment": "prod"}, "Auth must be configured"),
        ({"environment": "prod", "incidentflow_pat": "test-key"}, "local-development master"),
        ({"environment": "prod", "mcp_default_workspace_id": "workspace"}, "only in dev"),
        ({"environment": "prod", "shared_dev_kubernetes_enabled": True}, "only in dev"),
        ({"mcp_allow_unauthenticated_local": True, "host": "0.0.0.0"}, "loopback dev bind"),
        (
            {"auth_mode": "oauth", "platform_api_base_url": "http://platform.test"},
            "requires an OAuth",
        ),
        (
            {
                "auth_mode": "pat",
                "oauth_expected_issuer": "https://mcp.test",
                "oauth_jwks_url": "https://mcp.test/jwks",
            },
            "cannot enable OAuth",
        ),
        ({"mcp_platform_token_exchange_enabled": True}, "dedicated credential"),
        ({"shared_dev_kubernetes_enabled": True}, "requires an agent ID"),
        ({"oauth_expected_issuer": "https://mcp.test"}, "must be configured together"),
    ],
)
def test_incompatible_runtime_configuration_fails_startup(kwargs, message) -> None:
    with pytest.raises((ValueError, RuntimeError), match=message):
        Settings(_env_file=None, **kwargs).validate_startup()


def test_local_unauthenticated_opt_in_is_explicit() -> None:
    with pytest.raises(RuntimeError, match="explicitly opt in"):
        Settings(_env_file=None, host="127.0.0.1").validate_startup()
    Settings(
        _env_file=None, host="127.0.0.1", mcp_allow_unauthenticated_local=True
    ).validate_startup()


def test_mode_precedence_and_legacy_alias(monkeypatch) -> None:
    monkeypatch.setenv("MCP_STRICT_OUTPUT_VALIDATION", "false")
    assert Settings(_env_file=None).output_validation_mode() == "off"
    monkeypatch.setenv("MCP_OUTPUT_VALIDATION_MODE", "observe")
    assert Settings(_env_file=None).output_validation_mode() == "observe"
    monkeypatch.setenv("MCP_OUTPUT_VALIDATION_MODE", "enforce")
    assert Settings(_env_file=None).output_validation_mode() == "enforce"


def test_cost_metadata_and_operator_override() -> None:
    policy = DefaultPolicyResolver(Settings(_env_file=None))
    assert policy.is_expensive_tool("analyze_dashboard_health", {})
    assert policy.is_expensive_tool("k8s_workload", {})
    assert not policy.is_expensive_tool("k8s_workload", {"detail": "rollout"})
    assert not policy.is_expensive_tool("grafana_metrics_query", {"time": "now"})
    assert policy.is_expensive_tool(
        "grafana_metrics_query", {"start": "now-1h", "end": "now", "step": "1m"}
    )
    override = DefaultPolicyResolver(Settings(_env_file=None, expensive_tools="incident_summary"))
    assert override.is_expensive_tool("incident_summary", {})
    assert not override.is_expensive_tool("analyze_dashboard_health", {})


def test_secret_is_not_rendered_in_configuration_error() -> None:
    configured = "fixture-secret-value"
    with pytest.raises(ValidationError) as failure:
        Settings(_env_file=None, redis_url=f"redis://:{configured}@host:invalid")
    assert configured not in str(failure.value)


def test_workspace_identity_cannot_fall_back_for_a_customer() -> None:
    from incidentflow_mcp.auth.context import clear_current_auth_context, set_current_auth_context
    from incidentflow_mcp.auth.principal import require_principal
    from incidentflow_mcp.mcp.services.async_jobs import resolve_job_workspace_id

    settings = Settings(_env_file=None, mcp_default_workspace_id="dev-workspace")
    auth = {"authenticated": True, "auth_method": "oauth", "client_id": "customer"}
    with pytest.raises(ValueError, match="workspace context"):
        require_principal(auth, settings=settings)
    set_current_auth_context(auth)
    try:
        with pytest.raises(ValueError, match="workspace context"):
            resolve_job_workspace_id("another-workspace", default_workspace_id="dev-workspace")
    finally:
        clear_current_auth_context()


@pytest.mark.parametrize(
    ("mode", "expected_status", "telemetry"),
    [("off", "success", False), ("observe", "success", True), ("enforce", "error", True)],
)
async def test_validation_modes_never_log_the_invalid_value(
    mode, expected_status, telemetry, caplog
):
    from mcp.server.fastmcp import FastMCP
    from mcp.types import CallToolResult

    from incidentflow_mcp.mcp.compatibility.fastmcp_contracts import harden_fastmcp_tool_contracts
    from incidentflow_mcp.observability.metrics import mcp_output_schema_violations_total

    mcp = FastMCP("config-test")
    secret = "sensitive-upstream-content"

    @mcp.tool(name="k8s_overview")
    async def probe() -> dict:
        return {"checked_at": "token=" + secret}

    harden_fastmcp_tool_contracts(mcp, output_validation_mode=mode)
    counter = mcp_output_schema_violations_total.labels(tool="k8s_overview", mode=mode)
    before = counter._value.get()
    result = await mcp._tool_manager.call_tool("k8s_overview", {})
    if isinstance(result, CallToolResult):
        assert secret not in str(result.structuredContent)
        result = result.structuredContent
    assert secret not in str(result)
    assert result["status"] == expected_status
    assert counter._value.get() - before == int(telemetry)
    assert ("mcp_output_schema_violation" in caplog.text) is telemetry
    assert secret not in caplog.text
