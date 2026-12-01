"""Strict data schemas accept real DEV payloads without losing fields (audit item 2).

The fixture holds trimmed `data` payloads captured from dev-v1.0.80 on
2026-12-01. Each one goes through the same post-processing as a live call
(Kubernetes `data.data` flattening, unknown-field quarantine) and must validate
against the tool's strict published schema with nothing moved to `extensions`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from incidentflow_mcp.mcp.compatibility.fastmcp_contracts import (
    K8S_NESTED_DATA_TOOLS,
    flatten_kubernetes_data,
    quarantine_unknown_fields,
)
from incidentflow_mcp.tools.contracts import build_output_schema, success_envelope
from incidentflow_mcp.tools.output_models import schema_mode_for

_FIXTURE = Path(__file__).parent / "fixtures" / "live_dev_responses_2026-12-01.json"
_RESPONSES: dict[str, Any] = json.loads(_FIXTURE.read_text())["responses"]


@pytest.mark.parametrize("keep_legacy", [True, False])
@pytest.mark.parametrize("tool_name", sorted(_RESPONSES))
def test_live_payload_validates_against_strict_schema(tool_name: str, keep_legacy: bool) -> None:
    payload = _RESPONSES[tool_name]
    if tool_name in K8S_NESTED_DATA_TOOLS:
        payload = flatten_kubernetes_data(payload, keep_legacy=keep_legacy)
    payload = quarantine_unknown_fields(tool_name, payload)

    assert schema_mode_for(tool_name) == "strict"
    assert "extensions" not in payload, f"{tool_name}: unknown fields {payload.get('extensions')}"
    envelope = success_envelope(payload, tool_name=tool_name)
    validator = Draft202012Validator(build_output_schema(tool_name), format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(envelope), key=str)
    assert not errors, f"{tool_name}: {errors[0].message}"
