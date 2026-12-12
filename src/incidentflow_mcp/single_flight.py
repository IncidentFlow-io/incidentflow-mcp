"""Share one in-flight fetch between concurrent callers of the same key."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable
from typing import Any


class SingleFlight[T]:
    """Coalesce concurrent identical reads; nothing is kept once the fetch ends.

    Short caches do not help a burst of parallel tool calls: every call misses at
    the same moment and repeats the same upstream request. A cancelled caller does
    not cancel the fetch the others wait for. Errors reach every waiter.
    """

    def __init__(self) -> None:
        self._tasks: dict[Hashable, asyncio.Task[T]] = {}

    async def run(self, key: Hashable, fetch: Callable[[], Awaitable[T]]) -> T:
        task = self._tasks.get(key)
        if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():

            async def call() -> T:
                return await fetch()

            task = asyncio.create_task(call())
            self._tasks[key] = task
            task.add_done_callback(lambda done: self._forget(key, done))
        return await asyncio.shield(task)

    def _forget(self, key: Hashable, task: asyncio.Task[Any]) -> None:
        if self._tasks.get(key) is task:
            del self._tasks[key]
        if not task.cancelled():
            task.exception()  # mark as retrieved even if every waiter was cancelled
