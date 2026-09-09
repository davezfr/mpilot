from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.services.movie_theme_metadata import (
    fetch_movie_theme_metadata,
)


_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _settings(timeout: float = 30) -> SimpleNamespace:
    return SimpleNamespace(request_timeout_seconds=timeout)


def _install_response(monkeypatch, payload, *, status_code: int = 200):
    requests: list[httpx.Request] = []
    client_options: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status_code, json=payload)

    class FakeAsyncClient(_REAL_ASYNC_CLIENT):
        def __init__(self, **kwargs):
            client_options.append(kwargs)
            super().__init__(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(
        "mpilot.acquisition.services.movie_theme_metadata.httpx.AsyncClient",
        FakeAsyncClient,
    )
    return requests, client_options


def _title_payload(
    *,
    imdb_id: str = "tt4975722",
    plot: str = "A plot",
    title_type: str = "movie",
) -> dict:
    return {
        "data": {
            "title": {
                "id": imdb_id,
                "titleText": {"text": "Moonlight"},
                "releaseYear": {"year": 2016},
                "titleType": {"id": title_type, "text": "Movie"},
                "spokenLanguages": {
                    "spokenLanguages": [{"id": "en", "text": "English"}]
                },
                "plots": {"edges": [{"node": {"plotText": {"plainText": plot}}}]},
                "genres": {"genres": [{"id": "Drama", "text": "Drama"}]},
                "keywords": {
                    "edges": [
                        {"node": {"text": "gay protagonist"}},
                        {"node": {"text": "identity"}},
                    ]
                },
            }
        }
    }


def test_fetch_returns_bounded_evidence_tied_to_exact_imdb_id(monkeypatch):
    requests, client_options = _install_response(monkeypatch, _title_payload())

    result = asyncio.run(fetch_movie_theme_metadata(" TT4975722 ", _settings(60)))

    assert result == {
        "status": "available",
        "imdb_id": "tt4975722",
        "title": "Moonlight",
        "year": 2016,
        "media_type": "movie",
        "plots": ["A plot"],
        "genres": ["Drama"],
        "keywords": ["gay protagonist", "identity"],
        "primary_language": "en",
        "spoken_languages": ["en"],
        "source_url": "https://www.imdb.com/title/tt4975722/",
    }
    assert requests[0].url == "https://api.graphql.imdb.com/"
    assert requests[0].headers["referer"] == "https://www.imdb.com/title/tt4975722/"
    request_payload = json.loads(requests[0].read())
    assert request_payload["variables"] == {"id": "tt4975722"}
    assert "plots(first: 3)" in request_payload["query"]
    assert "keywords(first: 50)" in request_payload["query"]
    assert "spokenLanguages" in request_payload["query"]
    assert client_options[0]["timeout"] == 15.0


def test_fetch_rejects_wrong_returned_identity(monkeypatch):
    _install_response(monkeypatch, _title_payload(imdb_id="tt9999999"))

    result = asyncio.run(fetch_movie_theme_metadata("tt4975722", _settings()))
    assert result["status"] == "not_found"
    assert result["primary_language"] is None
    assert result["spoken_languages"] == []
    assert result["source_url"] is None


@pytest.mark.parametrize(
    ("languages", "primary_language"),
    [
        (
            [
                {"id": "fr", "text": "French"},
                {"id": "ru", "text": "Russian"},
                {"id": "en", "text": "English"},
            ],
            "fr",
        ),
        (
            [
                {"id": "en", "text": "English"},
                {"id": "fr", "text": "French"},
            ],
            "en",
        ),
    ],
)
def test_fetch_uses_imdb_spoken_language_order(monkeypatch, languages, primary_language):
    payload = _title_payload()
    payload["data"]["title"]["spokenLanguages"]["spokenLanguages"] = languages
    _install_response(monkeypatch, payload)

    result = asyncio.run(fetch_movie_theme_metadata("tt4975722", _settings()))

    assert result["primary_language"] == primary_language
    assert result["spoken_languages"] == [row["id"] for row in languages]


def test_fetch_treats_missing_spoken_languages_as_unknown(monkeypatch):
    payload = _title_payload()
    del payload["data"]["title"]["spokenLanguages"]
    _install_response(monkeypatch, payload)

    result = asyncio.run(fetch_movie_theme_metadata("tt4975722", _settings()))

    assert result["status"] == "available"
    assert result["primary_language"] is None
    assert result["spoken_languages"] == []


@pytest.mark.parametrize(
    "languages",
    [
        [{"text": "Unknown"}, {"id": "fr", "text": "French"}],
        [{"id": "unknown", "text": "Unknown"}, {"id": "fr", "text": "French"}],
        "fr",
    ],
)
def test_fetch_does_not_promote_french_after_malformed_language_data(
    monkeypatch, languages
):
    payload = _title_payload()
    payload["data"]["title"]["spokenLanguages"]["spokenLanguages"] = languages
    _install_response(monkeypatch, payload)

    result = asyncio.run(fetch_movie_theme_metadata("tt4975722", _settings()))

    assert result["primary_language"] is None
    assert result["spoken_languages"] == []


@pytest.mark.parametrize("title_type", ["tvMovie", "video"])
def test_fetch_normalizes_imdb_movie_variants(monkeypatch, title_type):
    _install_response(monkeypatch, _title_payload(title_type=title_type))

    result = asyncio.run(fetch_movie_theme_metadata("tt4975722", _settings()))

    assert result["status"] == "available"
    assert result["media_type"] == "movie"
    assert result["plots"] == ["A plot"]


def test_fetch_distinguishes_missing_title_from_upstream_error(monkeypatch):
    _install_response(monkeypatch, {"data": {"title": None}})
    result = asyncio.run(fetch_movie_theme_metadata("tt4975722", _settings()))
    assert result["status"] == "not_found"

    _install_response(monkeypatch, {"errors": [{"message": "temporarily unavailable"}]})
    with pytest.raises(UpstreamServiceError, match="GraphQL error"):
        asyncio.run(fetch_movie_theme_metadata("tt4975722", _settings()))


def test_fetch_marks_exact_title_without_synopsis_unavailable(monkeypatch):
    payload = _title_payload(plot="   ")
    _install_response(monkeypatch, payload)

    result = asyncio.run(fetch_movie_theme_metadata("tt4975722", _settings()))

    assert result["status"] == "unavailable"
    assert result["title"] == "Moonlight"
    assert result["plots"] == []
    assert result["source_url"] == "https://www.imdb.com/title/tt4975722/"


def test_fetch_surfaces_http_failure(monkeypatch):
    _install_response(monkeypatch, {}, status_code=503)

    with pytest.raises(UpstreamServiceError, match="failed with HTTP 503"):
        asyncio.run(fetch_movie_theme_metadata("tt4975722", _settings()))


def test_fetch_bounds_returned_plot_and_keyword_text(monkeypatch):
    payload = _title_payload(plot="x" * 10_000)
    payload["data"]["title"]["plots"]["edges"] *= 5
    payload["data"]["title"]["keywords"]["edges"] = [
        {"node": {"text": f"keyword-{index}-" + "y" * 300}} for index in range(80)
    ]
    _install_response(monkeypatch, payload)

    result = asyncio.run(fetch_movie_theme_metadata("tt4975722", _settings()))

    assert result["status"] == "available"
    assert len(result["plots"]) == 2
    assert sum(map(len, result["plots"])) == 8_000
    assert len(result["keywords"]) == 50
    assert all(len(keyword) <= 160 for keyword in result["keywords"])


def test_fetch_rejects_oversized_upstream_response(monkeypatch):
    payload = _title_payload(plot="x" * 300_000)
    _install_response(monkeypatch, payload)

    with pytest.raises(UpstreamServiceError, match="exceeded size limit"):
        asyncio.run(fetch_movie_theme_metadata("tt4975722", _settings()))


def test_fetch_rejects_invalid_id_without_upstream_call(monkeypatch):
    requests, _ = _install_response(monkeypatch, _title_payload())

    result = asyncio.run(
        fetch_movie_theme_metadata("https://example.com/", _settings())
    )
    assert result["status"] == "not_found"
    assert result["imdb_id"] is None
    assert requests == []
