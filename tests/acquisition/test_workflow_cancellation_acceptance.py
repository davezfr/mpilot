"""A cancelled validation must not publish a ready query or queue a download."""

import asyncio
import importlib
from types import SimpleNamespace

import httpx
import pytest

from mpilot.acquisition.models import SearchResult
from mpilot.api.main import app


def test_cancelled_torrent_validation_never_publishes_ready_snapshot(monkeypatch, tmp_path):
    handle_module = importlib.import_module("mpilot.api.handle")
    selection_module = importlib.import_module("mpilot.api.result_selection")
    monkeypatch.setenv("MPILOT_ACQUISITION_API_KEY", "fixture-admin")
    monkeypatch.setenv("MPILOT_ACQUISITION_REQUESTER_API_KEYS", "{}")
    settings = SimpleNamespace(query_snapshot_dir=str(tmp_path), plex_naming_enabled=False)
    monkeypatch.setattr(handle_module, "get_settings", lambda: settings)

    async def metadata(*args, **kwargs):
        return {"canonical_title": "Example Movie", "year": 2026, "media_type": "movie"}

    async def search(*args, **kwargs):
        return [SearchResult(
            title="Example.Movie.2026.1080p.WEB-DL.H.264-GRP",
            download_link="http://fixture.invalid/download",
            seeders=40,
            size=2_000_000_000,
        )]

    async def downloads(*args, **kwargs):
        return []

    async def unexpected_queue(*args, **kwargs):
        pytest.fail("A request cancelled during validation attempted to queue a download")

    monkeypatch.setattr(handle_module, "resolve_imdb_metadata", metadata)
    monkeypatch.setattr(handle_module, "search_prowlarr", search)
    monkeypatch.setattr(handle_module, "list_downloads_from_qbittorrent", downloads)
    monkeypatch.setattr(handle_module, "add_download_to_qbittorrent", unexpected_queue)

    async def scenario():
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def torrent_file(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        monkeypatch.setattr(selection_module, "_download_torrent_file", torrent_file)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://fixture.test",
            headers={"X-API-Key": "fixture-admin"},
        ) as client:
            task = asyncio.create_task(client.post(
                "/handle",
                json={"user_message": "tt9201111", "user_id": "fixture-user", "mode": "auto"},
            ))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                assert not list(tmp_path.glob("*.json"))
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert cancelled.is_set()
            assert not list(tmp_path.glob("*.json"))

    asyncio.run(scenario())
