from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from mpilot.acquisition.client import AcquisitionApiClient
from mpilot.mcp.resource_monitor import (
    ResourceAvailabilityNotifier, offer_resource_watch, register_movie_watch,
)
from mpilot.mcp.resource_watch_store import ResourceWatchStore, WEEK_SECONDS


IMDB = "tt1234567"


def snapshot(owner="telegram:123", status="complementary_empty", media_type="movie"):
    return {"status": status, "request": {"requester_id": owner, "imdb_id": IMDB,
            "canonical_title": "Example", "media_type": media_type},
            "snapshots": [{"results": []}, {"results": []}]}


def response(status="complementary_empty", results=None):
    return {"imdb_id": IMDB, "media_type": "movie", "query_id": "query-one",
            "snapshot_status": status, "results": results if results is not None else []}


def client_for(data=None):
    client = AcquisitionApiClient("http://unused", requester_id="telegram:123")
    client.get_query_snapshot = AsyncMock(return_value=data or snapshot())
    return client


def test_consent_owner_and_target_required(tmp_path):
    store = ResourceWatchStore(tmp_path / "watches.json")
    client = client_for()
    kwargs = dict(query_id="query-one", requester_id="telegram:123")
    assert asyncio.run(register_movie_watch(client, store, confirmed=False, **kwargs))["status"] == "confirmation_required"
    client.get_query_snapshot.assert_not_called()
    assert not store.list_for("telegram:123")
    for data, override in [(snapshot(owner="telegram:456"), {}),
                           (snapshot(media_type="tv"), {}),
                           (snapshot(status="complementary_error"), {}),
                           (snapshot(), {"notification_target": "telegram:456"}),
                           (snapshot(), {"requester_id": "telegram:456"})]:
        with pytest.raises((ValueError, RuntimeError)):
            asyncio.run(register_movie_watch(client_for(data), store, confirmed=True, **(kwargs | override)))
    result = asyncio.run(register_movie_watch(client, store, confirmed=True, **kwargs))
    assert result["watch"]["imdb_id"] == IMDB
    assert "notification_target" not in result["watch"]
    assert len(store.list_for("telegram:123")) == 1


def test_prior_results_prevent_monitor_registration(tmp_path):
    data = snapshot()
    data["snapshots"][0]["results"] = [{"title": "available"}]
    with pytest.raises(ValueError):
        asyncio.run(register_movie_watch(client_for(data), ResourceWatchStore(tmp_path / "w.json"),
                    query_id="query-one", requester_id="telegram:123", confirmed=True))


def test_offer_only_after_empty_movie_search():
    assert "resource_watch_offer" in offer_resource_watch(response())
    for overrides in [{"media_type": "tv"}, {"snapshot_status": "complementary_metadata_unavailable"},
                      {"snapshot_status": "imdb_empty"}, {"results": [{"title": "found"}]}]:
        assert "resource_watch_offer" not in offer_resource_watch(response() | overrides)


def due_store(tmp_path, users=("telegram:123",)):
    store = ResourceWatchStore(tmp_path / "watches.json")
    for user in users:
        store.add(imdb_id=IMDB, title="Example", requester_id=user,
                  notification_target=user, notification_language="zh", now=0)
    return store


def test_weekly_poll_uses_manual_identity_and_notifies_once(tmp_path):
    store = due_store(tmp_path, users=("telegram:123", "telegram:456"))
    client = client_for()
    client.handle = AsyncMock(return_value=response("imdb_empty") | {"action": "complementary_search"})
    client.complementary_search = AsyncMock(return_value=response("complementary_ready", [{"title": "Example"}]))
    send = AsyncMock()
    notifier = ResourceAvailabilityNotifier(store=store, client=client, send_message=send)
    # A daemon cycle claims one watch; subsequent cycles process other subscribers.
    asyncio.run(notifier.poll_once())
    asyncio.run(notifier.poll_once())
    asyncio.run(notifier.poll_once())
    assert send.await_count == 2
    assert {call.args[0] for call in send.await_args_list} == {"telegram:123", "telegram:456"}
    assert all("搜到资源" in call.args[1] for call in send.await_args_list)
    assert all(call.kwargs["mode"] == "manual" and call.kwargs["user_message"] == IMDB
               for call in client.handle.await_args_list)


@pytest.mark.parametrize("kind", ["empty", "search_error", "wrong_identity", "send_error"])
def test_unsuccessful_poll_retains_subscription(tmp_path, kind):
    store = due_store(tmp_path)
    client = client_for()
    client.handle = AsyncMock(return_value=response())
    send = AsyncMock()
    if kind == "search_error":
        client.handle.side_effect = RuntimeError("unavailable")
    elif kind == "wrong_identity":
        client.handle.return_value = response("imdb_ready", [{"title": "Other"}]) | {"imdb_id": "tt9999999"}
    elif kind == "send_error":
        client.handle.return_value = response("imdb_ready", [{"title": "Example"}])
        send.side_effect = RuntimeError("delivery failed")
    notifier = ResourceAvailabilityNotifier(store=store, client=client, send_message=send)
    asyncio.run(notifier.poll_once())
    row = store.list_for("telegram:123")[0]
    assert row["status"] == "active"
    assert row["next_check_at"] > WEEK_SECONDS
    asyncio.run(notifier.poll_once())
    assert client.handle.await_count == 1
    if kind != "send_error":
        send.assert_not_called()


def test_cancel_during_search_prevents_notification(tmp_path):
    store = due_store(tmp_path)
    client = client_for()
    async def search(**kwargs):
        store.cancel(imdb_id=IMDB, requester_id="telegram:123")
        return response("imdb_ready", [{"title": "Example"}])
    client.handle = search
    send = AsyncMock()
    asyncio.run(ResourceAvailabilityNotifier(store=store, client=client, send_message=send).poll_once())
    send.assert_not_called()


def test_monitor_offer_has_fresh_consent_card():
    payload = offer_resource_watch(response())
    card = payload["agent_clarify"]
    assert card["choices"] == ["✅", "❌"]
    assert card["response_mapping"][0]["query_id"] == payload["query_id"]
    assert card["response_mapping"][0]["confirmed"] is True
    assert card["response_mapping"][1]["action"] == "decline_movie_monitor"
