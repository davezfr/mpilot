from __future__ import annotations

import asyncio
import json
import logging

from mpilot.acquisition.services.telemetry import search_phase, search_request, upstream_call


def run(coroutine):
    return asyncio.run(coroutine)


def test_parallel_phases_and_upstream_attempts_are_aggregated(caplog):
    async def branch(operation: str):
        with search_phase("indexer"):
            with upstream_call("indexer", "prowlarr", operation):
                await asyncio.sleep(0)

    async def exercise():
        with search_request("search") as telemetry:
            await asyncio.gather(branch("search"), branch("indexer_metadata"))
            return telemetry

    with caplog.at_level(logging.INFO, logger="mpilot.acquisition.telemetry"):
        telemetry = run(exercise())

    payload = json.loads(next(record.getMessage().removeprefix("search_telemetry ") for record in caplog.records))
    assert payload["event"] == "search_request_completed"
    assert payload["request_id"] == telemetry.request_id
    assert payload["upstream_requests"] == 2
    assert payload["stages"]["indexer"]["upstream_requests"] == 2
    assert payload["stages"]["indexer"]["duration_ms"] >= 0
    assert payload["upstream_calls"]["indexer"] == {
        "prowlarr.indexer_metadata": 1,
        "prowlarr.search": 1,
    }


def test_telemetry_does_not_include_caller_input(caplog):
    secret_text = "private title should never be logged"
    with caplog.at_level(logging.INFO, logger="mpilot.acquisition.telemetry"):
        with search_request("handle") as telemetry:
            telemetry.record_cache("metadata", "hit")

    messages = " ".join(record.getMessage() for record in caplog.records)
    assert secret_text not in messages
    payload = json.loads(next(record.getMessage().removeprefix("search_telemetry ") for record in caplog.records))
    assert payload["cache"] == {"metadata": {"hit": 1}}


def test_late_shared_upstream_is_reported_after_initiator_finishes(caplog):
    async def exercise():
        with search_request("cancelled") as telemetry:
            telemetry.finish("error")
            with upstream_call("metadata", "imdb", "metadata_suggestion"):
                await asyncio.sleep(0)

    with caplog.at_level(logging.INFO, logger="mpilot.acquisition.telemetry"):
        run(exercise())

    payloads = [
        json.loads(record.getMessage().removeprefix("search_telemetry "))
        for record in caplog.records
    ]
    assert any(
        payload["event"] == "search_request_late_upstream"
        and payload["request_id"] == next(
            payload["request_id"] for payload in payloads if payload["event"] == "search_request_completed"
        )
        for payload in payloads
    )
