from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from mpilot.acquisition.config import Settings
from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.services.metadata_cache import MetadataCache
from mpilot.acquisition.services.imdb_episodes import resolve_imdb_seasons
from mpilot.acquisition.services.wikidata import resolve_imdb_metadata


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def run(coroutine):
    return asyncio.run(coroutine)


def test_ttl_boundary_expires_at_exact_deadline():
    clock = Clock()
    cache = MetadataCache(clock=clock)
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        return {"value": calls}

    async def exercise():
        assert await cache.get_or_load("metadata", "one", load, ttl_seconds=10, capacity=4) == {"value": 1}
        clock.advance(9.999)
        assert await cache.get_or_load("metadata", "one", load, ttl_seconds=10, capacity=4) == {"value": 1}
        clock.advance(0.001)
        assert await cache.get_or_load("metadata", "one", load, ttl_seconds=10, capacity=4) == {"value": 2}

    run(exercise())
    assert calls == 2


def test_capacity_eviction_is_lru():
    cache = MetadataCache()
    calls: list[str] = []

    async def load(key: str):
        calls.append(key)
        return {"key": key}

    async def exercise():
        for key in ("a", "b"):
            await cache.get_or_load("metadata", key, lambda key=key: load(key), ttl_seconds=60, capacity=2)
            await asyncio.sleep(0)
        await cache.get_or_load("metadata", "a", lambda: load("a"), ttl_seconds=60, capacity=2)
        await asyncio.sleep(0)
        await cache.get_or_load("metadata", "c", lambda: load("c"), ttl_seconds=60, capacity=2)
        await asyncio.sleep(0)
        await cache.get_or_load("metadata", "b", lambda: load("b"), ttl_seconds=60, capacity=2)

    run(exercise())
    assert calls == ["a", "b", "c", "b"]


def test_concurrent_callers_share_one_loader_and_receive_copies():
    cache = MetadataCache()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return {"aliases": ["one"]}

    async def exercise():
        tasks = [
            asyncio.create_task(
                cache.get_or_load("metadata", "same", load, ttl_seconds=60, capacity=4)
            )
            for _ in range(3)
        ]
        await started.wait()
        release.set()
        values = await asyncio.gather(*tasks)
        values[0]["aliases"].append("mutated")
        assert values[1] == {"aliases": ["one"]}
        assert values[2] == {"aliases": ["one"]}

    run(exercise())
    assert calls == 1


def test_cancelled_owner_does_not_cancel_shared_loader():
    cache = MetadataCache()
    started = asyncio.Event()
    release = asyncio.Event()

    async def load():
        started.set()
        await release.wait()
        return {"value": "ready"}

    async def exercise():
        owner = asyncio.create_task(cache.get_or_load("metadata", "cancel-owner", load, ttl_seconds=60, capacity=4))
        await started.wait()
        waiter = asyncio.create_task(
            cache.get_or_load("metadata", "cancel-owner", load, ttl_seconds=60, capacity=4)
        )
        await asyncio.sleep(0)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        release.set()
        assert await waiter == {"value": "ready"}

    run(exercise())


def test_cancelled_waiter_does_not_cancel_owner_or_cache():
    cache = MetadataCache()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return {"value": "ready"}

    async def exercise():
        owner = asyncio.create_task(cache.get_or_load("metadata", "cancel-waiter", load, ttl_seconds=60, capacity=4))
        await started.wait()
        waiter = asyncio.create_task(
            cache.get_or_load("metadata", "cancel-waiter", load, ttl_seconds=60, capacity=4)
        )
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        assert await owner == {"value": "ready"}
        assert await cache.get_or_load("metadata", "cancel-waiter", load, ttl_seconds=60, capacity=4) == {
            "value": "ready"
        }

    run(exercise())
    assert calls == 1


def test_failed_loader_is_removed_and_can_retry():
    cache = MetadataCache()
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise UpstreamServiceError("temporary")
        return {"value": "recovered"}

    async def exercise():
        with pytest.raises(UpstreamServiceError, match="temporary"):
            await cache.get_or_load("metadata", "retry", load, ttl_seconds=60, capacity=4)
        await asyncio.sleep(0)
        assert await cache.get_or_load("metadata", "retry", load, ttl_seconds=60, capacity=4) == {
            "value": "recovered"
        }

    run(exercise())
    assert calls == 2


def test_independent_keys_run_in_parallel():
    cache = MetadataCache()
    started: list[str] = []
    release = asyncio.Event()

    async def load(key: str):
        started.append(key)
        await release.wait()
        return {"key": key}

    async def exercise():
        tasks = [
            asyncio.create_task(
                cache.get_or_load("metadata", key, lambda key=key: load(key), ttl_seconds=60, capacity=4)
            )
            for key in ("a", "b")
        ]
        while len(started) < 2:
            await asyncio.sleep(0)
        release.set()
        assert await asyncio.gather(*tasks) == [{"key": "a"}, {"key": "b"}]

    run(exercise())
    assert sorted(started) == ["a", "b"]


def test_cache_result_is_copy_for_sequential_metadata_calls(monkeypatch):
    from mpilot.acquisition.services import wikidata

    calls = 0
    settings = SimpleNamespace(
        metadata_cache_ttl_seconds=60,
        metadata_cache_capacity=4,
    )

    async def uncached(imdb_id, _settings):
        nonlocal calls
        calls += 1
        return {"imdb_id": imdb_id, "title_aliases": ["Alias"]}

    monkeypatch.setattr(wikidata, "_resolve_imdb_metadata_uncached", uncached)

    async def exercise():
        first = await resolve_imdb_metadata("TT9100999", settings)
        first["title_aliases"].append("changed")
        second = await resolve_imdb_metadata("tt9100999", settings)
        assert second == {"imdb_id": "tt9100999", "title_aliases": ["Alias"]}

    run(exercise())
    assert calls == 1


def test_empty_season_response_is_not_cached_after_upstream_recovers(monkeypatch):
    calls: list[httpx.Request] = []
    original_client = httpx.AsyncClient

    async def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(200, json={"errors": [{"message": "temporary"}]})
        return httpx.Response(
            200,
            json={
                "data": {
                    "title": {
                        "id": "tt9400080",
                        "episodes": {"seasons": [{"number": 1}, {"number": 2}]},
                    }
                }
            },
        )

    class Client(original_client):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    settings = Settings(
        prowlarr_url="http://unused.invalid",
        prowlarr_download_url=None,
        prowlarr_api_key="fake",
        qbit_url="http://unused.invalid",
        qbit_username="fake",
        qbit_password="fake",
    )

    async def exercise():
        assert await resolve_imdb_seasons("tt9400080", settings) == []
        assert await resolve_imdb_seasons("tt9400080", settings) == [1, 2]
        assert await resolve_imdb_seasons("tt9400080", settings) == [1, 2]

    run(exercise())
    assert len(calls) == 2
