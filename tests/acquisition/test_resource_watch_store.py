from __future__ import annotations

import json

import pytest

from mpilot.mcp.resource_watch_store import (
    WEEK_SECONDS,
    ResourceWatchStore,
    default_resource_watch_store_path,
)


def _add(
    store: ResourceWatchStore, *, requester_id: str = "user-a", now: float = 100.0
):
    return store.add(
        imdb_id="tt1234567",
        title="Example Movie",
        requester_id=requester_id,
        notification_target=f"telegram:{requester_id}",
        notification_language="fr",
        now=now,
    )


def test_default_path_is_sibling_of_download_watch_store(monkeypatch, tmp_path):
    download_path = tmp_path / "download-notification-watches.json"
    monkeypatch.delenv("MPILOT_RESOURCE_WATCH_STORE_PATH", raising=False)
    monkeypatch.setattr(
        "mpilot.mcp.resource_watch_store.default_watch_store_path",
        lambda: download_path,
    )

    assert default_resource_watch_store_path() == tmp_path / "resource-watches.json"

    configured = tmp_path / "configured.json"
    monkeypatch.setenv("MPILOT_RESOURCE_WATCH_STORE_PATH", str(configured))
    assert default_resource_watch_store_path() == configured


def test_watch_persists_across_restart_and_first_check_is_one_week_later(tmp_path):
    path = tmp_path / "resource-watches.json"
    created = _add(ResourceWatchStore(path), now=100.0)

    assert created["next_check_at"] == 100.0 + WEEK_SECONDS
    restarted = ResourceWatchStore(path)
    assert restarted.list_for("user-a") == [created]
    assert restarted.claim_due(now=created["next_check_at"] - 0.01) == []
    claimed = restarted.claim_due(now=created["next_check_at"])
    assert [row["watch_id"] for row in claimed] == [created["watch_id"]]


def test_active_watch_deduplicates_per_imdb_and_requester_but_not_across_users(
    tmp_path,
):
    store = ResourceWatchStore(tmp_path / "resource-watches.json")
    first = _add(store)
    duplicate = store.add(
        imdb_id="TT1234567",
        title="Updated title",
        requester_id="user-a",
        notification_target="telegram:new-target",
        now=500.0,
    )
    other_user = _add(store, requester_id="user-b", now=500.0)

    assert duplicate["watch_id"] == first["watch_id"]
    assert duplicate["next_check_at"] == first["next_check_at"]
    assert duplicate["title"] == "Updated title"
    assert duplicate["notification_target"] == "telegram:new-target"
    assert duplicate["notification_language"] == "en"
    assert other_user["watch_id"] != first["watch_id"]
    assert len(store.list_for("user-a")) == 1
    assert len(store.list_for("user-b")) == 1


def test_cancel_is_requester_scoped_and_invalidates_an_active_claim(
    tmp_path, monkeypatch
):
    store = ResourceWatchStore(tmp_path / "resource-watches.json")
    first = _add(store, requester_id="user-a", now=0.0)
    _add(store, requester_id="user-b", now=0.0)
    claimed = store.claim_due(now=WEEK_SECONDS)[0]
    monkeypatch.setattr(
        "mpilot.mcp.resource_watch_store.time.time", lambda: WEEK_SECONDS + 1
    )
    assert store.is_claim_active(first["watch_id"], claimed["claim_token"])

    assert not store.cancel(imdb_id="tt1234567", requester_id="missing-user")
    assert store.cancel(imdb_id="tt1234567", requester_id="user-a")
    assert not store.is_claim_active(first["watch_id"], claimed["claim_token"])
    assert store.list_for("user-a") == []
    assert len(store.list_for("user-b")) == 1


def test_expired_claim_can_be_reclaimed_and_stale_finish_is_ignored(tmp_path):
    store = ResourceWatchStore(tmp_path / "resource-watches.json")
    watch = _add(store, now=0.0)
    first = store.claim_due(now=WEEK_SECONDS)[0]

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            "mpilot.mcp.resource_watch_store.time.time",
            lambda: WEEK_SECONDS + 900,
        )
        assert not store.is_claim_active(watch["watch_id"], first["claim_token"])
    assert store.claim_due(now=WEEK_SECONDS + 899) == []
    second = store.claim_due(now=WEEK_SECONDS + 900)[0]
    assert second["claim_token"] != first["claim_token"]

    store.finish(
        watch_id=watch["watch_id"],
        claim_token=first["claim_token"],
        outcome="notified",
        now=WEEK_SECONDS + 901,
    )
    active = store.list_for("user-a")[0]
    assert active["claim_token"] == second["claim_token"]


def test_claim_due_defaults_to_one_and_honors_limit(tmp_path):
    store = ResourceWatchStore(tmp_path / "resource-watches.json")
    _add(store, requester_id="user-a", now=0.0)
    _add(store, requester_id="user-b", now=0.0)
    _add(store, requester_id="user-c", now=0.0)

    assert len(store.claim_due(now=WEEK_SECONDS)) == 1
    assert len(store.claim_due(now=WEEK_SECONDS, limit=2)) == 2
    assert store.claim_due(now=WEEK_SECONDS, limit=0) == []


@pytest.mark.parametrize("outcome", ["error", "send_error"])
def test_failed_checks_retry_in_one_hour(tmp_path, outcome):
    store = ResourceWatchStore(tmp_path / f"{outcome}.json")
    watch = _add(store, now=0.0)
    claim = store.claim_due(now=WEEK_SECONDS)[0]

    store.finish(
        watch_id=watch["watch_id"],
        claim_token=claim["claim_token"],
        outcome=outcome,
        now=WEEK_SECONDS + 10,
    )

    active = store.list_for("user-a")[0]
    assert active["next_check_at"] == WEEK_SECONDS + 3610
    assert active["claim_token"] is None
    assert store.claim_due(now=WEEK_SECONDS + 3609) == []
    assert len(store.claim_due(now=WEEK_SECONDS + 3610)) == 1


def test_empty_reschedules_week_and_notified_is_terminal_with_safe_readd(tmp_path):
    path = tmp_path / "resource-watches.json"
    store = ResourceWatchStore(path)
    original = _add(store, now=0.0)
    claim = store.claim_due(now=WEEK_SECONDS)[0]
    store.finish(
        watch_id=original["watch_id"],
        claim_token=claim["claim_token"],
        outcome="empty",
        now=WEEK_SECONDS + 5,
    )
    assert store.list_for("user-a")[0]["next_check_at"] == 2 * WEEK_SECONDS + 5

    claim = store.claim_due(now=2 * WEEK_SECONDS + 5)[0]
    store.finish(
        watch_id=original["watch_id"],
        claim_token=claim["claim_token"],
        outcome="notified",
        now=2 * WEEK_SECONDS + 6,
    )
    assert store.list_for("user-a") == []

    replacement = _add(store, now=2 * WEEK_SECONDS + 10)
    assert replacement["watch_id"] != original["watch_id"]
    rows = json.loads(path.read_text(encoding="utf-8"))["watches"]
    assert [row["status"] for row in rows] == ["notified", "active"]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"imdb_id": "1234567"}, "imdb_id"),
        ({"requester_id": "  "}, "requester_id"),
        ({"notification_target": ""}, "notification_target"),
    ],
)
def test_add_validates_required_identity_and_target(tmp_path, overrides, message):
    values = {
        "imdb_id": "tt1234567",
        "title": "Example Movie",
        "requester_id": "user-a",
        "notification_target": "telegram:1",
    }
    values.update(overrides)

    with pytest.raises(ValueError, match=message):
        ResourceWatchStore(tmp_path / "resource-watches.json").add(**values)
