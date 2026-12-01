"""Published input constraints for tool arguments (audit: strict input schemas).

FastMCP publishes ``inputSchema`` from handler signatures. These aliases put the
registry's enums and bounds into that schema, while a ``BeforeValidator`` keeps
the lenient behaviour the handlers already had: values are lowercased and
trimmed, and documented aliases are mapped before the ``Literal`` check. A client
following the schema sends canonical values; an older client sending ``"Full"``
or ``"summarize"`` still works.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field


def _normalizer(aliases: Mapping[str, str] | None = None) -> Callable[[Any], Any]:
    table = dict(aliases or {})

    def normalize(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        key = value.strip().lower()
        return table.get(key, key)

    return normalize


_lower = BeforeValidator(_normalizer())

ExecutionMode = Annotated[Literal["auto", "sync", "async"], _lower]
ResponseMode = Annotated[Literal["compact", "full"], _lower]
KnowledgeIdType = Annotated[
    Literal["auto", "entry_id", "ui_id", "knowledge_id", "document_id", "point_id", "title"],
    _lower,
]
WorkspaceDocumentType = Annotated[
    Literal["incident", "rca", "postmortem", "runbook", "knowledge"], _lower
]
SearchableWorkspaceDocumentType = Annotated[
    Literal[
        "incident",
        "rca",
        "postmortem",
        "runbook",
        "knowledge",
        "service_context",
        "deployment_note",
    ],
    _lower,
]
# Same values as WorkspaceDocumentType (typing caches equal Literals, so one order).
UpsertDocumentType = WorkspaceDocumentType
PublicDocumentType = Annotated[
    Literal[
        "documentation",
        "integration_guide",
        "tool_reference",
        "runbook",
        "troubleshooting",
        "best_practice",
        "security_documentation",
        "faq",
        "api_reference",
    ],
    _lower,
]
IntegrationName = Annotated[
    Literal["kubernetes", "slack", "grafana", "argocd"],
    BeforeValidator(_normalizer({"k8s": "kubernetes", "argo": "argocd", "argo cd": "argocd"})),
]
KnowledgeSeverity = Annotated[
    Literal["critical", "high", "medium", "low", "info", "warning"],
    BeforeValidator(_normalizer({"warn": "warning", "crit": "critical"})),
]
SLACK_THREAD_MODE_ALIASES = {
    "summarize": "full",
    "summary": "full",
    "analysis": "full",
    "analyze": "full",
}
SlackThreadMode = Annotated[
    Literal["none", "metadata", "full"], BeforeValidator(_normalizer(SLACK_THREAD_MODE_ALIASES))
]
LogLevel = Annotated[
    Literal["trace", "debug", "info", "warn", "warning", "error", "critical", "fatal"], _lower
]
ProblemText = Annotated[str, Field(max_length=2000)]
