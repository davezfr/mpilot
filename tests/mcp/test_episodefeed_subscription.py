import asyncio
import json
import subprocess
from collections import Counter

import pytest

from mpilot.mcp import episodefeed_subscription as episodefeed


_IMDB = "tt14688458"
_SHOW = "15919"
_EDIT = "/my-shows/321/edit"
_FEED = "9" * 64
_OTHER_FEED = "2" * 64


class OpenCLI:
    def __init__(self):
        self.targets = set()
        self.calls = []
        self.actions = []
        self.path = None
        self.exists = False
        self.new_only = True
        self.lookup_selectable = True
        self.prepared = False
        self.persist = True
        self.lose_save_result = False
        self.lose_create_result = False
        self.close_actually_closes = True
        self.feed_fingerprint = _FEED
        self.change_account_after_save = False

    def __call__(self, args, **kwargs):
        assert args[:2] == ["opencli", "browser"]
        assert args[-6:-3] == ["--profile", "dedicated-profile", "--session"]
        assert args[-3].startswith("mpilot-episodefeed-")
        assert args[-2:] == ["--window", "background"]
        assert kwargs["stderr"] == subprocess.DEVNULL
        command = args[2:-6]
        self.calls.append(command)
        match command:
            case ["tab", "list"]:
                value = [{"page": target} for target in self.targets]
            case ["tab", "new", "https://episodefeed.com/"]:
                self.targets.add("owned-tab")
                if self.lose_create_result:
                    raise subprocess.TimeoutExpired("opencli", 25)
                value = {"page": "owned-tab", "url": "https://episodefeed.com/"}
            case ["tab", "close", "owned-tab"]:
                if self.close_actually_closes:
                    self.targets.remove("owned-tab")
                value = {"closed": "owned-tab"}
            case ["open", url, "--tab", "owned-tab"]:
                assert self.targets == {"owned-tab"}
                self.path = url.removeprefix("https://episodefeed.com")
                assert url == f"https://episodefeed.com{self.path}"
                value = {"page": "owned-tab", "url": url}
            case ["eval", script, "--tab", "owned-tab"]:
                facts = json.loads("{" + script.rsplit(")({", 1)[1][:-1])
                action = facts["action"]
                self.actions.append(action)
                value = self.evaluate(action, facts)
            case _:
                pytest.fail(f"Unexpected OpenCLI command {command[:2]}")
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"ok": True, "data": value}))

    def evaluate(self, action, facts):
        match action:
            case "feed":
                assert self.path == "/my-feed"
                return {"status": "feed_found", "feed_fingerprint": self.feed_fingerprint}
            case "lookup":
                assert self.path == f"/my-shows/add?imdb={facts['imdb']}"
                return {"status": "found", "release_title": "Silo", "show_id": _SHOW,
                        "selectable": self.lookup_selectable}
            case "list":
                assert self.path == "/my-shows"
                assert facts["showId"] == _SHOW
                return {"status": "existing", "edit_path": _EDIT} if self.exists else {"status": "missing"}
            case "read_preference":
                assert self.path == facts["editPath"] == _EDIT
                return {"status": "subscribed" if self.new_only else "preference_conflict"}
            case "select":
                assert facts["showId"] == _SHOW
                assert self.path == f"/my-shows/add?imdb={facts['imdb']}"
                return {"status": "selected"}
            case "set_preference":
                assert self.actions[-2] == "select"
                self.prepared = True
                return {"status": "preference_set"}
            case "save":
                assert self.prepared
                if self.persist:
                    self.exists = True
                if self.change_account_after_save:
                    self.feed_fingerprint = _OTHER_FEED
                if self.lose_save_result:
                    raise subprocess.TimeoutExpired("opencli", 25)
                return {"status": "save_clicked"}
            case _:
                pytest.fail(f"Unexpected action {action}")


@pytest.fixture
def cli(monkeypatch):
    stub = OpenCLI()
    monkeypatch.setattr(episodefeed.subprocess, "run", stub)
    monkeypatch.setattr(episodefeed.time, "sleep", lambda seconds: None)
    return stub


@pytest.fixture
def adapter():
    return episodefeed.EpisodeFeedSubscription("dedicated-profile")


def test_lookup_is_read_only(adapter, cli):
    assert asyncio.run(adapter.inspect(_IMDB)) == {
        "status": "found", "show_id": _SHOW, "release_title": "Silo", "feed_fingerprint": _FEED,
    }
    assert cli.actions == ["lookup", "list", "feed"]
    assert cli.calls[-3:] == [["tab", "list"], ["tab", "close", "owned-tab"], ["tab", "list"]]
    assert not cli.targets


@pytest.mark.parametrize("lose_save_result", [False, True])
def test_save_requires_preference_and_independent_readback(adapter, cli, lose_save_result):
    cli.lose_save_result = lose_save_result
    assert asyncio.run(adapter.subscribe(_IMDB, _SHOW, feed_fingerprint=_FEED))["status"] == "subscribed"
    assert cli.actions == [
        "lookup", "list", "feed", "select", "set_preference", "save", "list", "read_preference", "feed",
    ]
    assert not cli.targets
    # An explicit repeat inspects the existing preference without resaving it.
    cli.lookup_selectable = False
    assert asyncio.run(adapter.subscribe(_IMDB, _SHOW, feed_fingerprint=_FEED))["status"] == "subscribed"
    assert Counter(cli.actions)["save"] == 1


@pytest.mark.parametrize("persists", [False, True])
def test_save_without_new_only_readback_is_unverified(adapter, cli, persists):
    cli.persist = persists
    cli.new_only = False
    assert asyncio.run(adapter.subscribe(_IMDB, _SHOW, feed_fingerprint=_FEED))["status"] == "save_unverified"
    assert Counter(cli.actions)["save"] == 1
    assert not cli.targets


def test_existing_preference_conflict_is_never_rewritten(adapter, cli):
    cli.exists = True
    cli.new_only = False
    cli.lookup_selectable = False
    assert asyncio.run(adapter.subscribe(_IMDB, _SHOW, feed_fingerprint=_FEED))["status"] == "preference_conflict"
    assert cli.actions == ["lookup", "list", "read_preference", "feed"]


def test_selected_identity_is_revalidated(adapter, cli):
    assert asyncio.run(adapter.subscribe(_IMDB, "200", feed_fingerprint=_FEED))["status"] == "identity_mismatch"
    assert cli.actions == ["lookup"]
    assert not cli.targets


def test_feed_mismatch_never_reaches_preferences_or_save(adapter, cli):
    result = asyncio.run(adapter.subscribe(_IMDB, _SHOW, feed_fingerprint=_OTHER_FEED))
    assert result == {"status": "feed_mismatch"}
    assert cli.actions == ["lookup", "list", "feed"]
    assert not cli.targets


def test_invalid_feed_evidence_cannot_escape_adapter(adapter, cli):
    cli.feed_fingerprint = "invalid"
    assert asyncio.run(adapter.inspect(_IMDB)) == {"status": "unavailable"}
    assert cli.actions == ["lookup", "list", "feed"]


def test_feed_change_after_save_prevents_success(adapter, cli):
    cli.change_account_after_save = True
    result = asyncio.run(adapter.subscribe(_IMDB, _SHOW, feed_fingerprint=_FEED))
    assert result == {"status": "save_unverified", "show_id": _SHOW, "release_title": "Silo"}
    assert cli.actions[-2:] == ["read_preference", "feed"]
    assert Counter(cli.actions)["save"] == 1
    assert not cli.targets


def test_existing_tab_in_session_is_never_closed(adapter, cli):
    cli.targets.add("pre-existing-tab")
    assert asyncio.run(adapter.inspect(_IMDB))["status"] == "unavailable"
    assert cli.calls == [["tab", "list"]]
    assert cli.targets == {"pre-existing-tab"}


def test_lost_create_result_cleans_up_fresh_session(adapter, cli):
    cli.lose_create_result = True
    assert asyncio.run(adapter.inspect(_IMDB)) == {"status": "unavailable"}
    assert cli.calls[-3:] == [["tab", "list"], ["tab", "close", "owned-tab"], ["tab", "list"]]
    assert not cli.targets


def test_failed_cleanup_does_not_change_confirmed_subscription(adapter, cli):
    cli.close_actually_closes = False
    result = asyncio.run(adapter.subscribe(_IMDB, _SHOW, feed_fingerprint=_FEED))
    assert result["status"] == "subscribed"
    assert result["cleanup_verified"] is False


def test_configuration_requires_explicit_profile(monkeypatch):
    monkeypatch.delenv("MPILOT_EPISODEFEED_OPENCLI_PROFILE", raising=False)
    monkeypatch.setattr(episodefeed.shutil, "which", lambda candidate: "/example/opencli")
    assert episodefeed.EpisodeFeedSubscription.from_env() is None
    monkeypatch.setenv("MPILOT_EPISODEFEED_OPENCLI_PROFILE", " dedicated-profile ")
    monkeypatch.setenv("MPILOT_EPISODEFEED_OPENCLI_SESSION", "qbot-episodefeed")
    configured = episodefeed.EpisodeFeedSubscription.from_env()
    assert configured == episodefeed.EpisodeFeedSubscription(
        "dedicated-profile", "/example/opencli", "qbot-episodefeed",
    )
