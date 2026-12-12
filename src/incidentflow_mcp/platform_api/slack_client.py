from __future__ import annotations

import logging
import time
from typing import Any, ClassVar

import httpx

from incidentflow_mcp.config import Settings
from incidentflow_mcp.observability.tracing import inject_trace_headers
from incidentflow_mcp.platform_api.http import shared_ssl_context
from incidentflow_mcp.slack.slack_client import SlackThreadFetchResult, normalize_channel_name

logger = logging.getLogger(__name__)

# A message's permalink never changes, and Slack needs one request per message.
_PERMALINK_CACHE_TTL_SECONDS = 3600.0
_PERMALINK_CACHE_MAX_ENTRIES = 4096


class PlatformSlackAPIError(RuntimeError):
    """Structured platform-api Slack error exposed to MCP tool callers."""

    def __init__(
        self,
        code: str,
        message: str | None = None,
        *,
        details: dict[str, Any] | None = None,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.message = message or code
        self.details = details or {}
        self.retry_after_seconds = retry_after_seconds


class PlatformSlackClient:
    """Slack read client backed by platform-api allowed-channel endpoints."""

    _permalink_cache: ClassVar[dict[tuple[str, str, str, str], tuple[float, str]]] = {}

    def __init__(self, settings: Settings, *, workspace_id: str) -> None:
        if not settings.platform_api_base_url:
            raise ValueError("PLATFORM_API_BASE_URL is required for Slack platform mode")
        token = settings.platform_api_internal_api_key
        if token is None:
            raise ValueError("PLATFORM_API_INTERNAL_TOKEN is required for Slack platform mode")
        self._base_url = settings.platform_api_base_url.rstrip("/")
        self._timeout = settings.platform_api_timeout_seconds
        self._workspace_id = workspace_id
        self._headers = {
            "X-Internal-Api-Key": token.get_secret_value(),
            "X-MCP-Client-Id": "incidentflow-mcp",
        }

    @classmethod
    def clear_cache(cls) -> None:
        cls._permalink_cache.clear()

    def _raise_for_platform_error(self, response: httpx.Response) -> None:
        if not response.is_error:
            return
        try:
            payload = response.json()
        except ValueError:
            response.raise_for_status()
        if isinstance(payload, dict):
            code = payload.get("code")
            if isinstance(code, str) and code:
                message = payload.get("message")
                details = payload.get("details")
                retry_after = response.headers.get("Retry-After")
                raise PlatformSlackAPIError(
                    code,
                    str(message) if message is not None else None,
                    details=details if isinstance(details, dict) else None,
                    retry_after_seconds=(
                        int(retry_after) if retry_after and retry_after.isdigit() else None
                    ),
                )
        response.raise_for_status()

    def _outbound_headers(self) -> dict[str, str]:
        headers = dict(self._headers)
        inject_trace_headers(headers)
        return headers

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self._timeout, verify=shared_ssl_context()) as client:
            response = await client.get(
                f"{self._base_url}{path}",
                params=params,
                headers=self._outbound_headers(),
            )
        self._raise_for_platform_error(response)
        return response.json()

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self._timeout, verify=shared_ssl_context()) as client:
            response = await client.post(
                f"{self._base_url}{path}",
                json=payload,
                headers=self._outbound_headers(),
            )
        self._raise_for_platform_error(response)
        return response.json()

    async def allowed_channels(self, *, purpose: str | None = None) -> list[dict[str, Any]]:
        params = {"workspace_id": self._workspace_id}
        if purpose:
            params["purpose"] = purpose
        payload = await self._get(
            "/internal/integrations/slack/allowed-channels",
            params,
        )
        return list(payload.get("channels", []) or [])

    async def _alert_channels(self) -> list[dict[str, Any]]:
        channels = [
            item for item in await self.allowed_channels(purpose="alerts") if item.get("id")
        ]
        if not channels:
            raise PlatformSlackAPIError(
                "no_enabled_alert_channel_for_workspace",
                "No Slack alert channel is approved for this workspace.",
            )
        return channels

    async def approved_alert_channels(self) -> list[tuple[str, str | None]]:
        """Every enabled alert channel of the workspace as ``(id, name)``."""

        return [
            (str(item["id"]), str(item.get("name") or "") or None)
            for item in await self._alert_channels()
        ]

    async def resolve_channel(self, channel: str) -> tuple[str, str | None]:
        normalized = normalize_channel_name(channel)
        channels = await self._alert_channels()
        for item in channels:
            channel_id = str(item.get("id") or "")
            name = str(item.get("name") or "")
            if normalized in {channel_id, name}:
                return channel_id, name
        raise PlatformSlackAPIError(
            "slack_channel_not_in_allowlist",
            f"Slack channel '{channel[:80]}' is not approved for IncidentFlow MCP reads.",
            details={
                "requested_channel": channel[:80],
                "approved_channels": [
                    str(item.get("name") or item.get("id") or "") for item in channels[:20]
                ],
            },
        )

    async def conversation_history(self, *, channel_id: str, limit: int) -> list[dict[str, Any]]:
        payload = await self._post(
            "/internal/integrations/slack/conversations-history",
            {"workspace_id": self._workspace_id, "channel_id": channel_id, "limit": limit},
        )
        return list(payload.get("messages", []) or [])

    async def permalink(self, *, channel_id: str, message_ts: str) -> str | None:
        """Permalink of one message, cached after the first successful lookup.

        Only the link is cached. The message itself is always read through
        platform-api, which checks that the channel is still approved.
        """
        key = (self._base_url, self._workspace_id, channel_id, message_ts)
        cached = self._permalink_cache.get(key)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]
        payload = await self._post(
            "/internal/integrations/slack/permalink",
            {
                "workspace_id": self._workspace_id,
                "channel_id": channel_id,
                "message_ts": message_ts,
            },
        )
        permalink = payload.get("permalink")
        if not permalink:
            return None
        if len(self._permalink_cache) >= _PERMALINK_CACHE_MAX_ENTRIES:
            self._permalink_cache.clear()
        self._permalink_cache[key] = (
            time.monotonic() + _PERMALINK_CACHE_TTL_SECONDS,
            str(permalink),
        )
        return str(permalink)

    async def resolve_user(self, user_id: str) -> str | None:
        _ = user_id
        return None

    async def thread_replies(
        self,
        *,
        channel_id: str,
        thread_ts: str,
        max_replies: int,
        include_root: bool = False,
    ) -> SlackThreadFetchResult:
        payload = await self._post(
            "/internal/integrations/slack/conversations-replies",
            {
                "workspace_id": self._workspace_id,
                "channel_id": channel_id,
                "thread_ts": thread_ts,
                "limit": max_replies + 1,
            },
        )
        messages = list(payload.get("messages", []) or [])
        root: dict[str, Any] | None = None
        replies: list[dict[str, Any]] = []
        for message in messages:
            if str(message.get("ts") or "") == thread_ts and root is None:
                root = message
                if include_root:
                    replies.append(message)
                continue
            replies.append(message)
        return SlackThreadFetchResult(
            root=root,
            replies=replies[:max_replies],
            messages=messages,
        )
