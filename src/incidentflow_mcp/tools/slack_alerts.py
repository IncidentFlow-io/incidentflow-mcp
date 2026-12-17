from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from incidentflow_mcp.platform_api.slack_client import PlatformSlackAPIError, PlatformSlackClient
from incidentflow_mcp.slack.slack_client import SlackClient, SlackThreadFetchResult
from incidentflow_mcp.slack.thread_analyzer import (
    ThreadAggregateAnalysis,
    ThreadReplyAnalysis,
    analyze_replies,
    analyze_reply,
    extract_commands,
    summarize_thread_for_sre,
)

logger = logging.getLogger(__name__)

ThreadMode = Literal["none", "metadata", "full"]

# Slack has no bulk permalink method: one request per message.
_PERMALINK_CONCURRENCY = 8
_CHANNEL_CONCURRENCY = 4
_THREAD_CONCURRENCY = 4

_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def _redact_ips(text: str) -> str:
    """Mask IPv4 addresses so compact responses do not leak pod/node IPs."""
    return _IPV4_RE.sub("[redacted-ip]", text)


class SlackAlertContext(BaseModel):
    channel_id: str
    channel_name: str | None = None
    message_ts: str
    thread_ts: str
    permalink: str | None = None
    thread_permalink: str | None = None


class SlackThreadContext(BaseModel):
    reply_count: int = 0
    last_reply_ts: str | None = None
    participants: list[str] = Field(default_factory=list)
    replies: list[ThreadReplyAnalysis] = Field(default_factory=list)
    analysis: ThreadAggregateAnalysis | None = None
    warning: str | None = None


class SlackAlertMessage(BaseModel):
    alert_id: str | None = None
    name: str | None = None
    display_name: str | None = None
    alertmanager_url: str | None = None
    fired_at: str | None = None
    ts: str
    datetime_utc: str | None = None
    channel_id: str
    channel_name: str | None = None
    permalink: str | None = None
    status: str | None = None
    alert_count: int | None = None
    alert_name: str | None = None
    service: str | None = None
    cluster: str | None = None
    namespace: str | None = None
    pod: str | None = None
    severity: str | None = None
    fingerprint: str | None = None
    first_seen: str | None = None
    last_seen: str | None = None
    # Alert lifetime as reported by the sender (Alertmanager StartsAt/EndsAt), in
    # ISO 8601 UTC. first_seen/last_seen are Slack message times; these are when
    # the condition itself started and ended.
    started_at: str | None = None
    ended_at: str | None = None
    occurrences: int = 1
    deduplicated: bool = False
    monitoring_job: str | None = None
    workload: str | None = None
    business_service: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    summary: str
    raw_text: str | None = None
    # Instance address used for identity only; never serialized (it is an IP:port).
    instance_hash: str | None = Field(default=None, exclude=True)
    # Commands (kubectl/helm/curl/...) extracted from the message regardless of
    # raw_text inclusion, so raw mode adds evidence without removing next steps.
    extracted_commands: list[str] = Field(default_factory=list)
    slack: SlackAlertContext | None = None
    thread: SlackThreadContext | None = None


class SlackChannelRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel_id: str
    channel_name: str | None = None


class SlackAlertsOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # First channel read; ``channels`` lists every channel read when the caller
    # did not name one and several alert channels are approved.
    channel_id: str
    channel_name: str | None = None
    channels: list[SlackChannelRef] = Field(default_factory=list)
    requested_limit: int
    returned: int
    parsed: int = 0
    deduplicated: bool = True
    alerts: list[SlackAlertMessage] = Field(default_factory=list)


class SlackAlertThreadOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root_alert: SlackAlertMessage | None = None
    thread: SlackThreadContext
    analysis: ThreadAggregateAnalysis


def _message_text(message: dict[str, Any]) -> str:
    parts: list[str] = []
    text = str(message.get("text") or "").strip()
    if text:
        parts.append(text)

    for attachment in message.get("attachments", []) or []:
        title = str(attachment.get("title") or "").strip()
        fallback = str(attachment.get("fallback") or "").strip()
        body = str(attachment.get("text") or "").strip()
        if title:
            parts.append(title)
        if body:
            parts.append(body)
        if fallback and fallback not in parts:
            parts.append(fallback)
        for field in attachment.get("fields", []) or []:
            field_title = str(field.get("title") or "").strip()
            field_value = str(field.get("value") or "").strip()
            if field_title or field_value:
                parts.append(f"{field_title}: {field_value}".strip(": "))

    for block in message.get("blocks", []) or []:
        if not isinstance(block, dict):
            continue
        text_obj = block.get("text")
        if isinstance(text_obj, dict) and text_obj.get("text"):
            parts.append(str(text_obj["text"]))
        for field in block.get("fields", []) or []:
            if isinstance(field, dict) and field.get("text"):
                parts.append(str(field["text"]))

    return "\n".join(part for part in parts if part).strip()


def _first_match(patterns: list[str], text: str) -> str | None:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE | re.MULTILINE)
        if match:
            return match.group(1).strip()
    return None


def _clean_field(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = re.sub(r"^[\s*•`_-]+", "", value.strip())
    cleaned = re.sub(r"[\s*`]+$", "", cleaned)
    return cleaned or None


def _field_value(value: str | None) -> str | None:
    """One label value from a ``Key: value`` match.

    Inline templates put several fields on one line, each value in backticks:
    ``workload: `details-v1` · severity: `warning```. Keep only this field's value.
    """

    cleaned = _clean_field(value)
    if cleaned is None:
        return None
    cleaned = re.split(r"`|\s+·\s*|\s+\|\s+|,\s+", cleaned, maxsplit=1)[0]
    return _clean_field(cleaned)


def _labelled_value(text: str, *keys: str) -> str | None:
    """Value of the first ``key: value`` field found, in any common Slack markup.

    Matches ``Cluster: x``, ``*Cluster:* `x```, ``• cluster: x`` and inline
    ``... · pod: `x` · ...`` forms. Keys are tried in order.
    """

    for key in keys:
        match = re.search(
            # The left boundary excludes "_" so "kube_namespace:" is not "namespace:".
            rf"(?:^|[\s·|(*•]){re.escape(key)}\*?:\*?[ \t]*([^\n]+)",
            text,
            flags=re.IGNORECASE | re.MULTILINE,
        )
        value = _field_value(match.group(1)) if match else None
        if value:
            return value
    return None


_SUMMARY_SKIP_RE = re.compile(
    r"^(?:"
    r"\[?(?:FIRING|RESOLVED|PENDING)\b"  # Alertmanager title
    r"|\*[^*\n]+\*"  # bold alert name / field label
    r"|[A-Za-z][\w ]{0,30}\*?:\*?\s"  # "Key: value" field
    r"|<https?://"  # bare link
    r")",
    re.IGNORECASE,
)


def _fallback_summary(text: str) -> str:
    """First line that reads as a description rather than a header or a field."""

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    for line in lines[1:]:
        if not _SUMMARY_SKIP_RE.match(line):
            return line[:300]
    return lines[0][:300]


# Severity values seen in Alertmanager/Grafana labels. "warning" is the
# Prometheus convention and is kept as is, not mapped to another level.
_KNOWN_SEVERITIES = ("critical", "high", "error", "warning", "medium", "low", "info")
_SEVERITY_ALIASES = {"warn": "warning", "crit": "critical", "page": "critical"}
_STATUS_HEADER_RE = re.compile(r"\b(FIRING|RESOLVED|PENDING)\b", re.IGNORECASE)
# A status word that opens the message, after an optional emoji or bullet:
# "🔴 FIRING · Name", ":white_check_mark: RESOLVED · Name", "*FIRING* Name".
_LEADING_STATUS_RE = re.compile(
    r"^(?::[a-z0-9_+-]+:|[^\w\s])*\s*(FIRING|RESOLVED|PENDING)\b", re.IGNORECASE
)
_ALERT_TIME_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.\d+)?\s*(Z|[+-]\d{2}:?\d{2})?"
)


def _normalize_severity(value: str | None) -> str | None:
    if not value:
        return None
    normalized = value.strip().lower()
    normalized = _SEVERITY_ALIASES.get(normalized, normalized)
    return normalized if normalized in _KNOWN_SEVERITIES else None


def _parse_alert_time(value: str | None) -> str | None:
    """ISO 8601 UTC from Alertmanager times such as ``2026-11-13 15:02:03.662 +0000 UTC``."""

    if not value:
        return None
    match = _ALERT_TIME_RE.search(value)
    if not match:
        return None
    date_part, time_part, offset = match.groups()
    offset = "+00:00" if not offset or offset == "Z" else offset
    if re.fullmatch(r"[+-]\d{4}", offset):
        offset = f"{offset[:3]}:{offset[3:]}"
    try:
        parsed = datetime.fromisoformat(f"{date_part}T{time_part}{offset}")
    except ValueError:
        return None
    # Alertmanager sends EndsAt "0001-01-01 00:00:00 +0000 UTC" while firing.
    if parsed.year < 2000:
        return None
    return parsed.astimezone(UTC).isoformat()


def _is_system_message(message: dict[str, Any]) -> bool:
    subtype = str(message.get("subtype") or "").strip().lower()
    if subtype in {"channel_join", "channel_leave", "bot_add", "bot_remove"}:
        return True
    text = str(message.get("text") or "").strip().lower()
    return " has joined the channel" in text or " has left the channel" in text


def _infer_severity(text: str) -> str | None:
    explicit = _normalize_severity(
        _field_value(
            _first_match(
                [r"\bseverity\*?:\*?\s*([^\n]+)", r"Description:\s*`?([a-z]+)`?\s*-"],
                text,
            )
        )
    )
    if explicit:
        return explicit
    # Fall back to label values listed in the alert title, e.g.
    # "[FIRING:1] InstanceDown kubernetes-pods critical". Only title lines are
    # searched: free text such as "low-information signal" or "high latency"
    # is not a severity.
    title_lines = [line for line in text.lower().splitlines() if _STATUS_HEADER_RE.search(line)]
    for line in title_lines:
        for severity in _KNOWN_SEVERITIES:
            if re.search(rf"(?<![\w-]){severity}(?![\w-])", line):
                return severity
    return None


def _extract_alertmanager_url(text: str) -> str | None:
    match = re.search(r"<(https?://[^>|]+)(?:\|[^>]+)?>", text)
    if match:
        return match.group(1).strip()
    match = re.search(r"https?://\S*alert\S*", text, flags=re.IGNORECASE)
    return match.group(0).rstrip(">)].,") if match else None


def _clean_alert_title(value: str | None) -> tuple[str | None, str | None, str | None]:
    cleaned = _clean_field(value)
    if not cleaned:
        return None, None, None

    alertmanager_url = _extract_alertmanager_url(cleaned)
    without_url = re.sub(r"<https?://[^>]+>", "", cleaned)
    without_url = re.sub(r"https?://\S+", "", without_url)
    without_url = re.sub(r"\s*[|-]\s*$", "", without_url.strip())
    display_name = _clean_field(without_url)
    if not display_name:
        return None, None, alertmanager_url

    canonical = display_name.split()[0]
    return canonical, display_name, alertmanager_url


def _thread_ts(message: dict[str, Any]) -> str:
    return str(message.get("thread_ts") or message.get("ts") or "")


def _message_participants(message: dict[str, Any]) -> list[str]:
    participants = message.get("reply_users")
    if isinstance(participants, list):
        return sorted({str(item) for item in participants if item})
    user = message.get("user") or message.get("bot_id")
    return [str(user)] if user else []


def _alert_datetime(alert: SlackAlertMessage) -> str | None:
    return alert.datetime_utc or alert.fired_at


def _alert_fingerprint(alert: SlackAlertMessage) -> str:
    """Identity of one alert: its name plus every label that tells resources apart.

    Node, instance and environment are part of it so that one node's RESOLVED
    notification never closes another node's alert of the same name.
    """

    labels = alert.labels
    instance = labels.get("instance") or alert.instance_hash
    parts = [
        alert.name or alert.alert_name or "unknown-alert",
        alert.cluster or "",
        labels.get("environment", ""),
        alert.namespace or "",
        alert.workload or alert.pod or "",
        labels.get("node", ""),
        f"instance-{_short_hash(instance)}" if instance and not labels.get("node") else "",
        alert.monitoring_job or "",
    ]
    if not any(parts[3:]) or (alert.alert_count or 0) > 1:
        # No resource label (cluster and environment name no resource) or an
        # unsplit group: the text has to tell alerts apart.
        parts.append(alert.summary[:80])
    return "|".join(str(part).strip().lower() for part in parts if str(part).strip())


def _short_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:10]


def _merge_duplicate_alerts(alerts: list[SlackAlertMessage]) -> list[SlackAlertMessage]:
    merged: dict[str, SlackAlertMessage] = {}
    order: list[str] = []
    for alert in alerts:
        fingerprint = alert.fingerprint or _alert_fingerprint(alert)
        alert.fingerprint = fingerprint
        seen_at = _alert_datetime(alert)
        if fingerprint not in merged:
            alert.first_seen = seen_at
            alert.last_seen = seen_at
            merged[fingerprint] = alert
            order.append(fingerprint)
            continue

        current = merged[fingerprint]
        current.occurrences += 1
        current.deduplicated = True
        current.alert_count = (
            max(
                value
                for value in [current.alert_count or 0, alert.alert_count or 0]
                if value is not None
            )
            or None
        )
        # The newest notification describes the current state: a FIRING message
        # followed by RESOLVED means the alert is resolved now, and a re-fire
        # after RESOLVED means it is firing again.
        is_newer = seen_at is not None and (
            current.last_seen is None or seen_at > current.last_seen
        )
        if seen_at:
            current.first_seen = min(
                value for value in [current.first_seen, seen_at] if value is not None
            )
            current.last_seen = max(
                value for value in [current.last_seen, seen_at] if value is not None
            )
        if is_newer and alert.status is not None:
            current.status = alert.status
            current.started_at = alert.started_at or current.started_at
            current.ended_at = alert.ended_at if alert.status == "resolved" else None
        elif current.status is None:
            current.status = alert.status
        if current.started_at is None:
            current.started_at = alert.started_at
    return [merged[fingerprint] for fingerprint in order]


async def _reply_username(
    *,
    client: SlackClient,
    reply: dict[str, Any],
    user_cache: dict[str, str | None],
) -> str | None:
    direct_username = str(reply.get("username") or "").strip()
    if direct_username:
        return direct_username

    bot_profile = reply.get("bot_profile")
    if isinstance(bot_profile, dict):
        bot_name = str(bot_profile.get("name") or "").strip()
        if bot_name:
            return bot_name

    user_id = str(reply.get("user") or "").strip()
    if user_id:
        if user_id not in user_cache:
            user_cache[user_id] = await client.resolve_user(user_id)
        return user_cache[user_id]

    bot_id = str(reply.get("bot_id") or "").strip()
    return bot_id or None


def _thread_metadata_from_message(message: dict[str, Any]) -> SlackThreadContext:
    reply_count = int(message.get("reply_count") or 0)
    return SlackThreadContext(
        reply_count=reply_count,
        last_reply_ts=str(message.get("latest_reply") or "") or None,
        participants=_message_participants(message),
    )


def _parse_alert_message(
    *,
    message: dict[str, Any],
    channel_id: str,
    channel_name: str | None,
    permalink: str | None,
    include_raw: bool,
    thread_permalink: str | None = None,
) -> SlackAlertMessage | None:
    text = _message_text(message)
    if not text:
        return None

    status_match = re.search(r"\[(FIRING|RESOLVED|PENDING)(?::(\d+))?\]", text, re.IGNORECASE)
    status = status_match.group(1).lower() if status_match else None
    alert_count = int(status_match.group(2)) if status_match and status_match.group(2) else None
    # Custom templates often lead with "🔴 FIRING · Name" / "✅ RESOLVED · Name"
    # instead of (or in addition to) Alertmanager's "[FIRING:1]" title.
    first_line = text.splitlines()[0]
    header_match = _LEADING_STATUS_RE.match(first_line)
    if header_match:
        status = header_match.group(1).lower()

    alert_name = None
    if status_match:
        title_line = text[status_match.start() :].splitlines()[0]
        title_line = re.sub(
            r"^\[(?:FIRING|RESOLVED|PENDING)(?::\d+)?\]\s*",
            "",
            title_line,
            flags=re.I,
        )
        alert_name = title_line.strip(" *") or None
    elif header_match:
        # "🔴 FIRING · KubePodCrashLooping" without an Alertmanager title line.
        alert_name = first_line[header_match.end() :].strip(" *·:-|") or None
    alert_name = alert_name or _first_match([r"^Alert:\s*(.+)$", r"alertname\s*=\s*([^\n]+)"], text)
    alert_name, display_name, alertmanager_url = _clean_alert_title(alert_name)
    if status is None and alert_name is None:
        return None

    summary = _first_match(
        [
            r"^Description:\s*(.+)$",
            r"^Annotations:\s*\n\s*-\s*summary\s*=\s*(.+)$",
            r"^summary\s*[:=]\s*(.+)$",
            r"^\*\*?(Firing|Resolved|Pending)\*\*?$",
        ],
        text,
    )
    if not summary:
        summary = _fallback_summary(text)

    ts = str(message.get("ts") or "")
    thread_ts = _thread_ts(message)
    datetime_utc = None
    try:
        datetime_utc = datetime.fromtimestamp(float(ts), tz=UTC).isoformat()
    except (TypeError, ValueError):
        pass

    cluster = _labelled_value(text, "cluster")
    namespace = _labelled_value(text, "namespace")
    pod = _labelled_value(text, "pod")
    container = _labelled_value(text, "container")
    workload = _labelled_value(text, "workload", "deployment")
    severity = _infer_severity(text)
    service = _labelled_value(text, "service", "job")
    if not service and display_name:
        # Alertmanager's default title lists the group labels after the name
        # ("InstanceDown kubernetes-pods critical"); the first one is usually the
        # job. Skip it when it is a value already captured under another label.
        parts = display_name.split()
        candidate = _field_value(parts[1]) if len(parts) >= 2 else None
        if candidate and candidate not in {cluster, namespace, pod, workload, severity}:
            service = candidate
    monitoring_job = (
        service
        if service and re.search(r"\b(kubernetes|prometheus|scrape|pods)\b", service)
        else None
    )
    started_at = _parse_alert_time(_first_match([r"\bStarted\*?:\*?\s*([^\n]+)"], text))
    ended_at = (
        _parse_alert_time(_first_match([r"\bEnded\*?:\*?\s*([^\n]+)"], text))
        if status == "resolved"
        else None
    )
    environment = _labelled_value(text, "environment", "env")
    node = _labelled_value(text, "node", "nodename", "hostname") or _node_from_text(text)
    instance = _labelled_value(text, "instance") or _instance_from_text(text)
    labels = {
        key: value
        for key, value in {
            "cluster": cluster,
            "environment": environment,
            "namespace": namespace,
            "node": node,
            "pod": pod,
            "container": container,
            "workload": workload,
            "severity": severity,
            # The instance is usually an IP:port: shown only in raw mode.
            "instance": instance if include_raw else None,
        }.items()
        if value
    }

    # Compact mode (default): drop raw_text and redact IPs so the response stays
    # small and safe for LLM safety layers. Commands stay available in all modes.
    extracted_commands = extract_commands(text)
    if not include_raw:
        summary = _redact_ips(summary)

    alert = SlackAlertMessage(
        alert_id=f"slack-{ts}" if ts else None,
        name=alert_name,
        display_name=display_name,
        alertmanager_url=alertmanager_url,
        fired_at=datetime_utc,
        ts=ts,
        datetime_utc=datetime_utc,
        channel_id=channel_id,
        channel_name=channel_name,
        permalink=permalink,
        status=status,
        alert_count=alert_count,
        alert_name=alert_name,
        service=service,
        cluster=cluster,
        namespace=namespace,
        pod=pod,
        severity=severity,
        started_at=started_at,
        ended_at=ended_at,
        monitoring_job=monitoring_job,
        workload=workload,
        business_service=None if monitoring_job == service else service,
        labels=labels,
        summary=summary,
        raw_text=text if include_raw else None,
        extracted_commands=extracted_commands,
        slack=SlackAlertContext(
            channel_id=channel_id,
            channel_name=channel_name,
            message_ts=ts,
            thread_ts=thread_ts,
            permalink=permalink,
            thread_permalink=thread_permalink or permalink,
        ),
    )
    alert.instance_hash = instance
    alert.fingerprint = _alert_fingerprint(alert)
    alert.first_seen = datetime_utc
    alert.last_seen = datetime_utc
    return alert


# Grafana-style group messages repeat "<description> ... *Started:* x [*Ended:* y]"
# once per alert under one header ("*Alerts:* 2").
_BLOCK_END_RE = re.compile(
    r"^\*?Started\*?:\*?[^\n]*(?:\n\*?Ended\*?:\*?[^\n]*)?$",
    re.IGNORECASE | re.MULTILINE,
)
_NODE_IN_TEXT_RE = re.compile(
    r"\b(?:node|of|on|instance)\s+`?([a-z0-9][a-z0-9-]*-(?:master|worker|node|control-plane|cp)"
    r"(?:-[a-z0-9]+)*)`?",
    re.IGNORECASE,
)
# "Instance 10.0.0.5:9100 is down", "High CPU usage on 10.0.0.5:9100".
_INSTANCE_IN_TEXT_RE = re.compile(
    r"\b(?:instance|on)\s+`?([A-Za-z0-9][\w.-]*:\d+)`?", re.IGNORECASE
)


def _node_from_text(text: str) -> str | None:
    match = _NODE_IN_TEXT_RE.search(text)
    return match.group(1) if match else None


def _instance_from_text(text: str) -> str | None:
    match = _INSTANCE_IN_TEXT_RE.search(text)
    return match.group(1) if match else None


def _split_alert_blocks(text: str) -> tuple[str, list[str]]:
    """Header and per-alert blocks of a grouped notification (one block if not grouped)."""

    ends = list(_BLOCK_END_RE.finditer(text))
    if len(ends) < 2:
        return text, []
    # The header (title and common labels) ends at the message's first blank line;
    # each alert's own text may contain blank lines before its Started time.
    first_block_start = text.find("\n\n")
    if first_block_start < 0 or first_block_start > ends[0].start():
        return text, []
    header = text[:first_block_start]
    blocks: list[str] = []
    start = first_block_start
    for match in ends:
        block = text[start : match.end()].strip()
        if block:
            blocks.append(block)
        start = match.end()
    return header, blocks


def _parse_alert_messages(
    *,
    message: dict[str, Any],
    channel_id: str,
    channel_name: str | None,
    permalink: str | None,
    include_raw: bool,
    thread_permalink: str | None = None,
) -> list[SlackAlertMessage]:
    """One alert per resource: a grouped notification becomes one alert per block.

    Each alert keeps its own status: a block with an Ended time inside a FIRING
    group is resolved.
    """

    whole = _parse_alert_message(
        message=message,
        channel_id=channel_id,
        channel_name=channel_name,
        permalink=permalink,
        include_raw=include_raw,
        thread_permalink=thread_permalink,
    )
    if whole is None:
        return []
    header, blocks = _split_alert_blocks(_message_text(message))
    if not blocks:
        return [whole]

    alerts: list[SlackAlertMessage] = []
    for index, block in enumerate(blocks):
        part = _parse_alert_message(
            message={**message, "text": f"{header}\n\n{block}", "blocks": [], "attachments": []},
            channel_id=channel_id,
            channel_name=channel_name,
            permalink=permalink,
            include_raw=include_raw,
            thread_permalink=thread_permalink,
        )
        if part is None:
            continue
        ended = _parse_alert_time(_first_match([r"\bEnded\*?:\*?\s*([^\n]+)"], block))
        if ended is not None:
            part.status = "resolved"
            part.ended_at = ended
        elif whole.status == "resolved":
            part.status = "resolved"
        part.alert_count = 1
        part.alert_id = f"{whole.alert_id}-{index + 1}" if whole.alert_id else None
        part.fingerprint = _alert_fingerprint(part)
        alerts.append(part)
    return alerts or [whole]


async def _permalinks(
    client: Any, messages: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], str | None]:
    """Permalinks by ``(channel_id, ts)``. A link that cannot be fetched is None."""

    semaphore = asyncio.Semaphore(_PERMALINK_CONCURRENCY)

    async def fetch(channel_id: str, ts: str) -> str | None:
        async with semaphore:
            try:
                link: str | None = await client.permalink(channel_id=channel_id, message_ts=ts)
                return link
            except (PlatformSlackAPIError, httpx.HTTPError) as exc:
                logger.warning("slack_permalink_failed error_type=%s", type(exc).__name__)
                return None

    keys = list(dict.fromkeys((channel_id, ts) for channel_id, ts in messages if ts))
    links = await asyncio.gather(*(fetch(channel_id, ts) for channel_id, ts in keys))
    return dict(zip(keys, links, strict=True))


async def _add_permalinks(client: Any, alerts: list[SlackAlertMessage]) -> None:
    contexts = [(alert, alert.slack) for alert in alerts if alert.slack is not None]
    links = await _permalinks(
        client,
        (
            (context.channel_id, ts)
            for _, context in contexts
            for ts in (context.message_ts, context.thread_ts)
        ),
    )
    for alert, context in contexts:
        alert.permalink = links.get((context.channel_id, context.message_ts))
        context.permalink = alert.permalink
        context.thread_permalink = (
            links.get((context.channel_id, context.thread_ts)) or alert.permalink
        )


async def _channel_alerts(
    *,
    client: Any,
    channel_id: str,
    channel_name: str | None,
    limit: int,
    include_raw: bool,
    thread_mode: ThreadMode,
    max_thread_replies: int,
    include_system_messages: bool,
    cache: dict[tuple[str, str], SlackThreadContext],
    thread_slots: asyncio.Semaphore,
) -> list[SlackAlertMessage]:
    messages = await client.conversation_history(channel_id=channel_id, limit=limit)
    alerts: list[SlackAlertMessage] = []
    threads: dict[str, list[tuple[SlackAlertMessage, dict[str, Any]]]] = {}
    for message in messages:
        if not include_system_messages and _is_system_message(message):
            continue
        for parsed in _parse_alert_messages(
            message=message,
            channel_id=channel_id,
            channel_name=channel_name,
            permalink=None,  # added by _add_permalinks, only for the returned alerts
            include_raw=include_raw,
        ):
            if thread_mode == "metadata":
                parsed.thread = _thread_metadata_from_message(message)
            elif thread_mode == "full":
                threads.setdefault(_thread_ts(message), []).append((parsed, message))
            alerts.append(parsed)

    async def add_thread(
        thread_ts: str, members: list[tuple[SlackAlertMessage, dict[str, Any]]]
    ) -> None:
        async with thread_slots:
            # Messages of one thread share a single fetch, based on the first of them.
            context = await _fetch_thread_context(
                client=client,
                cache=cache,
                channel_id=channel_id,
                thread_ts=thread_ts,
                max_replies=max_thread_replies,
                base_message=members[0][1],
            )
        for alert, _ in members:
            alert.thread = context

    await asyncio.gather(*(add_thread(ts, members) for ts, members in threads.items()))
    return alerts


def _message_sort_key(alert: SlackAlertMessage) -> float:
    try:
        return float(alert.ts)
    except ValueError:
        return 0.0


async def _resolve_alert_channels(
    client: Any, *, channel: str | None, default_channel: str
) -> list[tuple[str, str | None]]:
    """Channels to read: the named one, else every approved alert channel.

    With platform-api access the workspace's approved alert channels are the
    source of truth, so no channel name is assumed. A local bot token has no
    approval list and falls back to ``default_channel``.
    """

    if channel and channel.strip():
        return [await client.resolve_channel(channel)]
    if isinstance(client, PlatformSlackClient):
        return await client.approved_alert_channels()
    return [await client.resolve_channel(default_channel)]


async def fetch_slack_alerts(
    *,
    token: str | None = None,
    channel: str | None = None,
    default_channel: str = "alerts",
    limit: int,
    include_raw: bool = False,
    include_threads: bool = False,
    thread_mode: ThreadMode = "none",
    max_thread_replies: int = 20,
    include_system_messages: bool = False,
    deduplicate: bool = True,
    client: Any | None = None,
) -> SlackAlertsOutput:
    """Recent alerts from one channel, or from every approved alert channel.

    ``limit`` is the number of recent messages inspected per channel. Alerts
    from several channels are merged newest first before deduplication, so the
    newest notification of an alert decides its status.
    """

    if client is None:
        if token is None:
            raise ValueError("Slack token or platform client is required")
        client = SlackClient(token)
    channels = await _resolve_alert_channels(
        client, channel=channel, default_channel=default_channel
    )

    cache: dict[tuple[str, str], SlackThreadContext] = {}
    selected_mode: ThreadMode = thread_mode if include_threads else "none"
    channel_slots = asyncio.Semaphore(_CHANNEL_CONCURRENCY)
    thread_slots = asyncio.Semaphore(_THREAD_CONCURRENCY)

    async def read_channel(channel_id: str, channel_name: str | None) -> list[SlackAlertMessage]:
        async with channel_slots:
            return await _channel_alerts(
                client=client,
                channel_id=channel_id,
                channel_name=channel_name,
                limit=limit,
                include_raw=include_raw,
                thread_mode=selected_mode,
                max_thread_replies=max_thread_replies,
                include_system_messages=include_system_messages,
                cache=cache,
                thread_slots=thread_slots,
            )

    alerts = [
        alert
        for channel_alerts in await asyncio.gather(
            *(read_channel(channel_id, channel_name) for channel_id, channel_name in channels)
        )
        for alert in channel_alerts
    ]
    alerts.sort(key=_message_sort_key, reverse=True)

    parsed_count = len(alerts)
    if deduplicate:
        alerts = _merge_duplicate_alerts(alerts)
    await _add_permalinks(client, alerts)

    first_id, first_name = channels[0]
    return SlackAlertsOutput(
        channel_id=first_id,
        channel_name=first_name,
        channels=[
            SlackChannelRef(channel_id=channel_id, channel_name=channel_name)
            for channel_id, channel_name in channels
        ],
        requested_limit=limit,
        returned=len(alerts),
        parsed=parsed_count,
        deduplicated=deduplicate,
        alerts=alerts,
    )


async def fetch_slack_alert_thread(
    *,
    token: str | None = None,
    channel_id: str,
    message_ts: str,
    include_root: bool = True,
    include_raw: bool = False,
    max_replies: int = 50,
    client: Any | None = None,
) -> SlackAlertThreadOutput:
    if client is None:
        if token is None:
            raise ValueError("Slack token or platform client is required")
        client = SlackClient(token)
    fetched, root_permalink = await asyncio.gather(
        client.thread_replies(
            channel_id=channel_id,
            thread_ts=message_ts,
            max_replies=max_replies,
            include_root=False,
        ),
        client.permalink(channel_id=channel_id, message_ts=message_ts),
    )
    root_message = fetched.root
    if root_message is None and fetched.messages:
        root_message = fetched.messages[0]

    root_alert = (
        _parse_alert_message(
            message=root_message,
            channel_id=channel_id,
            channel_name=None,
            permalink=root_permalink,
            include_raw=include_raw,
            thread_permalink=root_permalink,
        )
        if root_message is not None and include_root
        else None
    )

    thread = await _thread_context_from_fetch(
        client=client,
        channel_id=channel_id,
        fetched=fetched,
        base_message=root_message or {"ts": message_ts},
    )
    return SlackAlertThreadOutput(
        root_alert=root_alert,
        thread=thread,
        analysis=thread.analysis or analyze_replies(thread.replies),
    )


async def summarize_incident_thread(
    *,
    token: str | None = None,
    channel_id: str,
    thread_ts: str,
    alert_context: dict[str, Any] | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    output = await fetch_slack_alert_thread(
        token=token,
        channel_id=channel_id,
        message_ts=thread_ts,
        include_root=False,
        max_replies=50,
        client=client,
    )
    return summarize_thread_for_sre(
        replies=output.thread.replies,
        alert_context=alert_context,
    )


async def _fetch_thread_context(
    *,
    client: SlackClient,
    cache: dict[tuple[str, str], SlackThreadContext],
    channel_id: str,
    thread_ts: str,
    max_replies: int,
    base_message: dict[str, Any],
) -> SlackThreadContext:
    key = (channel_id, thread_ts)
    if key in cache:
        return cache[key]

    fetched = await client.thread_replies(
        channel_id=channel_id,
        thread_ts=thread_ts,
        max_replies=max_replies,
        include_root=False,
    )
    thread = await _thread_context_from_fetch(
        client=client,
        channel_id=channel_id,
        fetched=fetched,
        base_message=base_message,
    )
    cache[key] = thread
    return thread


async def _thread_context_from_fetch(
    *,
    client: SlackClient,
    channel_id: str,
    fetched: SlackThreadFetchResult,
    base_message: dict[str, Any],
) -> SlackThreadContext:
    reply_analyses: list[ThreadReplyAnalysis] = []
    participants: set[str] = set(_message_participants(base_message))
    user_cache: dict[str, str | None] = {}
    last_reply_ts = str(base_message.get("latest_reply") or "") or None

    links = await _permalinks(
        client, ((channel_id, str(reply.get("ts") or "")) for reply in fetched.replies)
    )
    for reply in fetched.replies:
        ts = str(reply.get("ts") or "")
        user = reply.get("user") or reply.get("bot_id")
        if user:
            participants.add(str(user))
        if ts:
            last_reply_ts = ts
        reply_analyses.append(
            analyze_reply(
                text=_message_text(reply) or str(reply.get("text") or ""),
                ts=ts,
                user=str(user) if user else None,
                username=await _reply_username(
                    client=client,
                    reply=reply,
                    user_cache=user_cache,
                ),
                permalink=links.get((channel_id, ts)),
            )
        )

    analysis = analyze_replies(reply_analyses)
    reply_count = int(base_message.get("reply_count") or len(reply_analyses))
    return SlackThreadContext(
        reply_count=reply_count,
        last_reply_ts=last_reply_ts,
        participants=sorted(participants),
        replies=reply_analyses,
        analysis=analysis,
        warning=fetched.warning,
    )
