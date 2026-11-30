"""Passwords in Redis URLs must be redacted for both redis:// and rediss:// (TLS)."""

import pytest

from incidentflow_mcp import logging_config
from incidentflow_mcp.mcp.services import kubernetes_analysis


@pytest.mark.parametrize(
    "redact",
    [logging_config._redact_sensitive_text, kubernetes_analysis._redact_sensitive_text],
)
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "redis_url=redis://:s3cret@redis-master:6379/0",
            "redis_url=redis://***@redis-master:6379/0",
        ),
        (
            "redis_url=rediss://:s3cret@redis-master.redis.svc.cluster.local:6380/0"
            "?ssl_cert_reqs=required",
            "redis_url=rediss://***@redis-master.redis.svc.cluster.local:6380/0"
            "?ssl_cert_reqs=required",
        ),
    ],
)
def test_redis_url_password_is_redacted(redact, raw, expected):
    assert redact(raw) == expected
    assert "s3cret" not in redact(raw)
