from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.services.plex_metadata import extract_plex_url, resolve_plex_metadata


def _settings():
    return SimpleNamespace(request_timeout_seconds=30)


def test_extract_plex_url_accepts_public_share_and_watch_links():
    assert extract_plex_url("https://l.plex.tv/7QWbkDNd") == "https://l.plex.tv/7QWbkDNd"
    assert extract_plex_url("See https://watch.plex.tv/movie/scary-movie-2026.") == (
        "https://watch.plex.tv/movie/scary-movie-2026"
    )


def test_extract_plex_url_rejects_non_public_or_lookalike_hosts():
    assert extract_plex_url("https://app.plex.tv/desktop/") is None
    assert extract_plex_url("https://l.plex.tv.evil.example/7QWbkDNd") is None
    assert extract_plex_url("Scary Movie 2026") is None


def test_resolve_short_plex_movie_link_follows_allowed_redirect_and_parses_metadata(monkeypatch):
    requests: list[str] = []
    html = """
    <html>
      <head>
        <title>Watch Scary Movie (2026) Full Movie Online - Plex</title>
        <meta property="og:title" content="Scary Movie">
        <meta property="og:type" content="video.movie">
        <meta name="description" content="Where to watch Scary Movie (2026) online.">
        <script type="application/ld+json">
          {"@context":"https://schema.org","@type":"Movie","name":"Scary Movie","datePublished":"2026-06-03"}
        </script>
      </head>
    </html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if request.url.host == "l.plex.tv":
            return httpx.Response(
                302,
                headers={"location": "https://watch.plex.tv/movie/scary-movie-2026?utm_source=dt"},
            )
        return httpx.Response(200, text=html)

    class FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("mpilot.acquisition.services.plex_metadata.httpx.AsyncClient", FakeAsyncClient)

    result = asyncio.run(resolve_plex_metadata("https://l.plex.tv/7QWbkDNd", _settings()))

    assert result == {
        "source": "plex",
        "source_url": "https://l.plex.tv/7QWbkDNd",
        "resolved_url": "https://watch.plex.tv/movie/scary-movie-2026?utm_source=dt",
        "title": "Scary Movie",
        "year": 2026,
        "media_type": "movie",
    }
    assert requests == [
        "https://l.plex.tv/7QWbkDNd",
        "https://watch.plex.tv/movie/scary-movie-2026?utm_source=dt",
    ]


def test_resolve_direct_plex_show_link_uses_schema_and_url_type(monkeypatch):
    html = """
    <html><head>
      <meta property="og:title" content="Good American Family">
      <script type="application/ld+json">
        {"@type":"TVSeries","name":"Good American Family","datePublished":"2025-03-19"}
      </script>
    </head></html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=html)

    class FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("mpilot.acquisition.services.plex_metadata.httpx.AsyncClient", FakeAsyncClient)

    result = asyncio.run(
        resolve_plex_metadata("https://watch.plex.tv/show/good-american-family-2025", _settings())
    )

    assert result["title"] == "Good American Family"
    assert result["year"] == 2025
    assert result["media_type"] == "tv"


def test_resolve_plex_metadata_rejects_redirect_off_plex(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://example.com/private"})

    class FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("mpilot.acquisition.services.plex_metadata.httpx.AsyncClient", FakeAsyncClient)

    with pytest.raises(UpstreamServiceError, match="redirect was rejected"):
        asyncio.run(resolve_plex_metadata("https://l.plex.tv/7QWbkDNd", _settings()))


def test_resolve_plex_metadata_returns_none_without_plex_url():
    assert asyncio.run(resolve_plex_metadata("Scary Movie 2026", _settings())) is None
