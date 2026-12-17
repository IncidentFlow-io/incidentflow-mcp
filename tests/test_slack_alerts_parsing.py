"""slack_alerts_list: channel selection and parsing of real notification formats."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from incidentflow_mcp.config import Settings
from incidentflow_mcp.platform_api.slack_client import PlatformSlackAPIError, PlatformSlackClient
from incidentflow_mcp.tools import slack_alerts
from incidentflow_mcp.tools.slack_alerts import fetch_slack_alerts

# Alertmanager slack_configs template used by the demo cluster
# (incidentflow-demo/gitops/apps/20-demo-observability.yaml): emoji header,
# "*Key:* `value`" fields, inline "· key: `value`" labels, Started/Ended times,
# followed by Slack's attachment fallback "[FIRING:1] ..." title.
DEMO_FIRING = (
    ":red_circle: FIRING · KubePodCrashLooping\n"
    "*Cluster:* `kind-incidentflow-demo`\n"
    "*Namespace:* `demo-shop`\n\n"
    "*KubePodCrashLooping* · pod: `details-v1-9d7fb6f77-xvnmg` · container: `details`"
    " · severity: `warning`\n"
    "Pod is crash looping.\n"
    "Pod demo-shop/details-v1-9d7fb6f77-xvnmg (details) is in waiting state.\n"
    "<http://prometheus.example:9090/graph?g0.expr=up|Open in Prometheus>\n"
    "*Started:* 2026-11-13 14:41:34.883 +0000 UTC\n"
    "[FIRING:1] KubePodCrashLooping kind-incidentflow-demo demo-shop "
    "(details details-v1-9d7fb6f77-xvnmg warning) | "
    "<http://alertmanager.example:9093/#/alerts?receiver=incidentflow-demo-slack>"
)
DEMO_RESOLVED = (
    ":white_check_mark: RESOLVED · KubePodCrashLooping\n"
    "*Cluster:* `kind-incidentflow-demo`\n"
    "*Namespace:* `demo-shop`\n\n"
    "*KubePodCrashLooping* · pod: `details-v1-9d7fb6f77-xvnmg` · container: `details`"
    " · severity: `warning`\n"
    "Pod is crash looping.\n"
    "*Started:* 2026-11-13 14:41:34.883 +0000 UTC\n"
    "*Ended:* 2026-11-13 14:47:04.910 +0000 UTC\n"
    "[RESOLVED] KubePodCrashLooping kind-incidentflow-demo demo-shop "
    "(details details-v1-9d7fb6f77-xvnmg warning) | "
    "<http://alertmanager.example:9093/#/alerts?receiver=incidentflow-demo-slack>"
)
DEMO_WORKLOAD = (
    ":red_circle: FIRING · DemoUnknownSignal\n"
    "*Cluster:* `kind-incidentflow-demo`\n"
    "*Namespace:* `demo-shop`\n\n"
    "*DemoUnknownSignal* · workload: `details-v1` · severity: `warning`\n"
    "Synthetic low-information benchmark signal\n"
    "*Started:* 2026-11-13 15:02:03.662 +0000 UTC\n"
    "[FIRING:1] DemoUnknownSignal kind-incidentflow-demo demo-shop "
    "(details-v1 warning)"
)
LEGACY_ALERT = (
    "[FIRING:1] InstanceDown\n"
    "Service: kubernetes-pods-annotated\n"
    "Description: critical - pod unreachable"
)


class FakeChannelsClient:
    """Slack client stub serving per-channel histories (newest message first)."""

    def __init__(self, histories: dict[str, list[dict[str, Any]]]) -> None:
        self.histories = histories
        self.history_calls: list[str] = []

    async def resolve_channel(self, channel: str) -> tuple[str, str | None]:
        name = channel.lstrip("#")
        return f"C_{name.upper()}", name

    async def conversation_history(self, *, channel_id: str, limit: int) -> list[dict[str, Any]]:
        self.history_calls.append(channel_id)
        return self.histories.get(channel_id, [])[:limit]

    async def permalink(self, *, channel_id: str, message_ts: str) -> str | None:
        return f"https://slack.example/{channel_id}/{message_ts}"


def _platform_client(
    monkeypatch: pytest.MonkeyPatch,
    channels: list[dict[str, object]],
    histories: dict[str, list[dict[str, Any]]],
) -> PlatformSlackClient:
    client = PlatformSlackClient(
        Settings(
            _env_file=None,
            platform_api_base_url="https://platform.example",
            platform_api_internal_api_key="internal-token",
            environment="test",
            log_level="warning",
        ),
        workspace_id="workspace-1",
    )
    fake = FakeChannelsClient(histories)

    async def allowed_channels(*, purpose: str | None = None) -> list[dict[str, object]]:
        assert purpose == "alerts"
        return channels

    monkeypatch.setattr(client, "allowed_channels", allowed_channels)
    monkeypatch.setattr(client, "conversation_history", fake.conversation_history)
    monkeypatch.setattr(client, "permalink", fake.permalink)
    return client


@pytest.mark.asyncio
async def test_no_channel_reads_every_approved_alert_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _platform_client(
        monkeypatch,
        channels=[
            {"id": "C_ALERTS", "name": "alerts"},
            {"id": "C_DEMO", "name": "incidentflow-demo-alerts"},
        ],
        histories={
            "C_ALERTS": [{"ts": "1700000000.000100", "text": LEGACY_ALERT}],
            "C_DEMO": [{"ts": "1800000000.000100", "text": DEMO_FIRING}],
        },
    )

    result = await fetch_slack_alerts(channel=None, limit=10, client=client)

    assert [(c.channel_id, c.channel_name) for c in result.channels] == [
        ("C_ALERTS", "alerts"),
        ("C_DEMO", "incidentflow-demo-alerts"),
    ]
    # Merged across channels, newest first.
    assert [alert.channel_name for alert in result.alerts] == [
        "incidentflow-demo-alerts",
        "alerts",
    ]


@pytest.mark.asyncio
async def test_no_channel_without_approved_alert_channel_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _platform_client(monkeypatch, channels=[], histories={})

    with pytest.raises(PlatformSlackAPIError) as exc_info:
        await fetch_slack_alerts(channel=None, limit=10, client=client)

    assert exc_info.value.code == "no_enabled_alert_channel_for_workspace"


@pytest.mark.asyncio
async def test_named_channel_reads_only_that_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _platform_client(
        monkeypatch,
        channels=[
            {"id": "C_ALERTS", "name": "alerts"},
            {"id": "C_DEMO", "name": "incidentflow-demo-alerts"},
        ],
        histories={"C_DEMO": [{"ts": "1800000000.000100", "text": DEMO_FIRING}]},
    )

    result = await fetch_slack_alerts(channel="#incidentflow-demo-alerts", limit=10, client=client)

    assert result.channel_id == "C_DEMO"
    assert [c.channel_id for c in result.channels] == ["C_DEMO"]
    assert result.returned == 1


@pytest.mark.asyncio
async def test_local_token_without_channel_uses_configured_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeChannelsClient({"C_OPS-ALERTS": [{"ts": "1.0", "text": LEGACY_ALERT}]})
    monkeypatch.setattr(slack_alerts, "SlackClient", lambda token: fake)

    result = await fetch_slack_alerts(
        token="x", channel=None, default_channel="ops-alerts", limit=10
    )

    assert result.channel_name == "ops-alerts"
    assert fake.history_calls == ["C_OPS-ALERTS"]


@pytest.mark.asyncio
async def test_inline_template_fields_are_parsed_without_markup() -> None:
    client = FakeChannelsClient({"C_DEMO": [{"ts": "1794581224.910129", "text": DEMO_FIRING}]})

    result = await fetch_slack_alerts(channel="demo", limit=10, client=client)

    alert = result.alerts[0]
    assert alert.name == "KubePodCrashLooping"
    assert alert.status == "firing"
    assert alert.cluster == "kind-incidentflow-demo"
    assert alert.namespace == "demo-shop"
    assert alert.pod == "details-v1-9d7fb6f77-xvnmg"
    assert alert.labels["container"] == "details"
    assert alert.severity == "warning"
    assert alert.summary == "Pod is crash looping."
    assert alert.started_at == "2026-11-13T14:41:34+00:00"
    assert alert.ended_at is None
    # The cluster is a label value, not a service.
    assert alert.service is None
    assert alert.business_service is None
    assert alert.fingerprint == (
        "kubepodcrashlooping|kind-incidentflow-demo|demo-shop|details-v1-9d7fb6f77-xvnmg"
    )


@pytest.mark.asyncio
async def test_severity_is_not_guessed_from_free_text() -> None:
    client = FakeChannelsClient({"C_DEMO": [{"ts": "1.0", "text": DEMO_WORKLOAD}]})

    result = await fetch_slack_alerts(channel="demo", limit=10, client=client)

    alert = result.alerts[0]
    # "low-information" in the description must not become severity "low".
    assert alert.severity == "warning"
    assert alert.workload == "details-v1"
    assert alert.summary == "Synthetic low-information benchmark signal"


@pytest.mark.asyncio
async def test_resolved_after_firing_reads_as_resolved() -> None:
    client = FakeChannelsClient(
        {
            "C_DEMO": [
                {"ts": "1794581224.910129", "text": DEMO_RESOLVED},
                {"ts": "1794580894.883059", "text": DEMO_FIRING},
            ]
        }
    )

    result = await fetch_slack_alerts(channel="demo", limit=10, client=client)

    assert result.returned == 1
    alert = result.alerts[0]
    assert alert.occurrences == 2
    assert alert.status == "resolved"
    assert alert.started_at == "2026-11-13T14:41:34+00:00"
    assert alert.ended_at == "2026-11-13T14:47:04+00:00"


@pytest.mark.asyncio
async def test_refire_after_resolved_reads_as_firing() -> None:
    client = FakeChannelsClient(
        {
            "C_DEMO": [
                {"ts": "1794581500.000000", "text": DEMO_FIRING},
                {"ts": "1794581224.910129", "text": DEMO_RESOLVED},
            ]
        }
    )

    result = await fetch_slack_alerts(channel="demo", limit=10, client=client)

    alert = result.alerts[0]
    assert alert.status == "firing"
    assert alert.ended_at is None


def test_firing_alert_without_end_time_has_no_ended_at() -> None:
    assert slack_alerts._parse_alert_time("0001-01-01 00:00:00 +0000 UTC") is None
    assert (
        slack_alerts._parse_alert_time("2026-11-13 15:02:03.662 +0200 EET")
        == "2026-11-13T13:02:03+00:00"
    )


@pytest.mark.asyncio
async def test_emoji_header_without_alertmanager_title_is_parsed() -> None:
    header_only = DEMO_FIRING.split("\n[FIRING:1]")[0]
    client = FakeChannelsClient({"C_DEMO": [{"ts": "1.0", "text": header_only}]})

    result = await fetch_slack_alerts(channel="demo", limit=10, client=client)

    assert result.returned == 1
    assert result.alerts[0].name == "KubePodCrashLooping"
    assert result.alerts[0].status == "firing"


class PermalinkRecorder(FakeChannelsClient):
    def __init__(self, histories: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__(histories)
        self.requested: list[str] = []
        self.active = 0
        self.max_active = 0
        self.errors: dict[str, Exception] = {}

    async def permalink(self, *, channel_id: str, message_ts: str) -> str | None:
        self.requested.append(message_ts)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await asyncio.sleep(0.001)
        self.active -= 1
        if message_ts in self.errors:
            raise self.errors[message_ts]
        return await super().permalink(channel_id=channel_id, message_ts=message_ts)


def _distinct_alerts(count: int) -> list[dict[str, Any]]:
    return [
        {"ts": f"{1800000000 - i}.000100", "text": f"[FIRING:1] Alert{i}\nNamespace: ns"}
        for i in range(count)
    ]


@pytest.mark.asyncio
async def test_permalinks_are_fetched_concurrently_within_a_bound() -> None:
    fake = PermalinkRecorder({"C_ALERTS": _distinct_alerts(30)})

    result = await fetch_slack_alerts(channel="alerts", limit=30, client=fake)

    assert result.returned == 30
    assert fake.max_active == slack_alerts._PERMALINK_CONCURRENCY
    for alert in result.alerts:
        assert alert.slack is not None
        assert alert.permalink == f"https://slack.example/C_ALERTS/{alert.ts}"
        assert alert.slack.permalink == alert.permalink
        assert alert.slack.thread_permalink == alert.permalink


@pytest.mark.asyncio
async def test_permalinks_are_fetched_only_for_returned_alerts() -> None:
    repeats = [{"ts": f"{1800000000 - i}.000100", "text": LEGACY_ALERT} for i in range(20)]
    chatter = {"ts": "1700000000.000100", "text": "thanks, looking into it"}
    fake = PermalinkRecorder({"C_ALERTS": [*repeats, chatter]})

    result = await fetch_slack_alerts(channel="alerts", limit=50, client=fake)

    assert result.parsed == 20
    assert fake.requested == ["1800000000.000100"]
    assert result.alerts[0].occurrences == 20
    assert result.alerts[0].permalink == "https://slack.example/C_ALERTS/1800000000.000100"


@pytest.mark.asyncio
async def test_alert_posted_in_a_thread_links_to_message_and_thread() -> None:
    reply = {"ts": "1800000005.000100", "thread_ts": "1800000000.000100", "text": LEGACY_ALERT}
    fake = PermalinkRecorder({"C_ALERTS": [reply]})

    result = await fetch_slack_alerts(channel="alerts", limit=10, client=fake)

    context = result.alerts[0].slack
    assert context is not None
    assert context.permalink == "https://slack.example/C_ALERTS/1800000005.000100"
    assert context.thread_permalink == "https://slack.example/C_ALERTS/1800000000.000100"


@pytest.mark.parametrize(
    "error",
    [PlatformSlackAPIError("slack_rate_limited"), httpx.ReadTimeout("timed out")],
)
@pytest.mark.asyncio
async def test_failed_permalink_does_not_lose_the_alerts(error: Exception) -> None:
    fake = PermalinkRecorder({"C_ALERTS": _distinct_alerts(3)})
    fake.errors = {"1799999999.000100": error}

    result = await fetch_slack_alerts(channel="alerts", limit=10, client=fake)

    assert [alert.permalink is None for alert in result.alerts] == [False, True, False]


# Grafana-managed alert template used for node alerts (#incidentflow-infra-alerts):
# one header, then one "description / Started [/ Ended]" block per alert.
def _node_block(node: str, ip: str, percent: int, started: str, ended: str | None = None) -> str:
    block = (
        f"The provider withholds {percent}% of the CPU of {node}\n"
        f"Instance {ip}:9100. Probes time out and requests are slow although\n"
        "the node looks idle.\n\n"
        f"*Started:* {started}"
    )
    return block + (f"\n*Ended:* {ended}" if ended else "")


def _node_alert(status: str, *blocks: str) -> str:
    emoji = ":large_orange_circle:" if status == "FIRING" else ":white_check_mark:"
    header = (
        f"{emoji} {status} · NodeCPUNotDelivered\n"
        "*Severity:* `warning`\n*Cluster:* `incidentflow`\n*Environment:* `shared`\n"
    )
    if len(blocks) > 1:
        header += f"*Alerts:* {len(blocks)}\n"
    return header + "\n" + "\n\n".join(blocks)


WORKER_1 = ("incidentflow-worker-1", "192.0.2.11")
WORKER_2 = ("incidentflow-worker-2", "192.0.2.12")
MASTER_1 = ("incidentflow-master-1", "192.0.2.10")


@pytest.mark.asyncio
async def test_node_alerts_of_different_nodes_are_not_merged() -> None:
    """Regression: all nodes shared fingerprint 'nodecpunotdelivered|incidentflow', so
    master-1 RESOLVED hid worker-2 FIRING."""

    client = FakeChannelsClient(
        {
            "C_INFRA": [
                # newest first, as Slack returns history
                {
                    "ts": "1797400000.000300",
                    "text": _node_alert(
                        "RESOLVED",
                        _node_block(
                            *MASTER_1, 20, "2026-12-16 21:32:10 UTC", "2026-12-16 21:34:10 UTC"
                        ),
                    ),
                },
                {
                    "ts": "1797399000.000200",
                    "text": _node_alert(
                        "FIRING", _node_block(*MASTER_1, 20, "2026-12-16 21:32:10 UTC")
                    ),
                },
                {
                    "ts": "1797398000.000100",
                    "text": _node_alert(
                        "FIRING", _node_block(*WORKER_2, 33, "2026-12-16 15:43:10 UTC")
                    ),
                },
            ]
        }
    )

    result = await fetch_slack_alerts(channel="infra", limit=10, client=client)

    by_node = {alert.labels["node"]: alert for alert in result.alerts}
    assert set(by_node) == {"incidentflow-master-1", "incidentflow-worker-2"}
    assert by_node["incidentflow-master-1"].status == "resolved"
    assert by_node["incidentflow-master-1"].occurrences == 2
    assert by_node["incidentflow-worker-2"].status == "firing"
    assert by_node["incidentflow-worker-2"].occurrences == 1
    assert len({alert.fingerprint for alert in result.alerts}) == 2
    assert all(alert.labels["environment"] == "shared" for alert in result.alerts)


@pytest.mark.asyncio
async def test_grouped_notification_is_split_per_node_with_own_status() -> None:
    """A FIRING group may carry an alert that already ended: that one is resolved."""

    text = _node_alert(
        "FIRING",
        _node_block(*WORKER_2, 33, "2026-12-16 23:52:10 UTC"),
        _node_block(*WORKER_1, 20, "2026-12-16 23:48:10 UTC", "2026-12-17 03:29:10 UTC"),
    )
    client = FakeChannelsClient({"C_INFRA": [{"ts": "1797480000.000100", "text": text}]})

    result = await fetch_slack_alerts(channel="infra", limit=10, client=client, deduplicate=False)

    assert len(result.alerts) == 2
    by_node = {alert.labels["node"]: alert for alert in result.alerts}
    worker_2 = by_node["incidentflow-worker-2"]
    worker_1 = by_node["incidentflow-worker-1"]
    assert worker_2.status == "firing" and worker_2.ended_at is None
    assert worker_1.status == "resolved"
    assert worker_1.ended_at == "2026-12-17T03:29:10+00:00"
    assert worker_1.started_at == "2026-12-16T23:48:10+00:00"
    assert "33%" in worker_2.summary and "20%" in worker_1.summary
    assert worker_1.alert_count == worker_2.alert_count == 1
    assert worker_1.fingerprint != worker_2.fingerprint
    assert {worker_1.alert_id, worker_2.alert_id} == {
        "slack-1797480000.000100-1",
        "slack-1797480000.000100-2",
    }


@pytest.mark.asyncio
async def test_group_resolution_of_one_node_keeps_the_other_firing() -> None:
    client = FakeChannelsClient(
        {
            "C_INFRA": [
                {
                    "ts": "1797490000.000200",
                    "text": _node_alert(
                        "FIRING",
                        _node_block(*WORKER_2, 31, "2026-12-16 23:52:10 UTC"),
                        _node_block(
                            *WORKER_1, 22, "2026-12-16 23:48:10 UTC", "2026-12-17 03:29:10 UTC"
                        ),
                    ),
                },
                {
                    "ts": "1797480000.000100",
                    "text": _node_alert(
                        "FIRING",
                        _node_block(*WORKER_2, 33, "2026-12-16 23:52:10 UTC"),
                        _node_block(*WORKER_1, 20, "2026-12-16 23:48:10 UTC"),
                    ),
                },
            ]
        }
    )

    result = await fetch_slack_alerts(channel="infra", limit=10, client=client)

    by_node = {alert.labels["node"]: alert for alert in result.alerts}
    assert by_node["incidentflow-worker-2"].status == "firing"
    assert by_node["incidentflow-worker-1"].status == "resolved"
    assert by_node["incidentflow-worker-1"].occurrences == 2


@pytest.mark.asyncio
async def test_instance_address_is_not_exposed_in_compact_mode() -> None:
    text = _node_alert("FIRING", _node_block(*WORKER_1, 20, "2026-12-16 23:48:10 UTC"))
    client = FakeChannelsClient({"C_INFRA": [{"ts": "1797480000.000100", "text": text}]})

    compact = await fetch_slack_alerts(channel="infra", limit=10, client=client)
    dumped = compact.model_dump_json()
    assert "192.0.2.11" not in dumped
    assert "instance_hash" not in dumped

    raw = await fetch_slack_alerts(channel="infra", limit=10, client=client, include_raw=True)
    assert raw.alerts[0].labels["instance"] == "192.0.2.11:9100"


def test_alerts_without_resource_labels_still_differ_by_instance() -> None:
    text_a = (
        ":large_orange_circle: FIRING · HostDown\n*Cluster:* `c`\n\nInstance 192.0.2.1:9100 is down"
    )
    text_b = (
        ":large_orange_circle: FIRING · HostDown\n*Cluster:* `c`\n\nInstance 192.0.2.2:9100 is down"
    )
    alerts = [
        slack_alerts._parse_alert_message(
            message={"ts": ts, "text": text},
            channel_id="C",
            channel_name=None,
            permalink=None,
            include_raw=False,
        )
        for ts, text in (("1.0", text_a), ("2.0", text_b))
    ]

    assert alerts[0] is not None and alerts[1] is not None
    assert alerts[0].fingerprint != alerts[1].fingerprint
    assert "192.0.2" not in (alerts[0].fingerprint or "")


def _plain_alert(ts: str, name: str, summary: str) -> dict[str, Any]:
    return {
        "ts": ts,
        "text": (
            f"*FIRING* {name}\n*Severity:* warning\n*Cluster:* incidentflow\n"
            f"*Environment:* shared\n\n{summary}\n*Started:* 2026-12-15 13:07:10 UTC"
        ),
    }


def test_alerts_with_only_cluster_and_environment_differ_by_node_or_instance() -> None:
    """Regression (DEV re-check): the environment label is always present, so the
    'nothing distinguishes' fallback never ran and these merged across nodes."""

    texts = [
        _plain_alert("1797340361.1", "HighCPUUsage", "High CPU usage on 192.0.2.10:9100"),
        _plain_alert("1797340362.1", "HighCPUUsage", "High CPU usage on 192.0.2.11:9100"),
        _plain_alert("1797318508.1", "InstanceDown", "Instance incidentflow-worker-1 is down"),
        _plain_alert("1797318509.1", "InstanceDown", "Instance incidentflow-worker-2 is down"),
    ]
    alerts = [
        slack_alerts._parse_alert_message(
            message=message,
            channel_id="C1",
            channel_name="alerts",
            permalink=None,
            include_raw=False,
        )
        for message in texts
    ]
    fingerprints = {alert.fingerprint for alert in alerts if alert is not None}

    assert len(fingerprints) == 4
    assert alerts[2] is not None and alerts[2].labels.get("node") == "incidentflow-worker-1"
    assert all("192.0.2" not in (alert.fingerprint or "") for alert in alerts if alert)
