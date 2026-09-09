from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from mpilot.acquisition.http import HttpClientPool, http_client, http_client_pool_lifespan
from mpilot.api.options import manual_result_limit


def test_pool_reuses_transport_and_isolates_cookie_jars_between_operations():
    async def scenario() -> None:
        seen_cookies: list[str | None] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen_cookies.append(request.headers.get("cookie"))
            if request.url.path == "/set":
                return httpx.Response(
                    302,
                    headers={"location": "/echo", "set-cookie": "operation=one; Path=/"},
                    request=request,
                )
            return httpx.Response(200, request=request)

        transport = httpx.MockTransport(handler)
        pool = HttpClientPool(max_transports=1)
        async with http_client_pool_lifespan(pool):
            async with http_client(
                transport=transport,
                follow_redirects=True,
                pool=pool,
            ) as client:
                response = await client.get("https://fixture.test/set")
                assert response.status_code == 200
            async with http_client(transport=transport, pool=pool) as client:
                response = await client.get("https://fixture.test/echo")
                assert response.status_code == 200
            assert pool.transport_count == 1

        assert seen_cookies == [None, "operation=one", None]
        assert pool.closed
        assert pool.transport_count == 0

    asyncio.run(scenario())


def test_pool_rejects_use_from_a_different_event_loop():
    pool = HttpClientPool()

    async def bind_pool() -> None:
        async with http_client_pool_lifespan(pool):
            return None

    asyncio.run(bind_pool())

    async def use_pool() -> None:
        async with http_client_pool_lifespan(pool):
            return None

    with pytest.raises(RuntimeError, match="different event loop"):
        asyncio.run(use_pool())


def test_manual_result_limit_uses_default_for_non_positive_values():
    assert manual_result_limit(SimpleNamespace(manual_result_limit=0)) == 4
    assert manual_result_limit(SimpleNamespace(manual_result_limit=-2)) == 4
    assert manual_result_limit(SimpleNamespace(manual_result_limit=12)) == 10
