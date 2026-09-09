"""Bounded, short-lived caches for public IMDb metadata.

Only successful metadata values are retained.  In-flight work is stored per
running event loop and is always removed when its task finishes, so a task
created by one ``asyncio.run`` call cannot be awaited from another loop.  The
result cache itself contains plain copied values and is safe to reuse across
event loops.
"""

from __future__ import annotations

import asyncio
import copy
import time
import weakref
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from threading import RLock
from typing import Any, Awaitable, Callable, TypeVar

from mpilot.acquisition.services.telemetry import current_search_telemetry


_T = TypeVar("_T")
_Loader = Callable[[], Awaitable[_T]]

METADATA_CACHE_KIND = "metadata"
SEASONS_CACHE_KIND = "seasons"


@dataclass
class _CacheEntry:
    expires_at: float
    value: Any


class MetadataCache:
    """A per-process LRU/TTL cache with cancellation-safe request coalescing."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = RLock()
        self._entries: dict[str, OrderedDict[str, _CacheEntry]] = {
            METADATA_CACHE_KIND: OrderedDict(),
            SEASONS_CACHE_KIND: OrderedDict(),
        }
        self._events: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self._inflight: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop,
            dict[tuple[str, str], asyncio.Task[Any]],
        ] = weakref.WeakKeyDictionary()

    async def get_or_load(
        self,
        kind: str,
        key: str,
        loader: _Loader[_T],
        *,
        ttl_seconds: float,
        capacity: int,
    ) -> _T:
        """Return a cached value or coalesce callers onto one loader task.

        ``ttl_seconds <= 0`` or ``capacity <= 0`` disables both caching and
        coalescing for this call.  The latter keeps the setting an explicit
        emergency off switch and avoids retaining any work when disabled.
        """

        if ttl_seconds <= 0 or capacity <= 0:
            return await loader()

        loop = asyncio.get_running_loop()
        normalized_kind = str(kind)
        normalized_key = str(key)
        inflight_key = (normalized_kind, normalized_key)
        with self._lock:
            entries = self._entries.setdefault(normalized_kind, OrderedDict())
            now = self._clock()
            entry = entries.get(normalized_key)
            if entry is not None:
                if now < entry.expires_at:
                    entries.move_to_end(normalized_key)
                    self._record_event(normalized_kind, "hit")
                    return copy.deepcopy(entry.value)
                entries.pop(normalized_key, None)

            self._record_event(normalized_kind, "miss")
            loop_inflight = self._inflight.setdefault(loop, {})
            task = loop_inflight.get(inflight_key)
            if task is None:
                task = loop.create_task(loader())
                loop_inflight[inflight_key] = task
                task.add_done_callback(
                    lambda finished, *, _loop=loop, _key=inflight_key, _kind=normalized_kind, _ttl=ttl_seconds, _capacity=capacity: self._complete(
                        _loop,
                        _key,
                        _kind,
                        _ttl,
                        _capacity,
                        finished,
                    )
                )
            else:
                self._record_event(normalized_kind, "coalesced")

        # A caller timing out or disconnecting must not cancel work shared by
        # other callers.  The task callback removes failed/cancelled work.
        # Every caller receives its own mutable result, including concurrent
        # waiters that share the same loader task.
        return copy.deepcopy(await asyncio.shield(task))

    def clear(self) -> None:
        """Clear completed values and aggregate counters.

        Active shared tasks are intentionally left alone; canceling them here
        would violate the coalescing contract for callers that are still
        waiting.
        """

        with self._lock:
            for entries in self._entries.values():
                entries.clear()
            self._events.clear()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "entries": {kind: len(entries) for kind, entries in sorted(self._entries.items())},
                "inflight": sum(len(tasks) for tasks in self._inflight.values()),
                "events": {
                    kind: dict(sorted(events.items()))
                    for kind, events in sorted(self._events.items())
                },
            }

    def _complete(
        self,
        loop: asyncio.AbstractEventLoop,
        inflight_key: tuple[str, str],
        kind: str,
        ttl_seconds: float,
        capacity: int,
        task: asyncio.Task[Any],
    ) -> None:
        with self._lock:
            loop_inflight = self._inflight.get(loop)
            if loop_inflight is not None and loop_inflight.get(inflight_key) is task:
                loop_inflight.pop(inflight_key, None)
                if not loop_inflight:
                    self._inflight.pop(loop, None)

            if task.cancelled():
                return
            try:
                value = task.result()
            except BaseException:
                # Reading the exception prevents an unhandled-task warning. A
                # failed lookup is never inserted into the cache.
                return
            if value is None or _is_empty_result(value):
                return

            entries = self._entries.setdefault(kind, OrderedDict())
            entries[inflight_key[1]] = _CacheEntry(
                expires_at=self._clock() + max(0.0, float(ttl_seconds)),
                value=copy.deepcopy(value),
            )
            entries.move_to_end(inflight_key[1])
            while len(entries) > capacity:
                entries.popitem(last=False)

    def _record_event(self, kind: str, event: str) -> None:
        self._events[kind][event] += 1
        telemetry = current_search_telemetry()
        if telemetry is not None:
            telemetry.record_cache(kind, event)


def _is_empty_result(value: Any) -> bool:
    """Treat empty parsed metadata as a miss so transient upstream gaps recover."""
    return isinstance(value, (list, dict, set, tuple)) and not value


metadata_cache = MetadataCache()


def get_metadata_cache() -> MetadataCache:
    """Return the process-wide metadata cache used by acquisition services."""

    return metadata_cache


def clear_metadata_cache() -> None:
    """Clear cached public metadata without canceling shared in-flight work."""

    metadata_cache.clear()


def metadata_cache_snapshot() -> dict[str, Any]:
    """Return cache sizes and hit/miss/coalescing counters for diagnostics."""

    return metadata_cache.snapshot()
