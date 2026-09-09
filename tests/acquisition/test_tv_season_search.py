import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from mpilot.acquisition.client import AcquisitionApiClient
from mpilot.acquisition.models import SearchResult
from mpilot.acquisition.services.query_snapshots import QuerySnapshotStore
from mpilot.api.main import app


@pytest.fixture(autouse=True)
def allow_loopback(monkeypatch):
    monkeypatch.setenv("MPILOT_ALLOW_UNAUTHENTICATED_LOOPBACK", "true")


def _settings(tmp_path, *, native_ids=None, keyword_ids=None):
    return SimpleNamespace(
        query_snapshot_dir=str(tmp_path),
        prowlarr_imdb_native_indexer_ids=native_ids,
        prowlarr_imdb_keyword_indexer_ids=keyword_ids,
        prowlarr_imdb_disabled_indexer_ids=[],
        prefer_resolution="1080p",
        prefer_source="WEB-DL",
        prefer_codec="H.264",
        min_seeders=5,
        manual_result_limit=4,
        choice_style="hermes-default",
    )


def _result(title: str, suffix: str, *, seeders: int = 10) -> SearchResult:
    return SearchResult(
        title=title,
        download_link=f"https://example.test/{suffix}.torrent",
        seeders=seeders,
        size=2_000_000_000,
        indexer="TV Indexer",
    )


def _snapshot(tmp_path, *, query_id="query-tv"):
    QuerySnapshotStore(str(tmp_path)).create(
        query_id=query_id,
        request={
            "input": "tt22202452",
            "requester_id": None,
            "query": "tt22202452",
            "categories": [5040],
            "imdb_id": "tt22202452",
            "media_type": "tv",
            "canonical_title": "Pluribus",
            "canonical_year": 2025,
            "title_aliases": [],
        },
        status="tv_season_required",
        reason="tv_season_required",
        results=[],
    )


def test_tv_season_search_prioritizes_verified_pack_and_uses_dual_routing(monkeypatch, tmp_path):
    _snapshot(tmp_path)
    calls = []

    async def fake_search(request, settings):
        calls.append(request)
        if request.query == "tt22202452":
            assert request.season == 1
            assert request.episode is None
            assert request.indexer_ids == [5]
            return [_result("Pluribus.S01E03.1080p.ATVP.WEB-DL.H.264", "episode", seeders=100)]
        assert request.query == "Pluribus S01"
        assert request.season is None
        assert request.indexer_ids == [4]
        return [
            _result("Pluribus.S01.Complete.1080p.ATVP.WEB-DL.H.264", "pack", seeders=50),
            _result("Pluribus.S01.Complete.1080p.ATVP.WEB-DL.H.264", "pack-duplicate", seeders=5),
            _result("Pluribus.S01.Season.1.Complete.1080p.ATVP.WEB-DL.H.264", "pack-alias", seeders=4),
            _result("Pluribus.S02.Complete.1080p.ATVP.WEB-DL.H.264", "wrong-season", seeders=500),
        ]

    monkeypatch.setattr(
        "mpilot.api.tv_season_search.get_settings",
        lambda: _settings(tmp_path, native_ids=[5], keyword_ids=[4]),
    )
    monkeypatch.setattr("mpilot.api.tv_season_search.search_prowlarr", fake_search)

    payload = TestClient(app).post("/queries/query-tv/tv-season-search", json={"season": 1}).json()

    assert len(calls) == 2
    assert payload["action"] == "show_results"
    assert payload["message_key"] == "tv_season_pack_choices"
    assert payload["content_scope"] == "season_pack"
    assert payload["season"] == 1
    assert payload["media_title"] == "Pluribus"
    assert payload["media_year"] == 2025
    assert [result["title"] for result in payload["results"]] == [
        "Pluribus.S01.Complete.1080p.ATVP.WEB-DL.H.264"
    ]
    assert payload["results"][0]["content_scope"] == "season_pack"
    assert "Pluribus.S01.Complete" in payload["choices_table"]
    assert QuerySnapshotStore(str(tmp_path)).read("query-tv").status == "tv_season_pack_ready"


def test_tv_season_search_falls_back_to_best_verified_first_three_episodes(monkeypatch, tmp_path):
    _snapshot(tmp_path, query_id="query-episodes")

    async def fake_search(request, settings):
        assert request.indexer_ids == [4]
        if request.query == "Pluribus S02":
            return []
        if request.query == "Pluribus S02E01":
            return [_result("Pluribus.S02E01.1080p.WEB-DL.H.264", "e1", seeders=10)]
        if request.query == "Pluribus S02E02":
            return [
                _result("Pluribus.S01E02.1080p.WEB-DL.H.264", "wrong-e2", seeders=100),
                _result("Pluribus.S02E02.1080p.WEB-DL.H.264", "e2", seeders=20),
            ]
        if request.query == "Pluribus S02E03":
            return [_result("Pluribus.S02E03.1080p.WEB-DL.H.264", "e3", seeders=30)]
        raise AssertionError(request.query)

    monkeypatch.setattr(
        "mpilot.api.tv_season_search.get_settings",
        lambda: _settings(tmp_path, native_ids=[], keyword_ids=[4]),
    )
    monkeypatch.setattr("mpilot.api.tv_season_search.search_prowlarr", fake_search)

    payload = TestClient(app).post(
        "/queries/query-episodes/tv-season-search",
        json={"season": 2},
    ).json()

    assert payload["action"] == "confirm_episode_bundle"
    assert payload["message_key"] == "tv_episode_bundle_confirmation"
    assert payload["content_scope"] == "episode_bundle"
    assert payload["season"] == 2
    assert payload["episodes"] == [1, 2, 3]
    assert [result["episodes"] for result in payload["results"]] == [[1], [2], [3]]
    assert all("S02" in result["title"] for result in payload["results"])
    assert payload["choice_buttons"] is None
    assert QuerySnapshotStore(str(tmp_path)).read("query-episodes").status == "tv_episode_fallback_ready"


def test_tv_episode_search_routes_exact_sxxeyy_and_skips_season_pack_fallback(monkeypatch, tmp_path):
    _snapshot(tmp_path, query_id="query-one-episode")
    calls = []

    async def fake_search(request, settings):
        calls.append(request)
        if request.query == "tt22202452":
            assert request.season == 1
            assert request.episode == 3
            assert request.indexer_ids == [5]
            return [_result("Pluribus.S01E02.1080p.WEB-DL.H.264", "wrong-native", seeders=100)]
        assert request.query == "Pluribus S01E03"
        assert request.season is None
        assert request.episode is None
        assert request.indexer_ids == [4]
        return [
            _result("Pluribus.S01E03.1080p.ATVP.WEB-DL.H.264", "episode-3", seeders=30),
            _result("Pluribus.S02E03.1080p.ATVP.WEB-DL.H.264", "wrong-season", seeders=300),
        ]

    monkeypatch.setattr(
        "mpilot.api.tv_season_search.get_settings",
        lambda: _settings(tmp_path, native_ids=[5], keyword_ids=[4]),
    )
    monkeypatch.setattr("mpilot.api.tv_season_search.search_prowlarr", fake_search)

    payload = TestClient(app).post(
        "/queries/query-one-episode/tv-season-search",
        json={"season": 1, "episode": 3},
    ).json()

    assert len(calls) == 2
    assert payload["action"] == "show_results"
    assert payload["message_key"] == "tv_episode_choices"
    assert payload["content_scope"] == "episode"
    assert payload["season"] == 1
    assert payload["episodes"] == [3]
    assert payload["query_used"] == "Pluribus S01E03"
    assert [result["title"] for result in payload["results"]] == [
        "Pluribus.S01E03.1080p.ATVP.WEB-DL.H.264"
    ]
    assert payload["results"][0]["content_scope"] == "episode"
    assert payload["results"][0]["episodes"] == [3]
    assert QuerySnapshotStore(str(tmp_path)).read("query-one-episode").status == "tv_episode_ready"


def test_tv_episode_search_returns_scoped_not_found_without_episode_bundle(monkeypatch, tmp_path):
    _snapshot(tmp_path, query_id="query-missing-episode")

    async def no_results(request, settings):
        return []

    monkeypatch.setattr(
        "mpilot.api.tv_season_search.get_settings",
        lambda: _settings(tmp_path, native_ids=[], keyword_ids=[4]),
    )
    monkeypatch.setattr("mpilot.api.tv_season_search.search_prowlarr", no_results)

    payload = TestClient(app).post(
        "/queries/query-missing-episode/tv-season-search",
        json={"season": 1, "episode": 3},
    ).json()

    assert payload["status"] == "not_found"
    assert payload["message_key"] == "tv_episode_no_results"
    assert payload["content_scope"] == "episode"
    assert payload["episodes"] == [3]
    assert QuerySnapshotStore(str(tmp_path)).read("query-missing-episode").status == "tv_episode_empty"


def test_tv_season_search_rejects_non_tv_snapshot(monkeypatch, tmp_path):
    QuerySnapshotStore(str(tmp_path)).create(
        query_id="query-movie",
        request={"query": "tt0045877", "media_type": "movie", "requester_id": None},
        status="imdb_ready",
        reason="imdb_results_ready",
        results=[],
    )
    monkeypatch.setattr(
        "mpilot.api.tv_season_search.get_settings",
        lambda: _settings(tmp_path, native_ids=[5], keyword_ids=[4]),
    )

    response = TestClient(app).post("/queries/query-movie/tv-season-search", json={"season": 1})

    assert response.status_code == 400


def test_tv_season_search_rejects_tv_identity_that_is_not_confirmed(monkeypatch, tmp_path):
    QuerySnapshotStore(str(tmp_path)).create(
        query_id="query-unconfirmed-tv",
        request={
            "query": "tt22202452",
            "imdb_id": "tt22202452",
            "media_type": "tv",
            "canonical_title": "Pluribus",
            "requester_id": None,
        },
        status="tv_identity_confirmation_required",
        reason="tv_identity_confirmation_required",
        results=[],
    )
    monkeypatch.setattr(
        "mpilot.api.tv_season_search.get_settings",
        lambda: _settings(tmp_path, native_ids=[5], keyword_ids=[4]),
    )

    response = TestClient(app).post(
        "/queries/query-unconfirmed-tv/tv-season-search",
        json={"season": 1},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "TV identity must be confirmed before season search"


def test_acquisition_client_posts_structured_tv_season_selection():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"status": "success", "action": "show_results"})

    client = AcquisitionApiClient(
        "http://mpilot.test",
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(client.search_tv_season("query-tv", 3))

    assert result["action"] == "show_results"
    assert requests[0].url.path == "/queries/query-tv/tv-season-search"
    assert requests[0].method == "POST"
    assert requests[0].read() == b'{"season":3}'


def test_acquisition_client_posts_structured_tv_episode_selection():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"status": "success", "action": "show_results"})

    client = AcquisitionApiClient(
        "http://mpilot.test",
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(client.search_tv_season("query-tv", 1, 3))

    assert result["action"] == "show_results"
    assert requests[0].read() == b'{"season":1,"episode":3}'
