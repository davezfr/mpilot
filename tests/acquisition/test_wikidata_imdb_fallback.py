from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.services.wikidata import resolve_imdb_metadata


def _settings():
    return SimpleNamespace(request_timeout_seconds=30)


def test_resolve_imdb_metadata_falls_back_to_exact_imdb_suggestion(monkeypatch):
    async def failed_wikidata(*args, **kwargs):
        raise UpstreamServiceError("Wikidata query failed with HTTP 502")

    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "d": [
                    {"id": "tt0000001", "l": "Wrong Result", "qid": "movie", "y": 2026},
                    {"id": "tt26657236", "l": "Backrooms", "qid": "movie", "y": 2026},
                ]
            },
        )

    class FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("mpilot.acquisition.services.wikidata._run_sparql", failed_wikidata)
    monkeypatch.setattr("mpilot.acquisition.services.wikidata.httpx.AsyncClient", FakeAsyncClient)

    metadata = asyncio.run(resolve_imdb_metadata("tt26657236", _settings()))

    assert metadata == {
        "imdb_id": "tt26657236",
        "canonical_title": "Backrooms",
        "title_aliases": [],
        "year": 2026,
        "media_type": "movie",
        "metadata_source": "imdb_suggestion",
        "wikidata_qid": None,
    }
    assert requested_urls == ["https://v2.sg.media-imdb.com/suggestion/x/tt26657236.json"]


def test_resolve_imdb_metadata_does_not_accept_a_different_imdb_id(monkeypatch):
    async def empty_wikidata(*args, **kwargs):
        return {"results": {"bindings": []}}

    class FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        200,
                        json={"d": [{"id": "tt0000001", "l": "Wrong Result", "qid": "movie", "y": 2026}]},
                    )
                ),
                **kwargs,
            )

    monkeypatch.setattr("mpilot.acquisition.services.wikidata._run_sparql", empty_wikidata)
    monkeypatch.setattr("mpilot.acquisition.services.wikidata.httpx.AsyncClient", FakeAsyncClient)

    assert asyncio.run(resolve_imdb_metadata("tt26657236", _settings())) is None


def test_resolve_imdb_metadata_surfaces_fallback_outage(monkeypatch):
    async def failed_wikidata(*args, **kwargs):
        raise UpstreamServiceError("Wikidata query failed with HTTP 502")

    class FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            def handler(request: httpx.Request) -> httpx.Response:
                raise httpx.ConnectError("offline", request=request)

            super().__init__(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("mpilot.acquisition.services.wikidata._run_sparql", failed_wikidata)
    monkeypatch.setattr("mpilot.acquisition.services.wikidata.httpx.AsyncClient", FakeAsyncClient)

    with pytest.raises(UpstreamServiceError, match="IMDb metadata fallback is unreachable"):
        asyncio.run(resolve_imdb_metadata("tt26657236", _settings()))
