from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mpilot.acquisition.config import Settings
from mpilot.acquisition.exceptions import ConfigurationError, UpstreamServiceError
from mpilot.acquisition.models import DownloadRequest, SearchResult
from mpilot.acquisition.services.movie_library import MovieLibraryStore, route_movie
from mpilot.acquisition.services.query_snapshots import QuerySnapshotStore
from mpilot.api.download import _resolve_download_context
from mpilot.api.movie_library import router

IMDB = "tt4975722"
PLOT = "A young man explores his sexuality and falls in love with another man."


@pytest.fixture
def settings(tmp_path):
    return Settings(
        prowlarr_url="http://test",
        prowlarr_download_url=None,
        prowlarr_api_key="test",
        qbit_url="http://test",
        qbit_username="test",
        qbit_password="test",
        query_snapshot_dir=str(tmp_path / "queries"),
        lgbt_movie_path="/private/lgbt",
        movie_review_path="/private/review",
        plex_naming_enabled=False,
    )


def snapshot(settings, *, owner="alice", imdb_id=IMDB):
    return QuerySnapshotStore(settings.query_snapshot_dir).create(
        query_id="query1",
        request={
            "requester_id": owner,
            "media_type": "movie",
            "imdb_id": imdb_id,
            "canonical_title": "Moonlight",
            "canonical_year": 2016,
        },
        status="imdb_ready",
        reason="test",
        results=[
            SearchResult(
                title="Moonlight.2016.2160p.WEB-DL.H.265",
                verification_status="imdb_verified",
                download_link="magnet:?xt=urn:btih:"
                + "a" * 40
                + "&dn=Moonlight.2016.2160p.WEB-DL.H.265",
            )
        ],
    )


def evidence(settings, *, plots=None, status="available", primary_language="en"):
    return MovieLibraryStore(settings).prepare(
        query_id="query1",
        requester_id="alice",
        imdb_id=IMDB,
        evidence={
            "imdb_id": IMDB,
            "media_type": "movie",
            "status": status,
            "plots": [PLOT] if plots is None else plots,
            "primary_language": primary_language,
        },
    )


def classify(settings, outcome="primary", **kwargs):
    prepared = evidence(settings, **kwargs)
    return MovieLibraryStore(settings).classify(
        settings,
        evidence_token=prepared["evidence_token"],
        requester_id="alice",
        outcome=outcome,
        rationale="The quoted plot establishes the central romance.",
        evidence_quotes=[PLOT] if outcome != "unknown" else [],
    )


@pytest.mark.parametrize(
    "outcome,expected",
    [
        ("primary", "/private/lgbt"),
        ("non_primary", "/downloads/movies-4k"),
        ("unknown", "/private/review"),
    ],
)
def test_requester_scoped_policy_and_4k(settings, outcome, expected):
    snapshot(settings)
    classify(settings, outcome)
    path, _ = route_movie(
        settings,
        requester_id="alice",
        imdb_id=IMDB,
        title="Movie.2160p",
        query_id="query1",
    )
    assert path == expected
    path, route = route_movie(
        settings, requester_id="bob", imdb_id=IMDB, title="Movie.2160p"
    )
    assert path == "/private/review"
    assert route.library_id == "review"


def test_unknown_without_identity_never_uses_shared(settings):
    path, route = route_movie(
        settings, requester_id="alice", imdb_id=None, title="Movie.1080p"
    )
    assert path == settings.movie_review_path
    assert route.reason == "theme_unknown"


@pytest.mark.parametrize("outcome,language,title,library", [
    ("primary", "fr", "Movie.2160p", "lgbt"),
    ("unknown", "fr", "Movie.2160p", "review"),
    ("non_primary", "fr", "Movie.2160p", "french"),
    ("non_primary", "fr", "Movie.1080p", "french"),
    ("non_primary", "en", "Movie.2160p", "movie_4k"),
    ("non_primary", "en", "Movie.4K", "movie_4k"),
    ("non_primary", "en", "Movie.1080p.UHD.BluRay", "movie"),
    ("non_primary", "en", "Movie.1080p.4K.Remastered", "movie"),
    ("non_primary", "en", "Movie.UHD.BluRay", "movie"),
    ("non_primary", "en", "Movie.1080p.FRENCH.DUBBED", "movie"),
    ("non_primary", None, "Movie.2160p", "movie_4k"),
    ("non_primary", None, "Movie.Unknown.Resolution", "movie"),
])
def test_lgbt_french_resolution_priority(settings, outcome, language, title, library):
    settings = replace(settings, french_movie_path="/movies/fr")
    snapshot(settings)
    classify(settings, outcome, primary_language=language)
    path, route = route_movie(settings, requester_id="alice", imdb_id=IMDB, title=title, query_id="query1")
    expected = {"french": settings.french_movie_path, "movie": settings.qbitlarr_save_path_movie,
                "movie_4k": settings.qbitlarr_save_path_movie_4k,
                "lgbt": settings.lgbt_movie_path, "review": settings.movie_review_path}
    assert route.library_id == library
    assert path == expected[library]


def test_old_non_primary_classification_refreshes_language_evidence(settings):
    from mpilot.acquisition.services.movie_library import MovieClassificationRequired
    settings = replace(settings, french_movie_path="/movies/fr")
    snapshot(settings)
    classify(settings, "non_primary")
    store = MovieLibraryStore(settings)
    with store._store_lock():
        data = store._read()
        for row in data["watches"]:
            row.get("evidence", {}).pop("primary_language", None)
        store._write(data)
    with pytest.raises(MovieClassificationRequired):
        route_movie(settings, requester_id="alice", imdb_id=IMDB, title="Movie.1080p", query_id="query1")


@pytest.mark.parametrize("path", ["/downloads/movies", "/downloads/movies/fr", "/private/lgbt", "/private/review/fr"])
def test_french_folder_cannot_overlap_other_libraries(settings, path):
    with pytest.raises(ConfigurationError):
        replace(settings, french_movie_path=path)


@pytest.mark.parametrize(
    "review,lgbt",
    [
        (None, "/private/lgbt"),
        ("/downloads/movies/review", "/private/lgbt"),
        ("/private/lgbt/review", "/private/lgbt"),
        ("/private/review", "/downloads"),
    ],
)
def test_private_paths_must_be_separate(settings, review, lgbt):
    with pytest.raises(ConfigurationError):
        replace(settings, movie_review_path=review, lgbt_movie_path=lgbt)


def test_token_owner_expiry_quotes_identity_and_replay(settings, monkeypatch):
    snapshot(settings)
    prepared = evidence(settings)
    store = MovieLibraryStore(settings)
    args = dict(
        evidence_token=prepared["evidence_token"],
        requester_id="alice",
        outcome="primary",
        rationale="central",
        evidence_quotes=[PLOT],
    )
    with pytest.raises(ValueError, match="token"):
        store.classify(settings, **(args | {"requester_id": "bob"}))
    with pytest.raises(ValueError, match="quotations"):
        store.classify(settings, **(args | {"evidence_quotes": ["made up"]}))
    snapshot(settings, imdb_id="tt0111161")
    with pytest.raises(ValueError, match="stale"):
        store.classify(settings, **args)
    snapshot(settings)
    store.classify(settings, **args)
    with pytest.raises(ValueError, match="token"):
        store.classify(settings, **args)
    prepared = evidence(settings)
    monkeypatch.setattr(
        "mpilot.acquisition.services.movie_library.time.time",
        lambda: prepared["expires_at"] + 1,
    )
    with pytest.raises(ValueError, match="expired"):
        store.classify(
            settings, **(args | {"evidence_token": prepared["evidence_token"]})
        )


def test_no_evidence_requires_unknown(settings):
    snapshot(settings)
    prepared = evidence(settings, plots=[], status="unavailable")
    store = MovieLibraryStore(settings)
    args = dict(
        evidence_token=prepared["evidence_token"],
        requester_id="alice",
        rationale="No plot",
        evidence_quotes=[],
    )
    with pytest.raises(ValueError, match="unknown"):
        store.classify(settings, outcome="non_primary", **args)
    store.classify(settings, outcome="unknown", **args)
    assert (
        route_movie(settings, requester_id="alice", imdb_id=IMDB, title="")[0]
        == settings.movie_review_path
    )


def test_manual_override_cannot_bypass_policy_and_tv_unchanged(settings):
    movie = DownloadRequest(
        download_link="magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Movie.2160p",
        save_path="/downloads/movies",
    )
    path, route = asyncio.run(_resolve_download_context(movie, settings))
    assert path == settings.movie_review_path
    assert route["library_route"].library_id == "review"
    tv = movie.model_copy(
        update={
            "download_link": "magnet:?xt=urn:btih:"
            + "a" * 40
            + "&dn=Show.S01E01.1080p",
            "save_path": "/downloads/tv",
        }
    )
    path, metadata = asyncio.run(_resolve_download_context(tv, settings))
    assert path == "/downloads/tv"
    assert "library_route" not in metadata
    disabled = replace(settings, lgbt_movie_path=None)
    assert (
        asyncio.run(_resolve_download_context(movie, disabled))[0]
        == "/downloads/movies"
    )


def api_client(settings, monkeypatch):
    app = FastAPI()
    from mpilot.api.download import router as download_router

    app.include_router(router)
    app.include_router(download_router)

    @app.middleware("http")
    async def auth(request, call_next):
        request.state.auth_requester_id = "alice"
        return await call_next(request)

    monkeypatch.setattr("mpilot.api.movie_library.get_settings", lambda: settings)
    monkeypatch.setattr("mpilot.api.download.get_settings", lambda: settings)
    return TestClient(app)


def test_manual_prepare_classify_continue_without_research(settings, monkeypatch):
    snapshot(settings)
    client = api_client(settings, monkeypatch)
    metadata = AsyncMock(
        return_value={
            "imdb_id": IMDB,
            "media_type": "movie",
            "status": "available",
            "plots": [PLOT],
        }
    )
    enqueue = AsyncMock(return_value=None)
    monkeypatch.setattr("mpilot.api.movie_library.fetch_movie_theme_metadata", metadata)
    monkeypatch.setattr("mpilot.api.download.add_download_to_qbittorrent", enqueue)
    selection = {
        "query_id": "query1",
        "snapshot_version": 1,
        "result_index": 1,
        "save_path": "/downloads/movies",
    }
    response = client.post("/download", json=selection)
    assert response.status_code == 200, response.text
    assert response.json()["action"] == "classify_movie"
    assert response.json()["continuation"] == {"result_index": 1, "snapshot_version": 1}
    enqueue.assert_not_called()
    prepared = client.post("/movie-library/prepare", json={"query_id": "query1"}).json()
    response = client.post(
        "/movie-library/classify",
        json={
            "evidence_token": prepared["evidence_token"],
            "outcome": "primary",
            "rationale": "Central romance",
            "evidence_quotes": [PLOT],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["library_route"]["library_id"] == "lgbt"
    response = client.post("/download", json=selection)
    assert response.status_code == 200, response.text
    assert enqueue.call_args.kwargs["save_path"] == "/private/lgbt"
    assert response.json()["library_route"]["library_id"] == "lgbt"
    metadata.assert_awaited_once()


def test_prepare_unavailable_and_wrong_owner(settings, monkeypatch):
    snapshot(settings)
    client = api_client(settings, monkeypatch)
    monkeypatch.setattr(
        "mpilot.api.movie_library.fetch_movie_theme_metadata",
        AsyncMock(side_effect=UpstreamServiceError("down")),
    )
    response = client.post("/movie-library/prepare", json={"query_id": "query1"})
    assert response.status_code == 200, response.text
    assert response.json()["evidence"]["status"] == "upstream_error"
    snapshot(settings, owner="bob")
    assert (
        client.post("/movie-library/prepare", json={"query_id": "query1"}).status_code
        == 400
    )


def test_auto_classification_pause_keeps_selected_snapshot(settings):
    from mpilot.api.imdb_workflow import _queue_selected_result

    saved = snapshot(settings)
    context = SimpleNamespace(
        settings=settings,
        requester_id="alice",
        imdb_id=IMDB,
        query_id="query1",
        store=QuerySnapshotStore(settings.query_snapshot_dir),
        save_path_override="/downloads/movies",
    )
    search = SimpleNamespace(request=context, media_type="movie")
    enqueue = AsyncMock()
    response = asyncio.run(
        _queue_selected_result(
            search,
            saved.snapshots[-1].results,
            saved.snapshots[-1].results[0],
            SimpleNamespace(add_download_to_qbittorrent=enqueue),
        )
    )
    assert response.action == "classify_movie"
    assert response.continuation.model_dump() == {
        "result_index": 1,
        "snapshot_version": 1,
    }
    enqueue.assert_not_called()
    assert context.store.read("query1").snapshots[-1].version == 1


@pytest.mark.parametrize(
    "outcome,language,expected", [("primary", "fr", "/private/lgbt"), ("unknown", "fr", "/private/review"),
                                  ("non_primary", "fr", "/movies/fr"), ("non_primary", "en", "/downloads/movies-4k")]
)
def test_auto_routes_classified_movie_before_enqueue(settings, outcome, language, expected):
    from mpilot.api.imdb_workflow import _queue_selected_result

    settings = replace(settings, french_movie_path="/movies/fr")
    saved = snapshot(settings)
    classify(settings, outcome, primary_language=language)
    context = SimpleNamespace(
        settings=settings,
        requester_id="alice",
        imdb_id=IMDB,
        query_id="query1",
        canonical_title="Moonlight",
        canonical_year=2016,
        store=QuerySnapshotStore(settings.query_snapshot_dir),
        save_path_override="/downloads/movies",
    )
    search = SimpleNamespace(request=context, media_type="movie")
    enqueue = AsyncMock(return_value=None)
    response = asyncio.run(
        _queue_selected_result(
            search,
            saved.snapshots[-1].results,
            saved.snapshots[-1].results[0],
            SimpleNamespace(
                add_download_to_qbittorrent=enqueue, ensure_plex_naming=AsyncMock()
            ),
        )
    )
    assert response.action == "auto_download"
    assert enqueue.call_args.kwargs["save_path"] == expected
    assert response.library_route.requested_path == expected


def test_stale_manual_selection_cannot_enqueue(settings, monkeypatch):
    saved = snapshot(settings)
    client = api_client(settings, monkeypatch)
    classify(settings)
    QuerySnapshotStore(settings.query_snapshot_dir).append(
        query_id="query1",
        status="imdb_ready",
        reason="refresh",
        results=saved.snapshots[-1].results,
    )
    enqueue = AsyncMock()
    monkeypatch.setattr("mpilot.api.download.add_download_to_qbittorrent", enqueue)
    response = client.post(
        "/download",
        json={"query_id": "query1", "snapshot_version": 1, "result_index": 1},
    )
    assert response.status_code == 400
    assert "stale" in response.text
    enqueue.assert_not_called()
