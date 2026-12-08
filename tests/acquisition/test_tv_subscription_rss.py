from __future__ import annotations

import asyncio
import re
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest

from mpilot.acquisition.client import AcquisitionApiClient, AcquisitionApiError
from mpilot.acquisition.config import Settings
from mpilot.acquisition.services import tv_subscription_rss as rss
from mpilot.api import tv_subscriptions
from mpilot.api.main import app

_FEED_URL = "https://episodefeed.com/private/feed?token=redaction-fixture"
_FEED_FINGERPRINT = sha256(_FEED_URL.encode("utf-8")).hexdigest()
_RULE = "MPilot TV tt1234567"
_REQUEST = {
    "imdb_id": "tt1234567",
    "release_title": "A (Show)+",
    "requester_id": "owner",
    "feed_fingerprint": _FEED_FINGERPRINT,
}


class FakeQbit:
    def __init__(self):
        self.app = SimpleNamespace(web_api_version="2.11.5")
        self.preferences = {"rss_processing_enabled": True, "rss_auto_downloading_enabled": True}
        self.feed = {
            "url": _FEED_URL, "uid": "episodes-id",
            "hasError": False, "isLoading": False, "articles": [],
        }
        self.items = {"Directory": {"Episodes": self.feed}}
        self.rules = {"Manual rule": {"enabled": True}}
        self.preview = {}
        self.writes = []
        self.retain_enable_write = True

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        pass

    def auth_log_in(self):
        pass

    def app_preferences(self):
        return deepcopy(self.preferences)

    def rss_items(self, *, include_feed_data):
        assert include_feed_data is True
        return deepcopy(self.items)

    def rss_rules(self):
        return deepcopy(self.rules)

    def rss_set_rule(self, *, rule_name, rule_def):
        self.writes.append((rule_name, rule_def["enabled"]))
        if not rule_def["enabled"] or self.retain_enable_write:
            self.rules[rule_name] = {
                **rule_def,
                "torrentParams": {
                    "save_path": rule_def["savePath"],
                    "use_auto_tmm": False,
                    "stopped": False,
                    "category": rule_def["assignedCategory"],
                },
            }

    def rss_matching_articles(self, *, rule_name):
        assert rule_name == _RULE
        assert self.rules[rule_name]["enabled"] is False
        return deepcopy(self.preview)


@pytest.fixture
def backend(monkeypatch, tmp_path):
    qbit = FakeQbit()
    settings = Settings(
        prowlarr_url="http://indexer.invalid", prowlarr_api_key="test-key",
        prowlarr_download_url=None, qbit_url="http://qbit.invalid",
        qbit_username="test-user", qbit_password="test-password",
        query_snapshot_dir=str(tmp_path), qbitlarr_save_path_tv="/media/shows/",
    )
    monkeypatch.setattr(rss.qbittorrentapi, "Client", lambda **_: qbit)
    monkeypatch.setattr(tv_subscriptions, "get_settings", lambda: settings)
    monkeypatch.setenv("MPILOT_TV_RSS_OWNER_REQUESTER_ID", "owner")
    monkeypatch.setenv("MPILOT_ACQUISITION_API_KEY", "admin-key")
    monkeypatch.setenv(
        "MPILOT_ACQUISITION_REQUESTER_API_KEYS",
        '{"owner":"owner-key","another":"another-key"}',
    )
    return qbit


def _client_request(phase, *, key="owner-key", requester_id="owner", **overrides):
    async def request():
        client = AcquisitionApiClient(
            "http://testserver", api_key=key,
            transport=httpx.ASGITransport(app=app),
        )
        return await client.ensure_tv_subscription_rss(
            **{**_REQUEST, **overrides, "requester_id": requester_id, "phase": phase}
        )

    return asyncio.run(request())


def test_readonly_preflight_then_activation_and_idempotent_readback(backend, tmp_path):
    assert _client_request("preflight")["status"] == "ready"
    assert backend.writes == []
    assert not list(tmp_path.iterdir())
    assert _client_request("activate")["status"] == "active"
    assert _client_request("preflight")["status"] == "active"
    assert _client_request("activate")["status"] == "active"
    assert _client_request("activate", feed_fingerprint="0" * 64)["status"] == "blocked"
    assert backend.writes == [(_RULE, False), (_RULE, True)]
    assert backend.rules["Manual rule"] == {"enabled": True}
    rule = backend.rules[_RULE]
    assert rule["affectedFeeds"] == [_FEED_URL]
    assert rule["savePath"] == "/media/shows"
    assert rule["smartFilter"] is True
    pattern = re.compile(rule["mustContain"])
    assert pattern.search("A.(Show)+.S03E04.1080p.WEB")
    assert pattern.search("A (Show)+ S03E04-1080p")
    for rejected in (
        "Other.A.(Show)+.S03E04", "A.Show.S03E04", "A.(Show)+.Extra.S03E04",
        "A.(Show)+.S03.1080p", "A.(Show)+.S03E04E05", "A.(Show)+.S03E04-05",
        "A.(Show)+.S03E04.to.E05", "A.(Show)+.S03E04.S03E05", "A.(Show)+.S03E04.Pack",
    ):
        assert not pattern.search(rejected), rejected


@pytest.mark.parametrize("from_server", [False, True])
def test_backlog_keeps_rule_disabled_and_retry_checks_again(backend, from_server):
    title = "A.(Show)+.S03E04.1080p"
    if from_server:
        backend.preview = {"Episodes": [title]}
    else:
        backend.feed["articles"] = [{"title": title, "torrentURL": _FEED_URL}]

    for _ in range(2):
        result = _client_request("activate")
        assert result["status"] == "backlog"
        assert result["message_params"] == {"matching_count": 1}
        assert _FEED_URL not in str(result)
    assert backend.writes == [(_RULE, False)]
    assert backend.rules[_RULE]["enabled"] is False


@pytest.mark.parametrize("url", [
    "http://episodefeed.com/feed",
    "https://episodefeed.com.example.org/feed",
    "https://user@episodefeed.com/feed",
    "https://episodefeed.com:444/feed",
    "https://episodefeed.com/feed#fragment",
])
def test_untrusted_feed_origin_is_blocked_without_writes(backend, url):
    backend.feed["url"] = url
    assert _client_request("activate")["message_params"]["reason"] == "episodes_feed_origin_invalid"
    assert backend.writes == []


@pytest.mark.parametrize("phase", ["preflight", "activate"])
def test_wrong_feed_fingerprint_is_blocked_without_writes(backend, phase):
    fingerprint = "0" * 64
    result = _client_request(phase, feed_fingerprint=fingerprint)
    assert result["status"] == "blocked"
    assert result["message_params"] == {"reason": "episodes_feed_account_mismatch"}
    assert _FEED_FINGERPRINT not in str(result)
    assert fingerprint not in str(result)
    assert _FEED_URL not in str(result)
    assert backend.writes == []


def test_validation_error_does_not_echo_fingerprint(backend):
    with pytest.raises(AcquisitionApiError) as malformed:
        _client_request("activate", imdb_id="")
    assert malformed.value.status_code == 422
    assert str(malformed.value) == "Invalid TV subscription RSS request"
    with pytest.raises(AcquisitionApiError) as uppercase:
        _client_request("activate", feed_fingerprint=_FEED_FINGERPRINT.upper())
    assert uppercase.value.status_code == 422
    assert str(uppercase.value) == "Invalid TV subscription RSS request"
    assert backend.writes == []


def test_feed_account_change_during_preview_keeps_rule_disabled(backend, monkeypatch):
    def account_changed(**_):
        backend.feed["url"] = "https://episodefeed.com/private/feed?token=other-account"
        return {}

    monkeypatch.setattr(backend, "rss_matching_articles", account_changed)
    result = _client_request("activate")
    assert result["message_params"] == {"reason": "episodes_feed_account_mismatch"}
    assert backend.writes == [(_RULE, False)]
    assert backend.rules[_RULE]["enabled"] is False


def test_duplicate_named_feeds_and_rule_collision_are_never_overwritten(backend):
    backend.items["Episodes"] = deepcopy(backend.feed)
    assert _client_request("activate")["message_params"]["reason"] == "episodes_feed_ambiguous"
    del backend.items["Episodes"]
    backend.rules[_RULE] = {"enabled": False, "mustContain": "Manual"}
    assert _client_request("activate")["status"] == "conflict"
    assert backend.rules[_RULE]["mustContain"] == "Manual"
    assert backend.writes == []


def test_disabled_rss_and_unconfirmed_enable(backend):
    backend.preferences["rss_auto_downloading_enabled"] = False
    assert _client_request("activate")["status"] == "blocked"
    assert backend.writes == []
    backend.preferences["rss_auto_downloading_enabled"] = True
    backend.retain_enable_write = False
    assert _client_request("activate")["message_params"]["reason"] == "enabled_rule_unverified"
    assert backend.rules[_RULE]["enabled"] is False


def test_preview_failure_stays_disabled_and_redacts_upstream_errors(backend, monkeypatch):
    def failed_preview(**_):
        raise rss.qbittorrentapi.APIError(_FEED_URL)

    monkeypatch.setattr(backend, "rss_matching_articles", failed_preview)
    result = _client_request("activate")
    assert result["status"] == "unavailable"
    assert _FEED_URL not in str(result)
    assert backend.writes == [(_RULE, False)]
    assert backend.rules[_RULE]["enabled"] is False


def test_concurrent_activation_has_one_create_and_one_enable(backend):
    async def activate_twice():
        client = AcquisitionApiClient(
            "http://testserver", api_key="owner-key",
            transport=httpx.ASGITransport(app=app),
        )
        return await asyncio.gather(
            client.ensure_tv_subscription_rss(**_REQUEST, phase="activate"),
            client.ensure_tv_subscription_rss(**_REQUEST, phase="activate"),
        )

    assert [result["status"] for result in asyncio.run(activate_twice())] == ["active", "active"]
    assert backend.writes == [(_RULE, False), (_RULE, True)]


def test_owner_scope_and_internal_api_shape(backend, monkeypatch):
    with pytest.raises(AcquisitionApiError) as forbidden:
        _client_request("activate", key="another-key")
    assert forbidden.value.status_code == 403
    with pytest.raises(AcquisitionApiError) as admin_for_other:
        _client_request("activate", key="admin-key", requester_id="another")
    assert admin_for_other.value.status_code == 403
    assert _client_request("preflight", key="admin-key")["status"] == "ready"
    monkeypatch.delenv("MPILOT_TV_RSS_OWNER_REQUESTER_ID")
    assert _client_request("activate")["message_params"] == {"reason": "owner_not_configured"}
    assert "/tv-subscriptions/rss" not in app.openapi()["paths"]
    assert backend.writes == []


def test_unauthenticated_loopback_cannot_authorize_rss(backend, monkeypatch):
    for key in ("QBITLARR_API_KEY", "QBITLARR_REQUESTER_API_KEYS",
                "MPILOT_ACQUISITION_API_KEY", "MPILOT_ACQUISITION_REQUESTER_API_KEYS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MPILOT_ALLOW_UNAUTHENTICATED_LOOPBACK", "true")
    with pytest.raises(AcquisitionApiError) as forbidden:
        _client_request("activate", key=None)
    assert forbidden.value.status_code == 403
    assert backend.writes == []
