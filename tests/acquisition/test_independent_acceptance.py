"""Cross-layer acceptance: MCP tools -> API client -> ASGI routes.

Only metadata/search/queue boundaries are replaced.  The tests exercise the
same requester and snapshot checks used by the real clients without reaching
an external service or queueing a real download.
"""

from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest

from mpilot.acquisition.client import AcquisitionApiClient, AcquisitionApiError
from mpilot.acquisition.models import SearchResult
from mpilot.acquisition.services.query_snapshots import QuerySnapshotStore
from mpilot.api.main import app
from mpilot.mcp import server as mcp_server


class Registry:
    def __init__(self):
        self.functions = {}

    def tool(self):
        def register(function):
            self.functions[function.__name__] = function
            return function

        return register


def release(title, marker, seeders=20):
    return SearchResult(
        title=title,
        download_link=f"magnet:?xt=urn:btih:{marker * 40}&dn={quote(title)}",
        seeders=seeders,
        size=2_000_000_000,
    )


@pytest.fixture
def harness(monkeypatch, tmp_path):
    monkeypatch.setenv("MPILOT_ACQUISITION_API_KEY", "")
    monkeypatch.setenv("QBITLARR_API_KEY", "")
    monkeypatch.setenv(
        "MPILOT_ACQUISITION_REQUESTER_API_KEYS",
        '{"alice":"acceptance-alice","bob":"acceptance-bob"}',
    )
    monkeypatch.setenv("MPILOT_ALLOW_UNAUTHENTICATED_LOOPBACK", "false")
    settings = SimpleNamespace(
        query_snapshot_dir=str(tmp_path),
        prowlarr_complementary_indexer_ids=[1],
        prefer_resolution="1080p",
        prefer_source="WEB-DL",
        prefer_codec="H.264",
        min_seeders=5,
        manual_result_limit=4,
        choice_style="hermes-default",
        plex_naming_enabled=False,
        qbitlarr_save_path_movie="/downloads/movies",
        qbitlarr_save_path_movie_4k="/downloads/movies-4k",
        qbitlarr_save_path_tv="/downloads/tv",
        qbitlarr_extra_save_paths=[],
    )
    for module_name in [
        "mpilot.api.complementary_search",
        "mpilot.api.download",
        "mpilot.api.query_snapshots",
    ]:
        monkeypatch.setattr(importlib.import_module(module_name), "get_settings", lambda: settings)

    store = QuerySnapshotStore(tmp_path)
    store.create(
        query_id="acceptance",
        request={
            "query": "tt1234567",
            "imdb_id": "tt1234567",
            "input": "tt1234567",
            "canonical_title": "Example Movie",
            "canonical_year": 2026,
            "media_type": "movie",
            "requester_id": "alice",
            "title_aliases": [],
        },
        status="imdb_empty",
        reason="empty",
        results=[],
    )
    low = release("Example.Movie.2026.1080p.WEB-DL.H.264-LOW", "a", 1)
    best = release("Example.Movie.2026.1080p.WEB-DL.H.264-BEST", "b", 100)

    async def metadata(*args, **kwargs):
        return {
            "canonical_title": "Example Movie",
            "year": 2026,
            "media_type": "movie",
            "title_aliases": [],
        }

    async def search(*args, **kwargs):
        return [low, best]

    module = importlib.import_module("mpilot.api.complementary_search")
    monkeypatch.setattr(module, "resolve_imdb_metadata", metadata)
    monkeypatch.setattr(module, "search_prowlarr", search)
    queued = []

    async def queue(link, *args, **kwargs):
        queued.append((link, kwargs))
        return None

    monkeypatch.setattr(importlib.import_module("mpilot.api.download"), "add_download_to_qbittorrent", queue)
    client = AcquisitionApiClient(
        "http://acceptance.test",
        api_key="acceptance-alice",
        requester_id="alice",
        transport=httpx.ASGITransport(app=app),
    )
    monkeypatch.setattr(mcp_server, "get_acquisition_client", lambda: client)
    registry = Registry()
    mcp_server._register_acquisition_tools(registry, SimpleNamespace())
    return SimpleNamespace(
        store=store,
        tools=registry.functions,
        client=client,
        queued=queued,
        low=low,
        best=best,
        monkeypatch=monkeypatch,
    )


def get_choice(harness):
    payload = asyncio.run(harness.tools["acquisition_complementary_search"]("acceptance"))
    version = payload["snapshot_version"]
    assert isinstance(version, int) and version > 0
    assert all("download_link" not in row for row in payload["results"])
    mapping = payload["agent_clarify"]["response_mapping"][0]
    assert mapping["snapshot_version"] == version
    assert mapping.get("query_id", payload["query_id"]) == payload["query_id"]
    return payload, mapping


def test_displayed_selection_reaches_matching_queue(harness):
    payload, mapping = get_choice(harness)
    assert payload["results"][0]["title"] == harness.best.title
    result = asyncio.run(
        harness.tools["acquisition_download"](
            query_id=payload["query_id"],
            result_index=mapping["index"],
            snapshot_version=payload["snapshot_version"],
        )
    )
    assert result["status"] == "success"
    assert [row[0] for row in harness.queued] == [harness.best.download_link]
    assert harness.queued[0][1]["requester_id"] == "alice"


def test_stale_and_missing_versions_never_queue(harness):
    payload, mapping = get_choice(harness)
    harness.store.append(
        query_id=payload["query_id"],
        status="complementary_empty",
        reason="new search empty",
        results=[],
    )
    for args in [{"snapshot_version": payload["snapshot_version"]}, {}]:
        with pytest.raises((ValueError, AcquisitionApiError)):
            asyncio.run(
                harness.tools["acquisition_download"](
                    query_id=payload["query_id"],
                    result_index=mapping["index"],
                    **args,
                )
            )
    assert harness.queued == []


def test_api_rechecks_version_after_mcp_snapshot_read(harness):
    payload, mapping = get_choice(harness)
    original_get = harness.client.get_query_snapshot

    async def get_then_replace(query_id):
        data = await original_get(query_id)
        harness.store.append(
            query_id=query_id,
            status="complementary_empty",
            reason="concurrent replacement",
            results=[],
        )
        return data

    harness.monkeypatch.setattr(harness.client, "get_query_snapshot", get_then_replace)
    with pytest.raises((ValueError, AcquisitionApiError)):
        asyncio.run(
            harness.tools["acquisition_download"](
                query_id=payload["query_id"],
                result_index=mapping["index"],
                snapshot_version=payload["snapshot_version"],
            )
        )
    assert harness.queued == []


def test_another_requester_cannot_reuse_selection(harness):
    payload, mapping = get_choice(harness)
    bob = AcquisitionApiClient(
        "http://acceptance.test",
        api_key="acceptance-bob",
        requester_id="bob",
        transport=httpx.ASGITransport(app=app),
    )
    harness.monkeypatch.setattr(mcp_server, "get_acquisition_client", lambda: bob)
    with pytest.raises(AcquisitionApiError):
        asyncio.run(
            harness.tools["acquisition_download"](
                query_id=payload["query_id"],
                result_index=mapping["index"],
                snapshot_version=payload["snapshot_version"],
            )
        )
    assert harness.queued == []


def test_tv_episode_bundle_mapping_carries_stored_version(harness):
    tv = importlib.import_module("mpilot.api.tv_season_search")
    source_settings = importlib.import_module("mpilot.api.download").get_settings()
    harness.monkeypatch.setattr(tv, "get_settings", lambda: source_settings)
    harness.store.create(
        query_id="acceptance-tv",
        request={
            "query": "tt1234567",
            "imdb_id": "tt1234567",
            "input": "tt1234567",
            "canonical_title": "Example Show",
            "canonical_year": 2026,
            "media_type": "tv",
            "requester_id": "alice",
            "title_aliases": [],
        },
        status="tv_season_required",
        reason="confirmed",
        results=[],
    )

    async def broad(*args, **kwargs):
        assert kwargs["episode"] is None, "All three episodes already exist in the initial search"
        return [
            release(f"Example.Show.S01E{number:02d}.1080p.WEB-DL.H.264", marker)
            for number, marker in zip([1, 2, 3], ["a", "b", "c"])
        ]

    harness.monkeypatch.setattr(tv, "_search_tv_releases", broad)
    payload = asyncio.run(harness.tools["acquisition_search_tv_season"]("acceptance-tv", 1))
    saved = harness.store.read("acceptance-tv")
    assert payload["action"] == "confirm_episode_bundle"
    assert payload["snapshot_version"] == saved.snapshots[-1].version
    yes = payload["agent_clarify"]["response_mapping"][0]
    assert yes["snapshot_version"] == payload["snapshot_version"]
    assert yes["result_indexes"] == [1, 2, 3]
    assert harness.queued == []
