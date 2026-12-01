"""Rate-limit policy models and resolvers.

Identity resolution and policy resolution are intentionally separate.
The default resolver here is OSS-friendly and generic: only
unauthenticated vs authenticated defaults.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from incidentflow_mcp.config import Settings
from incidentflow_mcp.config.limits import BucketScope
from incidentflow_mcp.rate_limit.identity import ResolvedIdentity
from incidentflow_mcp.tools.registry import get_tool_specs


@dataclass(frozen=True)
class RateLimitPolicy:
    name: str
    bucket_scope: BucketScope
    transport_limit_per_min: int
    tool_limit_per_min: int
    expensive_tool_limit_per_min: int
    concurrency_limit: int
    timeout_seconds: int
    concurrency_queue_timeout_seconds: float = 0.0
    concurrency_max_queued: int = 0


class PolicyResolver(Protocol):
    """Resolve policy and timeouts from identity metadata."""

    def resolve(self, identity: ResolvedIdentity) -> RateLimitPolicy: ...

    def resolve_tool_timeout_seconds(
        self,
        *,
        identity: ResolvedIdentity,
        tool_name: str,
        policy: RateLimitPolicy,
    ) -> int: ...

    def is_expensive_tool(self, tool_name: str, arguments: dict[str, Any]) -> bool: ...


class DefaultPolicyResolver:
    """
    Generic policy resolver for the OSS/core server.

    No product-tier semantics are hardcoded here. The default behavior uses
    two neutral policy profiles:
    - default_unauthenticated
    - default_authenticated

    Platform-specific behavior can be introduced later via a replacement
    resolver that implements the PolicyResolver interface.
    """

    def __init__(self, settings: Settings) -> None:
        self._expensive_tools = (
            None if settings.expensive_tools is None else settings.expensive_tools_set()
        )
        self._specs = {spec.name: spec for spec in get_tool_specs()}
        self._tool_timeout_overrides = settings.tool_timeout_overrides_map()

        self._unauthenticated_policy = RateLimitPolicy(
            name="default_unauthenticated",
            bucket_scope=settings.rate_limit_unauthenticated_bucket_scope,
            transport_limit_per_min=settings.rate_limit_unauth_per_min,
            tool_limit_per_min=settings.tool_limit_authenticated_per_min,
            expensive_tool_limit_per_min=settings.expensive_tool_limit_per_min,
            concurrency_limit=settings.tool_concurrency_authenticated,
            timeout_seconds=settings.tool_timeout_seconds,
            concurrency_queue_timeout_seconds=settings.tool_concurrency_queue_timeout_seconds,
            concurrency_max_queued=settings.tool_concurrency_max_queued,
        )
        self._authenticated_policy = RateLimitPolicy(
            name="default_authenticated",
            bucket_scope=settings.rate_limit_authenticated_bucket_scope,
            transport_limit_per_min=settings.rate_limit_authenticated_per_min,
            tool_limit_per_min=settings.tool_limit_authenticated_per_min,
            expensive_tool_limit_per_min=settings.expensive_tool_limit_per_min,
            concurrency_limit=settings.tool_concurrency_authenticated,
            timeout_seconds=settings.tool_timeout_seconds,
            concurrency_queue_timeout_seconds=settings.tool_concurrency_queue_timeout_seconds,
            concurrency_max_queued=settings.tool_concurrency_max_queued,
        )

    def resolve(self, identity: ResolvedIdentity) -> RateLimitPolicy:
        if identity.authenticated:
            return self._authenticated_policy
        return self._unauthenticated_policy

    def resolve_tool_timeout_seconds(
        self,
        *,
        identity: ResolvedIdentity,
        tool_name: str,
        policy: RateLimitPolicy,
    ) -> int:
        del identity
        override = self._tool_timeout_overrides.get(tool_name.strip())
        if override is not None:
            return override
        return policy.timeout_seconds

    def is_expensive_tool(self, tool_name: str, arguments: dict[str, Any]) -> bool:
        if self._expensive_tools is not None:
            return tool_name in self._expensive_tools
        spec = self._specs.get(tool_name)
        return bool(
            spec and (spec.expensive or (spec.expensive_if and spec.expensive_if(arguments)))
        )
