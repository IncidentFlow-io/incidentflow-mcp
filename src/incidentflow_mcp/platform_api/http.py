"""Shared HTTP settings for short-lived platform-api clients."""

from __future__ import annotations

import ssl
from functools import lru_cache

import httpx


@lru_cache(maxsize=1)
def shared_ssl_context() -> ssl.SSLContext:
    """httpx's default TLS context, built once.

    Every ``httpx.AsyncClient()`` otherwise re-reads the CA bundle, which blocks the
    event loop for several milliseconds per platform call.
    """
    return httpx.create_ssl_context()
