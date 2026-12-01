"""Strict structured contracts for FastMCP tools.

This module isolates the private FastMCP API touchpoints in one compatibility
boundary so SDK upgrades fail loudly in a focused place.

Two responsibilities:
1. Wrap every tool result in the canonical versioned response envelope
   (:mod:`incidentflow_mcp.tools.contracts`), mapping failures to canonical error
   codes and marking tool errors with ``isError=True``.
2. Register the precise inline output schema (envelope + per-tool data schema)
   with FastMCP so clients receive an exact ``outputSchema`` instead of a generic
   ``{additionalProperties: true}`` object.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from types import MethodType
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from mcp.server.fastmcp import FastMCP
from mcp.shared.exceptions import UrlElicitationRequiredError
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel

from incidentflow_mcp import integration_health
from incidentflow_mcp.auth.context import get_current_auth_context
from incidentflow_mcp.config import get_settings
from incidentflow_mcp.mcp.errors import (
    _code_for_http_status,
    is_tool_error,
    map_exception,
    tool_error_fields,
)
from incidentflow_mcp.observability.tool_events import GUARD_ERROR_SOURCE, record_tool_failure
from incidentflow_mcp.rate_limit.execution import ToolBudgetExceeded, run_within_budget
from incidentflow_mcp.tools.contracts import (
    ErrorCode,
    build_output_schema,
    error_envelope,
    generate_request_id,
    success_envelope,
)

logger = logging.getLogger(__name__)


class UnsupportedFastMCPVersionError(RuntimeError):
    """Raised when FastMCP internals no longer match the expected contract."""


def _error_result(
    tool_name: str,
    fields: dict[str, Any],
    request_id: str,
    *,
    record_failure: bool = True,
) -> CallToolResult:
    """Build an MCP CallToolResult carrying the error envelope with isError=True."""

    # `code` may arrive as an ErrorCode or as a plain string (e.g. after a JSON
    # round-trip through _with_integration_context); coerce defensively.
    raw_code = fields["code"]
    code = raw_code if isinstance(raw_code, ErrorCode) else ErrorCode(str(raw_code))
    envelope = error_envelope(
        tool_name=tool_name,
        code=code,
        message=str(fields.get("message") or ""),
        retryable=fields.get("retryable"),
        details=fields.get("details"),
        request_id=request_id,
    )
    # Surface the canonical code to structured logs / metrics (req #10): the same
    # value now lives in the response body, isError, logs and traces.
    if record_failure:
        record_tool_failure(
            error_code=code.value,
            error_type="MCPToolStructuredError",
            log_message=str(fields.get("message") or ""),
            retryable=bool(envelope["error"]["retryable"]),
        )
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(envelope, indent=2))],
        structuredContent=envelope,
        isError=True,
    )


def nested_kubernetes_failure(result: Any) -> dict[str, Any] | None:
    """Hoist agent command failures into the canonical MCP error envelope."""

    if not isinstance(result, dict) or str(result.get("status", "")).lower() not in {
        "failed",
        "error",
    }:
        return None
    raw_error = result.get("error")
    if isinstance(raw_error, dict):
        raw_code = str(raw_error.get("code") or "INTERNAL_ERROR").upper()
        # Agent policy denials are intentional authorization decisions. Keep
        # their transport-specific code in details, but expose the stable MCP
        # authorization code to callers.
        if raw_code in {"POLICY_DENIED", "NAMESPACE_DENIED", "RBAC_DENIED"}:
            raw_code = ErrorCode.PERMISSION_DENIED.value
        code = ErrorCode._value2member_map_.get(raw_code, ErrorCode.INTERNAL_ERROR)
        return {
            "code": code,
            "message": str(raw_error.get("message") or raw_error.get("detail") or raw_code),
            "retryable": None,
            "details": raw_error,
        }
    return {
        "code": ErrorCode.INTERNAL_ERROR,
        "message": str(raw_error or "Kubernetes agent command failed"),
        "retryable": False,
        "details": {"agent_status": result.get("status")},
    }


# Kubernetes tools whose handlers wrap the agent result as ``{"status", "data": {...}}``.
K8S_NESTED_DATA_TOOLS = frozenset(
    {
        "k8s_list_namespaces",
        "k8s_list_pods",
        "k8s_get_pod_logs",
        "k8s_list_events",
        "k8s_list_deployments",
        "k8s_list_services",
        "k8s_inspect_pod",
        "k8s_workload",
    }
)


def flatten_kubernetes_data(result: Any, *, keep_legacy: bool) -> Any:
    """Lift the agent's inner ``data`` object to the top level of the tool data.

    v1 returned ``data.data.namespaces``; the canonical place is now
    ``data.namespaces``. An inner key that clashes with a different outer value
    (``status``, ``error``, the pod ``status`` object of k8s_inspect_pod) keeps
    the outer value at the top level and stays under ``data``. With
    ``keep_legacy`` the whole nested object stays under ``data`` (deprecated
    v1 alias); otherwise ``data`` only carries those clashing keys.
    """

    if not isinstance(result, dict):
        return result
    inner = result.get("data")
    if not isinstance(inner, dict):
        return result
    flattened = {key: value for key, value in result.items() if key != "data"}
    clashes: dict[str, Any] = {}
    for key, value in inner.items():
        if key not in flattened:
            flattened[key] = value
        elif flattened[key] != value:
            clashes[key] = value
    if keep_legacy:
        flattened["data"] = inner
    elif clashes:
        flattened["data"] = clashes
    return flattened


_EXTENSIONS_FIELD = "extensions"
_reported_drift: set[tuple[str, str]] = set()


def quarantine_unknown_fields(tool_name: str, result: Any) -> Any:
    """Keep a strict top level when an upstream adds a field we do not know yet.

    Tools whose strict data model declares ``extensions`` pass platform-api or
    agent payloads through. The MCP SDK validates ``structuredContent`` against
    ``outputSchema`` (``additionalProperties: false``) in every environment, so
    an unknown upstream key would fail the call. Unknown keys are moved under
    ``extensions`` instead and logged once per tool and key as contract drift.
    """

    if not isinstance(result, dict):
        return result
    allowed = _strict_fields_with_extensions(tool_name)
    if allowed is None:
        return result
    unknown = [key for key in result if key not in allowed]
    if not unknown:
        return result
    cleaned = {key: value for key, value in result.items() if key in allowed}
    extensions = dict(cleaned.get(_EXTENSIONS_FIELD) or {})
    for key in unknown:
        extensions[key] = result[key]
        if (tool_name, key) not in _reported_drift:
            _reported_drift.add((tool_name, key))
            logger.warning(
                "mcp_output_contract_drift tool=%s field=%s moved_to=extensions",
                tool_name,
                key,
            )
    cleaned[_EXTENSIONS_FIELD] = extensions
    return cleaned


def _strict_fields_with_extensions(tool_name: str) -> frozenset[str] | None:
    from incidentflow_mcp.tools.output_models import TOOL_OUTPUT_MODELS

    model = TOOL_OUTPUT_MODELS.get(tool_name)
    if not isinstance(model, type) or not issubclass(model, BaseModel):
        return None
    if model.model_config.get("extra") != "forbid":
        return None
    names = {
        field.serialization_alias or field.alias or name
        for name, field in model.model_fields.items()
    }
    names.update(model.model_fields)
    if _EXTENSIONS_FIELD not in names:
        return None
    return frozenset(names)


def _nested_argocd_failure(result: Any) -> dict[str, Any] | None:
    """Hoist a platform-api Argo CD failure (``ok: false`` + ``error``) into an error."""

    if not isinstance(result, dict) or result.get("ok") is not False:
        return None
    raw_error = result.get("error")
    if not isinstance(raw_error, dict):
        return None
    status = raw_error.get("http_status")
    code = _code_for_http_status(status) if isinstance(status, int) else ErrorCode.UPSTREAM_ERROR
    message = str(raw_error.get("message") or "Argo CD request failed")
    details = raw_error.get("details")
    if status == 403 and isinstance(details, dict) and details.get("application_name"):
        # Argo CD answers 403 both for a missing application and for one the
        # token may not read, so the caller cannot tell them apart.
        message = (
            f"Argo CD application '{details['application_name']}' was not found or is not "
            "visible to the IncidentFlow Argo CD token. Check the name with "
            "argocd_list_applications."
        )
    return {
        "code": code,
        "message": message,
        "retryable": None,
        "details": {"argocd_error": raw_error, "status": result.get("status")},
    }


def _payload_warnings(result: Any) -> list[str]:
    if not isinstance(result, dict):
        return []
    warnings = result.get("warnings")
    if not isinstance(warnings, list):
        return []
    return [item for item in warnings if isinstance(item, str)]


def _payload_truncated(result: Any) -> bool:
    """Use one truncation truth for data and the canonical response metadata."""

    if not isinstance(result, dict):
        return False
    if result.get("truncated") is True:
        return True
    nested = result.get("data")
    return isinstance(nested, dict) and nested.get("truncated") is True


_INTEGRATION_BY_TOOL: dict[str, str] | None = None


def _integration_for(tool_name: str) -> str | None:
    global _INTEGRATION_BY_TOOL
    if _INTEGRATION_BY_TOOL is None:
        from incidentflow_mcp.tools.registry import get_tool_specs

        _INTEGRATION_BY_TOOL = {
            spec.name: spec.required_integration
            for spec in get_tool_specs()
            if spec.required_integration
        }
    return _INTEGRATION_BY_TOOL.get(tool_name)


def _observe_integration_health(tool_name: str, result: Any) -> None:
    """Feed the outcome of an integration-backed tool into the health store (MCP-009)."""

    integration = _integration_for(tool_name)
    if integration is None:
        return
    auth_context: Mapping[str, object] = get_current_auth_context() or {}
    workspace_id = str(auth_context.get("workspace_id") or "")
    if not workspace_id:
        return
    if not isinstance(result, CallToolResult) or not result.isError:
        integration_health.record_success(workspace_id, integration)
        return
    envelope: dict[str, Any] = (
        result.structuredContent if isinstance(result.structuredContent, dict) else {}
    )
    raw_error = envelope.get("error")
    error: dict[str, Any] = raw_error if isinstance(raw_error, dict) else {}
    code = str(error.get("code") or "")
    raw_details = error.get("details")
    details: dict[str, Any] = raw_details if isinstance(raw_details, dict) else {}
    if code not in integration_health.HEALTH_RELEVANT_CODES:
        return  # caller input or authorization problem, not integration health
    if details.get("source") == GUARD_ERROR_SOURCE:
        return  # MCP-side rate limit / concurrency / timeout guard
    health_code = str(details.get("slack_error_code") or code)
    if health_code == "INTEGRATION_UNAVAILABLE" and error.get("retryable") is True:
        health_code = "INTEGRATION_UNREACHABLE"
    integration_health.record_failure(
        workspace_id,
        integration,
        code=health_code,
        message=str(error.get("message") or ""),
        remediation=str(details.get("remediation") or "") or None,
    )


async def run_tool_with_structured_errors(
    tool: Any,
    arguments: dict[str, Any],
    context: Any | None = None,
    convert_result: bool = False,
) -> Any:
    """Run a FastMCP tool and wrap the result in the canonical response envelope."""

    result = await _run_tool_enveloped(tool, arguments, context)
    try:
        _observe_integration_health(tool.name, result)
    except Exception:  # pragma: no cover - health is best effort, never fails a call
        logger.debug("integration health observation failed", exc_info=True)
    return result


async def _run_tool_enveloped(tool: Any, arguments: dict[str, Any], context: Any | None) -> Any:

    request_id = generate_request_id()

    async def _call() -> Any:
        return await tool.fn_metadata.call_fn_with_arg_validation(
            tool.fn,
            tool.is_async,
            arguments,
            {tool.context_kwarg: context} if tool.context_kwarg is not None else None,
        )

    try:
        # Concurrency slot + deadline are held for exactly the tool execution.
        result = await run_within_budget(tool.name, _call)
    except UrlElicitationRequiredError:
        raise
    except ToolBudgetExceeded as exc:
        # Guard outcomes were already recorded as rejections by the budget.
        return _error_result(tool.name, exc.fields, request_id, record_failure=False)
    except Exception as exc:
        return _error_result(tool.name, map_exception(exc), request_id)

    # Inline tool-error signal returned by a handler (e.g. integration guard).
    if is_tool_error(result):
        return _error_result(tool.name, tool_error_fields(result), request_id)

    # Agent command failures must never be represented as a successful result.
    # Composite diagnostic tools retain their partial-evidence payloads and
    # explicitly model their own status; these tools are direct agent commands.
    if tool.name in {
        "k8s_list_namespaces",
        "k8s_list_pods",
        "k8s_get_pod_logs",
        "k8s_list_events",
        "k8s_list_deployments",
        "k8s_list_services",
    }:
        nested_failure = nested_kubernetes_failure(result)
        if nested_failure is not None:
            return _error_result(tool.name, nested_failure, request_id)

    if tool.name in K8S_NESTED_DATA_TOOLS:
        result = flatten_kubernetes_data(
            result, keep_legacy=get_settings().mcp_k8s_legacy_nested_data
        )
    result = quarantine_unknown_fields(tool.name, result)

    # Argo CD reads report upstream failures as ``ok: false`` data; they are errors.
    if tool.name.startswith("argocd_") and tool.name != "argocd_connection_health":
        argocd_failure = _nested_argocd_failure(result)
        if argocd_failure is not None:
            return _error_result(tool.name, argocd_failure, request_id)

    # Success: wrap the raw payload as `data`. Returned as a plain dict so the
    # lowlevel server validates it against the registered outputSchema.
    envelope = success_envelope(
        result,
        tool_name=tool.name,
        request_id=request_id,
        truncated=_payload_truncated(result),
        warnings=_payload_warnings(result),
    )

    # Dev/CI runtime contract enforcement (prod stays off): validate the envelope
    # against its published schema with a date-time format checker so schema drift
    # fails loud instead of shipping silently.
    validator = getattr(tool, "_if_output_validator", None)
    if validator is not None:
        errors = sorted(validator.iter_errors(envelope), key=str)
        if errors:
            return _error_result(
                tool.name,
                {
                    "code": ErrorCode.INTERNAL_ERROR,
                    "message": f"Output contract violation in {tool.name}: {errors[0].message}",
                    "retryable": False,
                    "details": {"path": list(errors[0].absolute_path), "schema_id": tool.name},
                },
                request_id,
            )
    return envelope


def harden_fastmcp_tool_contracts(mcp: FastMCP, *, strict_validation: bool = False) -> None:
    """Make FastMCP argument validation strict, wrap results, and publish output schemas.

    When ``strict_validation`` is on, each tool also gets a Draft 2020-12 validator
    (with a date-time format checker) that the wrapper runs against every success
    envelope.
    """
    tool_manager = getattr(mcp, "_tool_manager", None)
    if tool_manager is None or not hasattr(tool_manager, "list_tools"):
        raise UnsupportedFastMCPVersionError(
            "Unsupported FastMCP version: _tool_manager.list_tools is unavailable; "
            "strict MCP tool contracts need a compatibility update."
        )
    for tool in tool_manager.list_tools():
        fn_metadata = getattr(tool, "fn_metadata", None)
        arg_model = getattr(fn_metadata, "arg_model", None)
        if fn_metadata is None or arg_model is None:
            raise UnsupportedFastMCPVersionError(
                f"Unsupported FastMCP tool metadata for {getattr(tool, 'name', '<unknown>')}; "
                "strict MCP tool contracts need a compatibility update."
            )
        tool.fn_metadata.arg_model.model_config["extra"] = "forbid"
        tool.fn_metadata.arg_model.model_rebuild(force=True)
        tool.parameters = tool.fn_metadata.arg_model.model_json_schema(by_alias=True)
        # Publish the precise inline envelope+data output schema to clients (req #5).
        output_schema = build_output_schema(tool.name)
        tool.fn_metadata.output_schema = output_schema
        if strict_validation:
            object.__setattr__(
                tool,
                "_if_output_validator",
                Draft202012Validator(output_schema, format_checker=FormatChecker()),
            )
        object.__setattr__(
            tool,
            "run",
            MethodType(run_tool_with_structured_errors, tool),
        )
