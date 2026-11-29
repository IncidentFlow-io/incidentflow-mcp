"""Typing bridge for redis-py's asyncio client.

redis-py annotates commands as ``Awaitable[T] | T`` because one class serves both
the sync and async clients. With ``redis.asyncio`` the value is always awaitable;
this helper narrows the type for mypy without ``type: ignore`` comments.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable


async def resolve[T](value: Awaitable[T] | T) -> T:
    if inspect.isawaitable(value):
        return await value
    return value
