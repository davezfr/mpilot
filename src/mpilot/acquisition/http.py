"""Lifecycle-aware sharing for outbound :mod:`httpx` transports.

Acquisition services perform several requests during one search.  Constructing
an ``AsyncClient`` for every request throws away the TCP connection pool.  The
application owns one :class:`HttpClientPool` for its async lifetime; service
calls borrow short-lived clients backed by transports owned by that pool.

Clients are intentionally short-lived.  Their cookie jars and request
headers therefore cannot leak between callers, while a redirect chain still
uses one client and keeps its cookies for the duration of that operation.  A
pool is bound to one event loop and refuses use from another loop.  Callers
outside an application scope retain the old one-request client behavior.
"""

from __future__ import annotations

import asyncio
import threading
import weakref
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx
from httpx import _utils as httpx_utils


_CURRENT_POOL: ContextVar[HttpClientPool | None] = ContextVar("mpilot_http_client_pool", default=None)
_ACTIVE_POOLS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, HttpClientPool] = (
    weakref.WeakKeyDictionary()
)
_ACTIVE_POOLS_LOCK = threading.Lock()
# Pinned to httpx 0.28.1: this is the same environment proxy mapping used by
# AsyncClient, retained here because pooled transports must mount it once.
_HTTPX_ENVIRONMENT_PROXIES = httpx_utils.get_environment_proxies


@dataclass(frozen=True)
class _TransportKey:
    """Identify an injected transport without retaining user request state."""

    identity: Any


class _NonClosingTransport(httpx.AsyncBaseTransport):
    """Let a borrowed client close without closing its pool-owned transport."""

    def __init__(self, transport: httpx.AsyncBaseTransport) -> None:
        self.transport = transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self.transport.handle_async_request(request)

    async def aclose(self) -> None:
        # The owning HttpClientPool closes the underlying transport.
        return None


def _client_kwargs(
    *,
    base_url: str | None,
    timeout: Any,
    headers: Mapping[str, str] | None,
    follow_redirects: bool | None,
    trust_env: bool,
    transport: httpx.AsyncBaseTransport | httpx.BaseTransport | None,
    mounts: Mapping[str, httpx.AsyncBaseTransport | None] | None = None,
) -> dict[str, Any]:
    """Build client options while preserving default/omitted arguments."""
    kwargs: dict[str, Any] = {"timeout": timeout}
    if base_url:
        kwargs["base_url"] = base_url
    if headers:
        kwargs["headers"] = dict(headers)
    if follow_redirects is not None:
        kwargs["follow_redirects"] = follow_redirects
    if not trust_env:
        kwargs["trust_env"] = False
    if transport is not None:
        kwargs["transport"] = transport
    if mounts:
        kwargs["mounts"] = dict(mounts)
    return kwargs


def _active_pool_for_loop(loop: asyncio.AbstractEventLoop) -> HttpClientPool | None:
    with _ACTIVE_POOLS_LOCK:
        pool = _ACTIVE_POOLS.get(loop)
        if pool is not None and pool.closed:
            if _ACTIVE_POOLS.get(loop) is pool:
                _ACTIVE_POOLS.pop(loop, None)
            return None
        return pool


def _set_active_pool(loop: asyncio.AbstractEventLoop, pool: HttpClientPool) -> HttpClientPool | None:
    with _ACTIVE_POOLS_LOCK:
        previous = _ACTIVE_POOLS.get(loop)
        _ACTIVE_POOLS[loop] = pool
        return previous


def _restore_active_pool(
    loop: asyncio.AbstractEventLoop,
    pool: HttpClientPool,
    previous: HttpClientPool | None,
) -> None:
    with _ACTIVE_POOLS_LOCK:
        if _ACTIVE_POOLS.get(loop) is not pool:
            return
        if previous is None or previous.closed:
            _ACTIVE_POOLS.pop(loop, None)
        else:
            _ACTIVE_POOLS[loop] = previous


class HttpClientPool:
    """Own shared transports for one service lifetime.

    ``max_transports`` bounds configuration churn.  The normal deployment
    uses one default transport plus at most a few explicitly injected test or
    connector transports.  A new configuration after the bound is rejected
    instead of silently accumulating idle pools.
    """

    def __init__(self, *, max_transports: int = 16) -> None:
        if max_transports < 1:
            raise ValueError("max_transports must be positive")
        self.max_transports = max_transports
        self._loop: asyncio.AbstractEventLoop | None = None
        self._transports: dict[_TransportKey, httpx.AsyncBaseTransport] = {}
        self._closed = False
        self._borrowers = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._close_task: asyncio.Task[None] | None = None
        self._close_errors: list[BaseException] = []
        self._state_lock = threading.Lock()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def close_errors(self) -> tuple[BaseException, ...]:
        return tuple(self._close_errors)

    @property
    def client_count(self) -> int:
        """Return the number of live transports for the current pool loop."""
        return len(self._transports)

    @property
    def transport_count(self) -> int:
        return len(self._transports)

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        with self._state_lock:
            if self._loop is None:
                self._loop = loop
            elif self._loop is not loop:
                raise RuntimeError("HTTP client pool cannot be used from a different event loop")
        return loop

    @contextmanager
    def scope(self) -> Any:
        """Register this pool for the current loop and task context."""
        loop = self._ensure_loop()
        previous = _set_active_pool(loop, self)
        token = _CURRENT_POOL.set(self)
        try:
            yield self
        finally:
            _CURRENT_POOL.reset(token)
            _restore_active_pool(loop, self, previous)

    def _transport_key(
        self,
        transport: httpx.AsyncBaseTransport | httpx.BaseTransport | None,
        *,
        proxy: httpx.Proxy | None = None,
        trust_env: bool = True,
    ) -> _TransportKey:
        if transport is not None:
            return _TransportKey(("injected", id(transport)))
        if proxy is not None:
            return _TransportKey(("proxy", str(proxy.url), repr(proxy.raw_auth), trust_env))
        return _TransportKey(("direct", trust_env))

    def _get_or_create_transport(
        self,
        transport: httpx.AsyncBaseTransport | httpx.BaseTransport | None,
        *,
        proxy: httpx.Proxy | None = None,
        trust_env: bool = True,
    ) -> httpx.AsyncBaseTransport:
        key = self._transport_key(transport, proxy=proxy, trust_env=trust_env)
        existing = self._transports.get(key)
        if existing is not None:
            return existing
        if len(self._transports) >= self.max_transports:
            raise RuntimeError("HTTP client pool transport limit reached")
        if transport is None:
            created = httpx.AsyncHTTPTransport(proxy=proxy, trust_env=trust_env)
        elif isinstance(transport, httpx.AsyncBaseTransport):
            created = transport
        else:
            raise TypeError("an AsyncClient requires an async httpx transport")
        self._transports[key] = created
        return created

    async def _close_client(self, client: Any) -> None:
        close = getattr(client, "aclose", None)
        if close is None:
            return
        result = close()
        if hasattr(result, "__await__"):
            await result

    @asynccontextmanager
    async def borrow(
        self,
        *,
        base_url: str | None = None,
        timeout: Any = 30.0,
        headers: Mapping[str, str] | None = None,
        follow_redirects: bool | None = None,
        trust_env: bool = True,
        transport: httpx.AsyncBaseTransport | httpx.BaseTransport | None = None,
    ) -> AsyncIterator[httpx.AsyncClient]:
        self._ensure_loop()
        if self._closed:
            raise RuntimeError("HTTP client pool is closed")

        shared_transport = self._get_or_create_transport(transport, trust_env=trust_env)
        mounts: dict[str, httpx.AsyncBaseTransport | None] = {}
        if transport is None and trust_env:
            # AsyncClient normally resolves HTTP(S)_PROXY and NO_PROXY itself.
            # Because the pool supplies a shared transport, ask httpx for the
            # same proxy map and mount shared proxy transports explicitly.
            proxy_map = _HTTPX_ENVIRONMENT_PROXIES()
            for pattern, proxy in proxy_map.items():
                if proxy is None:
                    mounts[pattern] = None
                else:
                    proxy = proxy if isinstance(proxy, httpx.Proxy) else httpx.Proxy(proxy)
                    proxy_transport = self._get_or_create_transport(
                        None,
                        proxy=proxy,
                        trust_env=trust_env,
                    )
                    mounts[pattern] = _NonClosingTransport(proxy_transport)
        self._borrowers += 1
        self._idle.clear()
        client: Any = None
        try:
            client = httpx.AsyncClient(
                **_client_kwargs(
                    base_url=base_url,
                    timeout=timeout,
                    headers=headers,
                    follow_redirects=follow_redirects,
                    trust_env=trust_env,
                    transport=_NonClosingTransport(shared_transport),
                    mounts=mounts,
                )
            )
            yield client
        finally:
            if client is not None:
                try:
                    await self._close_client(client)
                except Exception as exc:
                    self._close_errors.append(exc)
            self._borrowers = max(self._borrowers - 1, 0)
            if self._borrowers == 0:
                self._idle.set()

    async def _close_impl(self) -> None:
        await self._idle.wait()
        transports = list(self._transports.values())
        self._transports.clear()
        results = await asyncio.gather(
            *(self._close_client(transport) for transport in transports),
            return_exceptions=True,
        )
        self._close_errors.extend(result for result in results if isinstance(result, BaseException))

    async def aclose(self) -> None:
        """Close all transports after active borrowers have returned."""
        self._ensure_loop()
        with self._state_lock:
            if self._close_task is None:
                self._closed = True
                self._close_task = asyncio.create_task(self._close_impl())
            close_task = self._close_task
        try:
            await asyncio.shield(close_task)
        except asyncio.CancelledError:
            # Keep shutdown deterministic even if the enclosing server task is
            # cancelled: wait for the shielded close before propagating it.
            await asyncio.shield(close_task)
            raise


def current_http_client_pool() -> HttpClientPool | None:
    """Return the active pool visible to this task and its current loop."""
    pool = _CURRENT_POOL.get()
    if pool is not None and not pool.closed:
        return pool
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    return _active_pool_for_loop(loop)


@asynccontextmanager
async def http_client_pool_lifespan(pool: HttpClientPool | None = None) -> AsyncIterator[HttpClientPool]:
    """Create, register, and close a pool around one async application scope."""
    owned_pool = pool or HttpClientPool()
    with owned_pool.scope():
        try:
            yield owned_pool
        finally:
            await owned_pool.aclose()


@asynccontextmanager
async def http_client(
    *,
    base_url: str | None = None,
    timeout: Any = 30.0,
    headers: Mapping[str, str] | None = None,
    follow_redirects: bool | None = None,
    trust_env: bool = True,
    transport: httpx.AsyncBaseTransport | httpx.BaseTransport | None = None,
    pool: HttpClientPool | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    """Borrow a pooled client or create a one-request fallback client."""
    active_pool = pool or current_http_client_pool()
    if active_pool is not None:
        async with active_pool.borrow(
            base_url=base_url,
            timeout=timeout,
            headers=headers,
            follow_redirects=follow_redirects,
            trust_env=trust_env,
            transport=transport,
        ) as client:
            yield client
        return

    async with httpx.AsyncClient(
        **_client_kwargs(
            base_url=base_url,
            timeout=timeout,
            headers=headers,
            follow_redirects=follow_redirects,
            trust_env=trust_env,
            transport=transport,
        )
    ) as client:
        yield client


@contextmanager
def bind_http_client_pool(pool: HttpClientPool) -> Any:
    """Bind an already-owned pool for a CLI or other async command scope."""
    with pool.scope():
        yield pool


__all__ = [
    "HttpClientPool",
    "bind_http_client_pool",
    "current_http_client_pool",
    "http_client",
    "http_client_pool_lifespan",
]
