"""FastMCP publishes inputSchema from handler signatures, not from the registry.

This guard compares the registry's declared input constraints with the schema
FastMCP actually publishes, so a bound documented in ``registry.py`` cannot
silently be missing from what the model sees.
"""

from __future__ import annotations

from typing import Any

from incidentflow_mcp.mcp.server import create_mcp_server
from incidentflow_mcp.tools.registry import get_tool_specs

_CONSTRAINT_KEYS = ("enum", "minimum", "maximum", "minLength", "maxLength")

# Known, reviewed drift: (tool, property, constraint). Empty since every handler
# publishes its registry constraints (see incidentflow_mcp.mcp.input_types, which
# keeps case-insensitive values and documented aliases working).
KNOWN_DRIFT: set[tuple[str, str, str]] = set()


def _resolve(schema: dict[str, Any], defs: dict[str, Any]) -> dict[str, Any]:
    if "$ref" in schema:
        return _resolve(defs[schema["$ref"].split("/")[-1]], defs)
    for option in schema.get("anyOf", []):
        if option.get("type") != "null":
            return _resolve(option, defs)
    return schema


async def _drift() -> tuple[set[tuple[str, str, str]], list[str]]:
    published = {tool.name: tool.inputSchema for tool in await create_mcp_server().list_tools()}
    drift: set[tuple[str, str, str]] = set()
    structural: list[str] = []
    for spec in get_tool_specs():
        schema = published[spec.name]
        defs = schema.get("$defs", {})
        declared = spec.input_schema.get("properties", {})
        actual = schema.get("properties", {})
        if set(declared) != set(actual):
            structural.append(f"{spec.name}: properties differ {set(declared) ^ set(actual)}")
        if sorted(spec.input_schema.get("required", [])) != sorted(schema.get("required", [])):
            structural.append(f"{spec.name}: required differs")
        for name, constraints in declared.items():
            if name not in actual:
                continue
            resolved = _resolve(actual[name], defs)
            for key in _CONSTRAINT_KEYS:
                if key in constraints and constraints[key] != resolved.get(key):
                    drift.add((spec.name, name, key))
    return drift, structural


async def test_published_input_schemas_match_registry_properties() -> None:
    _, structural = await _drift()
    assert structural == []


async def test_no_new_input_constraint_drift() -> None:
    drift, _ = await _drift()
    assert drift - KNOWN_DRIFT == set(), "registry constraint missing from published schema"
    assert KNOWN_DRIFT - drift == set(), "drift fixed: remove it from KNOWN_DRIFT"


async def test_kubernetes_timeout_is_bounded_in_published_schema() -> None:
    tools = {tool.name: tool.inputSchema for tool in await create_mcp_server().list_tools()}
    bounded = [
        name
        for name, schema in tools.items()
        if "timeout_seconds" in schema.get("properties", {})
        and schema["properties"]["timeout_seconds"].get("maximum") == 60
    ]
    assert len(bounded) == 10


def test_published_enums_still_accept_case_and_documented_aliases() -> None:
    import pytest
    from pydantic import TypeAdapter, ValidationError

    from incidentflow_mcp.mcp import input_types as t

    assert TypeAdapter(t.ResponseMode).validate_python(" FULL ") == "full"
    assert TypeAdapter(t.SlackThreadMode).validate_python("Summarize") == "full"
    assert TypeAdapter(t.IntegrationName).validate_python("k8s") == "kubernetes"
    assert TypeAdapter(t.KnowledgeSeverity).validate_python("warn") == "warning"
    assert TypeAdapter(t.ResponseMode).json_schema()["enum"] == ["compact", "full"]
    with pytest.raises(ValidationError):
        TypeAdapter(t.ExecutionMode).validate_python("later")
