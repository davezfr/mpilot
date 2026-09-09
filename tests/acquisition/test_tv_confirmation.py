import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from mpilot.acquisition.client import AcquisitionApiClient
from mpilot.acquisition.services.query_snapshots import QuerySnapshotStore
from mpilot.api.main import app


@pytest.fixture(autouse=True)
def allow_loopback(monkeypatch):
    monkeypatch.setenv("MPILOT_ALLOW_UNAUTHENTICATED_LOOPBACK", "true")


def _settings(tmp_path):
    return SimpleNamespace(query_snapshot_dir=str(tmp_path))


def _unconfirmed_snapshot(tmp_path, *, query_id="query-tv"):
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
        status="tv_identity_confirmation_required",
        reason="tv_identity_confirmation_required",
        results=[],
    )


def test_tv_confirmation_unlocks_season_selection_without_search(monkeypatch, tmp_path):
    _unconfirmed_snapshot(tmp_path)
    async def fake_imdb_seasons(imdb_id, settings):
        assert imdb_id == "tt22202452"
        return [1, 2]

    monkeypatch.setattr("mpilot.api.tv_confirmation.get_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr("mpilot.api.tv_confirmation.resolve_imdb_seasons", fake_imdb_seasons)

    response = TestClient(app).post("/queries/query-tv/tv-confirmation")

    assert response.status_code == 200
    payload = response.json()
    assert payload["action"] == "choose_season"
    assert payload["message_key"] == "tv_season_or_episode_required"
    assert payload["message_params"] == {
        "title": "Pluribus",
        "season_count": "2",
        "latest_season": "2",
        "episode_example": "S01E03",
    }
    assert payload["query_id"] == "query-tv"
    assert payload["media_type"] == "tv"
    assert payload["media_title"] == "Pluribus"
    assert payload["media_year"] == 2025
    assert payload["imdb_seasons"] == [1, 2]
    assert payload["season_count"] == 2
    assert payload["season_metadata_source"] == "imdb"
    assert payload["latest_season_may_be_ongoing_or_upcoming"] is True
    assert payload["results"] == []
    snapshot = QuerySnapshotStore(str(tmp_path)).read("query-tv")
    assert snapshot.status == "tv_season_required"
    assert snapshot.snapshots[-1].reason == "tv_identity_confirmed"
    assert snapshot.snapshots[-1].metadata["imdb_seasons"] == [1, 2]


def test_tv_confirmation_is_idempotent_while_waiting_for_season(monkeypatch, tmp_path):
    _unconfirmed_snapshot(tmp_path)
    store = QuerySnapshotStore(str(tmp_path))
    store.append(
        query_id="query-tv",
        status="tv_season_required",
        reason="tv_identity_confirmed",
        results=[],
        metadata={"imdb_seasons": [1, 2], "season_count": 2, "season_metadata_source": "imdb"},
    )
    monkeypatch.setattr("mpilot.api.tv_confirmation.get_settings", lambda: _settings(tmp_path))

    response = TestClient(app).post("/queries/query-tv/tv-confirmation")

    assert response.status_code == 200
    assert len(store.read("query-tv").snapshots) == 2
    assert response.json()["imdb_seasons"] == [1, 2]


def test_tv_confirmation_keeps_manual_selection_when_imdb_metadata_is_unavailable(monkeypatch, tmp_path):
    from mpilot.acquisition.exceptions import UpstreamServiceError

    _unconfirmed_snapshot(tmp_path)

    async def unavailable(imdb_id, settings):
        raise UpstreamServiceError("IMDb season lookup is unreachable")

    monkeypatch.setattr("mpilot.api.tv_confirmation.get_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr("mpilot.api.tv_confirmation.resolve_imdb_seasons", unavailable)

    response = TestClient(app).post("/queries/query-tv/tv-confirmation")

    assert response.status_code == 200
    payload = response.json()
    assert payload["action"] == "choose_season"
    assert payload["imdb_seasons"] is None
    assert payload["season_count"] is None
    assert payload["message_params"]["episode_example"] == "S01E03"


def test_acquisition_client_posts_tv_confirmation_without_search_input():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"status": "success", "action": "choose_season"})

    client = AcquisitionApiClient(
        "http://mpilot.test",
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(client.confirm_tv("query-tv"))

    assert result["action"] == "choose_season"
    assert requests[0].url.path == "/queries/query-tv/tv-confirmation"
    assert requests[0].method == "POST"
    assert requests[0].read() == b""
