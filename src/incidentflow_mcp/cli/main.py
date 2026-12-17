"""
CLI entrypoint for running the IncidentFlow MCP server locally.

Usage:
    uv run incidentflow-mcp serve
    uv run incidentflow-mcp serve --host 127.0.0.1 --port 8000
    uv run incidentflow-mcp token create --name "local-dev"
    uv run incidentflow-mcp token create --name "ci" --scopes mcp:read,mcp:tools:run
    uv run incidentflow-mcp token list
    uv run incidentflow-mcp token revoke <token_id>
    uv run incidentflow-mcp tools list
    uv run incidentflow-mcp tools list --verbose
    uv run incidentflow-mcp tools list --json-output
    uv run incidentflow-mcp tools show incident_summary
    uv run incidentflow-mcp --help
"""

import json
import logging
import os
from datetime import UTC, datetime, timedelta

import click
import uvicorn

from incidentflow_mcp.config import get_settings
from incidentflow_mcp.logging_config import configure_logging
from incidentflow_mcp.version import resolve_service_version

logger = logging.getLogger(__name__)


@click.group()
def cli() -> None:
    """IncidentFlow MCP — local development server."""


# ---------------------------------------------------------------------------
# serve
# ---------------------------------------------------------------------------


@cli.command("serve")
@click.option("--host", default=None, help="Bind host (overrides HOST env var)")
@click.option("--port", default=None, type=int, help="Bind port (overrides PORT env var)")
@click.option("--reload", is_flag=True, default=False, help="Enable auto-reload (dev only)")
@click.option("--log-level", default=None, help="Log level: debug|info|warning|error")
@click.option("--log-format", default=None, help="Log format: text|json")
@click.option(
    "--library-log-level",
    default=None,
    help="Third-party logger level: debug|info|warning|error",
)
def serve(
    host: str | None,
    port: int | None,
    reload: bool,
    log_level: str | None,
    log_format: str | None,
    library_log_level: str | None,
) -> None:
    """Start the MCP HTTP server."""
    settings = get_settings()

    _host = host or settings.host
    if settings.mcp_allow_unauthenticated_local and _host not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Unauthenticated local development requires a loopback dev bind")
    _port = port or settings.port
    _level = log_level or settings.log_level
    _format = log_format or settings.log_format
    _library_level = library_log_level or settings.library_log_level

    _propagate_server_settings_to_reload_child(
        host=_host,
        port=_port,
        log_level=_level,
        log_format=_format,
        library_log_level=_library_level,
    )
    configure_logging(
        _level,
        _library_level,
        _format,
        service=settings.mcp_server_name,
        service_version=resolve_service_version(settings),
        environment=settings.runtime_environment(),
    )
    logger.info(
        "server_launching",
        extra={
            "host": _host,
            "port": _port,
        },
    )

    uvicorn.run(
        "incidentflow_mcp.app:create_app",
        host=_host,
        port=_port,
        factory=True,
        log_level=_level.lower(),
        log_config=None,
        access_log=False,
        proxy_headers=False,
        limit_concurrency=settings.http_concurrency_limit,
        timeout_keep_alive=settings.uvicorn_timeout_keep_alive_seconds,
        reload=reload,
    )


def _propagate_server_settings_to_reload_child(
    *,
    host: str,
    port: int,
    log_level: str,
    log_format: str,
    library_log_level: str,
) -> None:
    """Keep uvicorn reload child settings aligned with CLI flags."""
    os.environ["HOST"] = host
    os.environ["PORT"] = str(port)
    os.environ["LOG_LEVEL"] = log_level
    os.environ["LOG_FORMAT"] = log_format
    os.environ["LIBRARY_LOG_LEVEL"] = library_log_level


# ---------------------------------------------------------------------------
# token — PAT management commands
# ---------------------------------------------------------------------------


@cli.group("token")
def token_group() -> None:
    """Manage Personal Access Tokens."""


@token_group.command("create")
@click.option("--name", required=True, help="Human-readable name for the token")
@click.option(
    "--scopes",
    default="mcp:read,mcp:tools:run",
    show_default=True,
    help="Comma-separated list of scopes",
)
@click.option(
    "--expires-in-days",
    default=None,
    type=int,
    metavar="DAYS",
    help="Expire the token after N days (default: never)",
)
@click.option(
    "--workspace-id",
    default=None,
    metavar="UUID",
    help="Workspace UUID to bind this token to (required for Grafana/K8s tools)",
)
def token_create(
    name: str, scopes: str, expires_in_days: int | None, workspace_id: str | None
) -> None:
    """Generate a new Personal Access Token and store it in the token DB."""
    from incidentflow_mcp.auth.repository import JsonTokenRepository, TokenRecord
    from incidentflow_mcp.auth.tokens import generate_pat

    plaintext, token_id, token_hash = generate_pat()
    scope_list = [s.strip() for s in scopes.split(",") if s.strip()]
    now = datetime.now(UTC)
    expires_at = now + timedelta(days=expires_in_days) if expires_in_days else None

    record = TokenRecord(
        token_id=token_id,
        token_hash=token_hash,
        name=name,
        scopes=scope_list,
        created_at=now,
        expires_at=expires_at,
        workspace_id=workspace_id,
    )

    repo = JsonTokenRepository()
    repo.save(record)

    click.echo("\nToken created successfully!\n")
    click.echo(f"  Name:         {name}")
    click.echo(f"  Token ID:     {token_id}")
    click.echo(f"  Scopes:       {', '.join(scope_list)}")
    click.echo(f"  Workspace ID: {workspace_id or '(none — Grafana/K8s tools will not work)'}")
    if expires_at:
        click.echo(f"  Expires:      {expires_at.strftime('%Y-%m-%d %H:%M UTC')}")
    click.echo("\n  Token (shown once — store it securely):\n")
    click.echo(f"    {plaintext}\n")
    click.echo("  Set it in your environment:")
    click.echo(f"    export INCIDENTFLOW_PAT={plaintext}\n")


@token_group.command("list")
def token_list() -> None:
    """List all Personal Access Tokens."""
    from incidentflow_mcp.auth.repository import JsonTokenRepository

    repo = JsonTokenRepository()
    records = repo.list_all()

    if not records:
        click.echo("No tokens found.")
        return

    header = f"{'ID':<12}  {'NAME':<24}  {'SCOPES':<28}  {'WORKSPACE':<38}  {'CREATED':<20}  STATUS"
    click.echo(f"\n{header}")
    click.echo("-" * len(header))

    now = datetime.now(UTC)
    for r in sorted(records, key=lambda x: x.created_at):
        if r.revoked_at:
            status = "revoked"
        elif r.expires_at and r.expires_at < now:
            status = "expired"
        else:
            status = "active"
        scopes_str = ",".join(r.scopes)
        created_str = r.created_at.strftime("%Y-%m-%d %H:%M")
        workspace_str = r.workspace_id or "(none)"
        row = (
            f"{r.token_id:<12}  {r.name:<24}  {scopes_str:<28}  "
            f"{workspace_str:<38}  {created_str:<20}  {status}"
        )
        click.echo(row)

    click.echo()


@token_group.command("revoke")
@click.argument("token_id")
def token_revoke(token_id: str) -> None:
    """Revoke a Personal Access Token by TOKEN_ID."""
    from incidentflow_mcp.auth.repository import JsonTokenRepository

    repo = JsonTokenRepository()
    try:
        repo.revoke(token_id, datetime.now(UTC))
        click.echo(f"Token {token_id!r} has been revoked.")
    except KeyError as exc:
        click.echo(f"Error: token {token_id!r} not found.", err=True)
        raise SystemExit(1) from exc


# ---------------------------------------------------------------------------
# tools — MCP tool inspection
# ---------------------------------------------------------------------------


@cli.group("tools")
def tools_group() -> None:
    """Inspect registered MCP tools."""


@tools_group.command("list")
@click.option(
    "--verbose",
    is_flag=True,
    default=False,
    help="Show full input schema and annotations",
)
@click.option(
    "--json-output",
    is_flag=True,
    default=False,
    help="Print raw JSON (machine-readable)",
)
def tools_list(verbose: bool, json_output: bool) -> None:
    """List all registered MCP tools."""
    from incidentflow_mcp.tools.registry import get_tool_specs

    tools = get_tool_specs()

    if not tools:
        click.echo("No tools registered.")
        return

    if json_output:
        click.echo(
            json.dumps(
                [
                    {
                        "name": t.name,
                        "title": t.title,
                        "description": t.description,
                        "input_schema": t.input_schema,
                        "annotations": t.annotations,
                    }
                    for t in tools
                ],
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    if not verbose:
        click.echo("\nRegistered MCP tools\n")
        header = f"{'NAME':<24}  {'TITLE':<40}  DESCRIPTION"
        click.echo(header)
        click.echo("-" * 112)
        for t in tools:
            desc = t.description.strip().replace("\n", " ")
            if len(desc) > 56:
                desc = desc[:53] + "..."
            title = t.title.strip()
            if len(title) > 40:
                title = title[:37] + "..."
            click.echo(f"{t.name:<24}  {title:<40}  {desc}")
        click.echo()
        click.echo("Descriptions are truncated. Use --verbose for full details.")
        click.echo(f"{len(tools)} tool{'s' if len(tools) != 1 else ''} registered.")
        click.echo()
        return

    for t in tools:
        click.echo(f"\n{t.name}")
        click.echo(f"  Title: {t.title}")
        click.echo(f"  Description: {t.description}")

        props = t.input_schema.get("properties", {})
        required = set(t.input_schema.get("required", []))
        if props:
            click.echo("  Input schema:")
            for field_name, field_schema in props.items():
                field_type = field_schema.get("type", "any")
                req_label = "required" if field_name in required else "optional"
                desc = field_schema.get("description", "")
                suffix = f"  # {desc}" if desc else ""
                click.echo(f"    - {field_name} ({req_label}, {field_type}){suffix}")
        else:
            click.echo("  Input schema: none")

        if t.annotations:
            click.echo("  Annotations:")
            for k, v in t.annotations.items():
                click.echo(f"    - {k}: {v}")
    click.echo()


@tools_group.command("show")
@click.argument("tool_name")
def tools_show(tool_name: str) -> None:
    """Show full details for a single MCP tool by name."""
    from incidentflow_mcp.tools.registry import get_tool_specs

    specs = {t.name: t for t in get_tool_specs()}
    t = specs.get(tool_name)

    if t is None:
        available = ", ".join(specs) or "none"
        click.echo(f"Error: tool {tool_name!r} not found. Available: {available}", err=True)
        raise SystemExit(1)

    click.echo(f"\n{t.name}")
    click.echo(f"  Title: {t.title}")
    click.echo(f"  Description: {t.description}")

    props = t.input_schema.get("properties", {})
    required = set(t.input_schema.get("required", []))
    if props:
        click.echo("  Input schema:")
        for field_name, field_schema in props.items():
            field_type = field_schema.get("type", "any")
            req_label = "required" if field_name in required else "optional"
            desc = field_schema.get("description", "")
            suffix = f"  # {desc}" if desc else ""
            click.echo(f"    - {field_name} ({req_label}, {field_type}){suffix}")
    else:
        click.echo("  Input schema: none")

    if t.annotations:
        click.echo("  Annotations:")
        for k, v in t.annotations.items():
            click.echo(f"    - {k}: {v}")
    click.echo()
