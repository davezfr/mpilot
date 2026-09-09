"""Small, best-effort telemetry for acquisition search requests.

The acquisition API fans out across metadata providers and indexers.  This
module keeps a request-local counter so those calls can be correlated without
putting user supplied text or private URLs into logs.  It deliberately has no
dependency on FastAPI or the rest of the acquisition stack, which also makes
it safe to use from lower-level services and tests.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, Callable, Iterator, TypeVar


logger = logging.getLogger("mpilot.acquisition.telemetry")

_CURRENT_TELEMETRY: ContextVar["SearchTelemetry | None"] = ContextVar(
    "mpilot_search_telemetry",
    default=None,
)

_F = TypeVar("_F", bound=Callable[..., Any])


@dataclass
class _StageStats:
    duration_ns: int = 0
    upstream_duration_ns: int = 0
    upstream_requests: int = 0
    upstream_failures: int = 0


@dataclass
class SearchTelemetry:
    """Mutable counters for one API search request.

    The object is intentionally shared by child tasks created with
    ``asyncio.gather``.  ContextVar propagation gives each child the same
    object, so parallel indexer branches still contribute to one request
    record.
    """

    operation: str
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started_ns: int = field(default_factory=time.perf_counter_ns)
    finished_ns: int | None = None
    status: str = "running"
    upstream_requests: int = 0
    upstream_failures: int = 0
    _stages: dict[str, _StageStats] = field(default_factory=dict, repr=False)
    _providers: dict[str, dict[str, int]] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(int)),
        repr=False,
    )
    _cache_events: dict[str, dict[str, int]] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(int)),
        repr=False,
    )

    def record_phase(self, stage: str, duration_ns: int) -> None:
        try:
            stats = self._stages.setdefault(stage, _StageStats())
            stats.duration_ns += max(0, int(duration_ns))
        except Exception:
            # Telemetry must never change the search result.
            return

    def record_upstream(
        self,
        stage: str,
        provider: str,
        operation: str,
        duration_ns: int,
        *,
        failed: bool = False,
    ) -> None:
        try:
            stats = self._stages.setdefault(stage, _StageStats())
            stats.upstream_duration_ns += max(0, int(duration_ns))
            stats.upstream_requests += 1
            if failed:
                stats.upstream_failures += 1
            self.upstream_requests += 1
            if failed:
                self.upstream_failures += 1
            provider_key = f"{provider}.{operation}"
            self._providers[stage][provider_key] += 1
            if self.finished_ns is not None:
                _log_late_upstream(self, stage, provider, operation, failed=failed)
        except Exception:
            return

    def record_cache(self, cache_kind: str, event: str) -> None:
        try:
            self._cache_events[cache_kind][event] += 1
        except Exception:
            return

    def finish(self, status: str = "ok") -> None:
        if self.finished_ns is not None:
            return
        try:
            self.status = status
            self.finished_ns = time.perf_counter_ns()
            _log_finished(self)
        except Exception:
            # Logging and serialization are deliberately best effort.
            return

    def snapshot(self) -> dict[str, Any]:
        finished_ns = self.finished_ns or time.perf_counter_ns()
        stages = {
            name: {
                "duration_ms": _milliseconds(stats.duration_ns),
                "upstream_duration_ms": _milliseconds(stats.upstream_duration_ns),
                "upstream_requests": stats.upstream_requests,
                "upstream_failures": stats.upstream_failures,
            }
            for name, stats in sorted(self._stages.items())
        }
        providers = {
            stage: dict(sorted(calls.items()))
            for stage, calls in sorted(self._providers.items())
        }
        cache = {
            kind: dict(sorted(events.items()))
            for kind, events in sorted(self._cache_events.items())
        }
        return {
            "event": "search_request_completed",
            "request_id": self.request_id,
            "operation": self.operation,
            "status": self.status,
            "duration_ms": _milliseconds(finished_ns - self.started_ns),
            "upstream_requests": self.upstream_requests,
            "upstream_failures": self.upstream_failures,
            "stages": stages,
            "upstream_calls": providers,
            "cache": cache,
        }


def _milliseconds(duration_ns: int) -> float:
    return round(max(0, duration_ns) / 1_000_000, 3)


def current_search_telemetry() -> SearchTelemetry | None:
    """Return the request-local telemetry object, if one is active."""

    return _CURRENT_TELEMETRY.get()


@contextmanager
def search_request(operation: str) -> Iterator[SearchTelemetry]:
    """Start a request-local telemetry scope and emit one completion event."""

    telemetry = SearchTelemetry(operation=operation)
    token = _CURRENT_TELEMETRY.set(telemetry)
    try:
        yield telemetry
    except BaseException:
        telemetry.finish("error")
        raise
    else:
        telemetry.finish("ok")
    finally:
        _CURRENT_TELEMETRY.reset(token)


@contextmanager
def search_phase(stage: str) -> Iterator[None]:
    """Measure a logical phase without requiring an async context manager."""

    telemetry = current_search_telemetry()
    if telemetry is None:
        yield
        return
    started_ns = time.perf_counter_ns()
    try:
        yield
    finally:
        telemetry.record_phase(stage, time.perf_counter_ns() - started_ns)


@contextmanager
def upstream_call(
    stage: str,
    provider: str,
    operation: str,
    *,
    ignore_exceptions: tuple[type[BaseException], ...] = (),
) -> Iterator[None]:
    """Count one actual outbound request attempt and measure its duration."""

    telemetry = current_search_telemetry()
    if telemetry is None:
        yield
        return
    started_ns = time.perf_counter_ns()
    failed = False
    try:
        yield
    except BaseException as exc:
        failed = not isinstance(exc, ignore_exceptions)
        raise
    finally:
        telemetry.record_upstream(
            stage,
            provider,
            operation,
            time.perf_counter_ns() - started_ns,
            failed=failed,
        )


def track_search_request(operation: str) -> Callable[[_F], _F]:
    """Decorate an async API handler with a request telemetry scope."""

    def decorator(function: _F) -> _F:
        @wraps(function)
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            with search_request(operation):
                return await function(*args, **kwargs)

        return wrapped  # type: ignore[return-value]

    return decorator


def _log_finished(telemetry: SearchTelemetry) -> None:
    # JSON gives log collectors stable field names and sorted nested keys.  No
    # caller-controlled input is placed in this payload.
    logger.info("search_telemetry %s", json.dumps(telemetry.snapshot(), sort_keys=True, separators=(",", ":")))


def _log_late_upstream(
    telemetry: SearchTelemetry,
    stage: str,
    provider: str,
    operation: str,
    *,
    failed: bool,
) -> None:
    """Report a shared request that outlived its initiating API task."""
    logger.info(
        "search_telemetry %s",
        json.dumps(
            {
                "event": "search_request_late_upstream",
                "request_id": telemetry.request_id,
                "stage": stage,
                "provider": provider,
                "operation": operation,
                "failed": failed,
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
    )
