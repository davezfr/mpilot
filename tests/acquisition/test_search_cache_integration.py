"""Exercise cache recovery and telemetry through real HTTP service boundaries."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest

from mpilot.acquisition.config import Settings
from mpilot.acquisition.services import telemetry
from mpilot.acquisition.services.wikidata import resolve_imdb_metadata


@pytest.fixture
def wire(monkeypatch):
    state = SimpleNamespace(
        calls=Counter(), fail=False, gate=None, entered=None, qid="movie"
    )
    original = httpx.AsyncClient
    state.original_client = original

    async def respond(request):
        state.calls[request.url.host] += 1
        if state.gate is not None and request.url.host == "query.wikidata.org":
            state.entered.set()
            await state.gate.wait()
        else:
            await asyncio.sleep(0)
        if state.fail:
            return httpx.Response(503)
        if request.url.host == "query.wikidata.org":
            return httpx.Response(200, json={"results": {"bindings": []}})
        if request.url.host == "v2.sg.media-imdb.com":
            imdb_id = request.url.path.rsplit("/", 1)[-1].removesuffix(".json")
            return httpx.Response(
                200,
                json={
                    "d": [
                        {
                            "id": imdb_id,
                            "l": "Acceptance Movie",
                            "qid": state.qid,
                            "y": 2026,
                        }
                    ]
                },
            )
        raise AssertionError("Unexpected upstream host")

    class Client(original):
        def __init__(self, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(respond))
            super().__init__(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    state.settings = Settings(
        prowlarr_url="http://unused.invalid",
        prowlarr_download_url=None,
        prowlarr_api_key="fake",
        qbit_url="http://unused.invalid",
        qbit_username="fake",
        qbit_password="fake",
    )
    return state


def test_empty_season_response_does_not_hide_recovered_upstream(monkeypatch):
    from mpilot.acquisition.services.imdb_episodes import resolve_imdb_seasons

    calls = []
    original = httpx.AsyncClient

    async def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                200, json={"errors": [{"message": "temporary failure"}]}
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "title": {
                        "id": "tt9901080",
                        "episodes": {"seasons": [{"number": 1}, {"number": 2}]},
                    }
                }
            },
        )

    class Client(original):
        def __init__(self, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(respond))
            super().__init__(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    settings = Settings(
        prowlarr_url="http://unused.invalid",
        prowlarr_download_url=None,
        prowlarr_api_key="fake",
        qbit_url="http://unused.invalid",
        qbit_username="fake",
        qbit_password="fake",
    )

    async def scenario():
        assert await resolve_imdb_seasons("tt9901080", settings) == []
        assert await resolve_imdb_seasons("tt9901080", settings) == [1, 2]
        assert await resolve_imdb_seasons("tt9901080", settings) == [1, 2]

    asyncio.run(scenario())
    assert len(calls) == 2


def test_real_api_emits_cold_and_warm_cache_request_statistics(
    wire, monkeypatch, tmp_path, caplog
):
    import importlib
    import json
    from dataclasses import replace
    from mpilot.api.main import app

    wire.qid = "tvseries"
    settings = replace(wire.settings, query_snapshot_dir=str(tmp_path))
    monkeypatch.setattr(
        importlib.import_module("mpilot.api.handle"), "get_settings", lambda: settings
    )
    monkeypatch.setenv("MPILOT_ACQUISITION_API_KEY", "acceptance-key")
    monkeypatch.setenv("MPILOT_ACQUISITION_REQUESTER_API_KEYS", "")
    caplog.set_level(logging.INFO, logger="mpilot.acquisition.telemetry")

    async def scenario():
        async with wire.original_client(
            transport=httpx.ASGITransport(app=app),
            base_url="http://root.acceptance",
            headers={"X-API-Key": "acceptance-key"},
        ) as client:
            responses = [
                await client.post(
                    "/handle",
                    json={
                        "user_message": "tt9901090",
                        "mode": "manual",
                        "user_id": "acceptance",
                    },
                )
                for _ in range(2)
            ]
        assert all(response.status_code == 200 for response in responses)
        data = [response.json() for response in responses]
        assert all(
            row["action"] == "confirm_tv" and row["results"] == [] for row in data
        )
        assert data[0]["query_id"] != data[1]["query_id"]

    asyncio.run(scenario())
    events = [
        json.loads(record.getMessage().split(" ", 1)[1])
        for record in caplog.records
        if record.name == "mpilot.acquisition.telemetry"
    ]
    events = [event for event in events if event["operation"] == "handle"]
    assert len(events) == 2
    assert [row["upstream_requests"] for row in events] == [2, 0]
    assert events[0]["cache"]["metadata"]["miss"] == 1
    assert events[1]["cache"]["metadata"]["hit"] == 1
    assert all(row["stages"]["metadata"]["duration_ms"] > 0 for row in events)
    assert sum(wire.calls.values()) == 2
    serialized = json.dumps(events)
    assert "tt9901090" not in serialized
    assert "Acceptance Movie" not in serialized
    assert "acceptance-key" not in serialized


def test_cancelled_initiator_keeps_later_shared_http_attempts_observable(wire, caplog):
    import json
    import pytest

    caplog.set_level(logging.INFO, logger="mpilot.acquisition.telemetry")

    async def one_request():
        with telemetry.search_request("acceptance_cancel"):
            return await resolve_imdb_metadata("tt9901003", wire.settings)

    async def scenario():
        wire.gate, wire.entered = asyncio.Event(), asyncio.Event()
        initiator = asyncio.create_task(one_request())
        await asyncio.wait_for(wire.entered.wait(), 1)
        follower = asyncio.create_task(one_request())
        await asyncio.sleep(0)
        initiator.cancel()
        with pytest.raises(asyncio.CancelledError):
            await initiator
        wire.gate.set()
        assert (await asyncio.wait_for(follower, 1))["imdb_id"] == "tt9901003"

    asyncio.run(scenario())
    events = [
        json.loads(record.getMessage().split(" ", 1)[1])
        for record in caplog.records
        if record.name == "mpilot.acquisition.telemetry"
    ]
    completed = [row for row in events if row["event"] == "search_request_completed"]
    late = [row for row in events if row["event"] == "search_request_late_upstream"]
    assert len(completed) == 2
    assert (
        sum(row["upstream_requests"] for row in completed) + len(late)
        == sum(wire.calls.values())
        == 2
    )
    cancelled = next(row for row in completed if row["status"] == "error")
    assert all(
        row["request_id"] == cancelled["request_id"] and not row["failed"]
        for row in late
    )
    assert len(late) == 2
