from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.services.imdb_suggestions import (
    search_imdb_keyword_candidates,
    search_imdb_title_candidates,
)


def _settings():
    return SimpleNamespace(request_timeout_seconds=30)


def test_imdb_suggestions_keep_exact_title_and_year(monkeypatch):
    payload = {
        "d": [
            {"id": "tt32093575", "l": "Scary Movie", "qid": "movie", "y": 2026},
            {"id": "tt0175142", "l": "Scary Movie", "qid": "movie", "y": 2000},
            {"id": "tt0257106", "l": "Scary Movie 2", "qid": "movie", "y": 2001},
        ]
    }
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(200, json=payload)

    class FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("mpilot.acquisition.services.imdb_suggestions.httpx.AsyncClient", FakeAsyncClient)

    result = asyncio.run(search_imdb_title_candidates("Scary Movie", _settings(), year=2026))

    assert result == [
        {
            "title": "Scary Movie",
            "year": 2026,
            "imdb_id": "tt32093575",
            "wikidata_qid": None,
            "media_type": "movie",
        }
    ]
    assert requests == ["https://v2.sg.media-imdb.com/suggestion/x/Scary%20Movie.json"]


def test_imdb_suggestions_support_tv_series_and_reject_episodes(monkeypatch):
    payload = {
        "d": [
            {"id": "tt1000001", "l": "Example Show", "qid": "tvSeries", "y": 2025},
            {"id": "tt1000002", "l": "Example Show", "qid": "tvEpisode", "y": 2025},
        ]
    }

    class FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)), **kwargs)

    monkeypatch.setattr("mpilot.acquisition.services.imdb_suggestions.httpx.AsyncClient", FakeAsyncClient)

    result = asyncio.run(search_imdb_title_candidates("Example Show", _settings(), year=2025))

    assert [candidate["media_type"] for candidate in result] == ["tv"]
    assert [candidate["imdb_id"] for candidate in result] == ["tt1000001"]


def test_imdb_keyword_suggestions_retry_common_contraction_alias(monkeypatch):
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request_url = str(request.url)
        requests.append(request_url)
        if "we%27re%20the%20millers" in request_url.casefold():
            return httpx.Response(
                200,
                json={
                    "d": [
                        {
                            "id": "tt1723121",
                            "l": "We're the Millers",
                            "qid": "movie",
                            "y": 2013,
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "d": [
                    {
                        "id": "tt3562310",
                        "l": "We're the Millers 2",
                        "qid": "movie",
                    }
                ]
            },
        )

    class FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("mpilot.acquisition.services.imdb_suggestions.httpx.AsyncClient", FakeAsyncClient)

    result = asyncio.run(search_imdb_keyword_candidates("We are the millers", _settings()))

    assert result == [
        {
            "title": "We're the Millers",
            "year": 2013,
            "imdb_id": "tt1723121",
            "wikidata_qid": None,
            "media_type": "movie",
        }
    ]
    assert requests == [
        "https://v2.sg.media-imdb.com/suggestion/x/We%20are%20the%20millers.json",
        "https://v2.sg.media-imdb.com/suggestion/x/we%27re%20the%20millers.json",
    ]


def test_imdb_suggestions_do_not_fall_back_to_wrong_year(monkeypatch):
    payload = {"d": [{"id": "tt0175142", "l": "Scary Movie", "qid": "movie", "y": 2000}]}

    class FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)), **kwargs)

    monkeypatch.setattr("mpilot.acquisition.services.imdb_suggestions.httpx.AsyncClient", FakeAsyncClient)

    assert asyncio.run(search_imdb_title_candidates("Scary Movie", _settings(), year=2026)) == []


def test_imdb_suggestions_surface_upstream_failure(monkeypatch):
    class FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            def handler(request: httpx.Request) -> httpx.Response:
                raise httpx.ConnectError("offline", request=request)

            super().__init__(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("mpilot.acquisition.services.imdb_suggestions.httpx.AsyncClient", FakeAsyncClient)

    with pytest.raises(UpstreamServiceError, match="IMDb title lookup is unreachable"):
        asyncio.run(search_imdb_title_candidates("Scary Movie", _settings(), year=2026))
