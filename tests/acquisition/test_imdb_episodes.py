from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.services.imdb_episodes import resolve_imdb_seasons


def _settings():
    return SimpleNamespace(request_timeout_seconds=30)


def test_imdb_seasons_returns_sorted_positive_known_seasons(monkeypatch):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "data": {
                    "title": {
                        "id": "tt22202452",
                        "episodes": {
                            "seasons": [
                                {"number": 2},
                                {"number": 1},
                                {"number": 0},
                                {"number": 2},
                                {"number": "unknown"},
                            ]
                        },
                    }
                }
            },
        )

    class FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("mpilot.acquisition.services.imdb_episodes.httpx.AsyncClient", FakeAsyncClient)

    assert asyncio.run(resolve_imdb_seasons("TT22202452", _settings())) == [1, 2]
    assert requests[0].url == "https://api.graphql.imdb.com/"
    assert requests[0].headers["origin"] == "https://www.imdb.com"
    assert requests[0].headers["referer"].endswith("/title/tt22202452/episodes/")
    assert requests[0].read()


def test_imdb_seasons_rejects_mismatched_title_identity(monkeypatch):
    payload = {
        "data": {
            "title": {
                "id": "tt99999999",
                "episodes": {"seasons": [{"number": 1}]},
            }
        }
    }

    class FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(
                transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
                **kwargs,
            )

    monkeypatch.setattr("mpilot.acquisition.services.imdb_episodes.httpx.AsyncClient", FakeAsyncClient)

    assert asyncio.run(resolve_imdb_seasons("tt22202452", _settings())) == []


def test_imdb_seasons_surfaces_upstream_failure(monkeypatch):
    class FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(
                transport=httpx.MockTransport(lambda request: httpx.Response(403)),
                **kwargs,
            )

    monkeypatch.setattr("mpilot.acquisition.services.imdb_episodes.httpx.AsyncClient", FakeAsyncClient)

    with pytest.raises(UpstreamServiceError, match="IMDb season lookup failed with HTTP 403"):
        asyncio.run(resolve_imdb_seasons("tt22202452", _settings()))
