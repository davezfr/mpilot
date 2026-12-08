from __future__ import annotations

import asyncio
import fcntl
import re
from collections.abc import Mapping
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import qbittorrentapi

from mpilot.acquisition.config import Settings
from mpilot.acquisition.domain.save_paths import validate_save_path_override

RssPhase = Literal["preflight", "activate"]
_FEED_NAME = "Episodes"
_TITLE_SEPARATOR = r"[ ._]+"
_SINGLE_EPISODE = (
    r"S[0-9]{2}E[0-9]{2,3}(?![a-z0-9])"
    r"(?![ ._-]*(?:to[ ._-]*)?E[0-9])"
    r"(?![ ._]*(?:-+|to)[ ._]*[0-9]{1,3}(?![a-z0-9]))"
    r"(?!.*[ ._-](?:S[0-9]{1,2}E[0-9]+|[0-9]{1,2}x[0-9]+|(?:season|episode)[ ._-]*[0-9]+|complete|batch|pack)(?![a-z0-9]))"
)


class _RssBlocked(Exception):
    def __init__(self, status: str, reason: str) -> None:
        self.status = status
        self.reason = reason


async def ensure_tv_subscription_rss(
    settings: Settings, *, imdb_id: str, release_title: str, phase: RssPhase, feed_fingerprint: str
) -> dict[str, Any]:
    title = release_title.strip()
    title_parts = re.split(r"[ ._]+", title)
    if not any(char.isalnum() for char in title) or any(
        not char.isprintable() for char in release_title
    ):
        return _result("blocked", reason="invalid_release_title")

    pattern = r"(?i)^(?#MPilot TV subscription)" + _TITLE_SEPARATOR.join(
        re.escape(part) for part in title_parts if part
    ) + _TITLE_SEPARATOR + _SINGLE_EPISODE
    try:
        save_path = validate_save_path_override(settings.qbitlarr_save_path_tv, settings)
    except ValueError:
        return _result("blocked", reason="invalid_tv_save_path")

    return await asyncio.to_thread(_run_rss, settings, imdb_id, pattern, save_path, phase, feed_fingerprint)


def _run_rss(
    settings: Settings, imdb_id: str, pattern: str, save_path: str, phase: RssPhase,
    feed_fingerprint: str,
) -> dict[str, Any]:
    try:
        with qbittorrentapi.Client(
            host=settings.qbit_url,
            username=settings.qbit_username,
            password=settings.qbit_password,
            REQUESTS_ARGS={"timeout": settings.request_timeout_seconds},
            RAISE_NOTIMPLEMENTEDERROR_FOR_UNIMPLEMENTED_API_ENDPOINTS=True,
            SIMPLE_RESPONSES=True,
        ) as client:
            client.auth_log_in()
            name = f"MPilot TV {imdb_id}"
            if phase == "preflight":
                return _ensure_rule(client, name, pattern, save_path, phase, feed_fingerprint)

            # setRule is an upsert. Serialize writers sharing the API's data directory.
            lock_path = Path(settings.query_snapshot_dir).expanduser() / ".tv-subscription-rss.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with lock_path.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                return _ensure_rule(client, name, pattern, save_path, phase, feed_fingerprint)
    except _RssBlocked as exc:
        return _result(exc.status, reason=exc.reason)
    except NotImplementedError:
        return _result("unavailable", reason="rss_api_unsupported")
    except (qbittorrentapi.APIError, OSError, ValueError):
        return _result("unavailable", reason="rss_api_failed")


def _ensure_rule(
    client: qbittorrentapi.Client, name: str, pattern: str, save_path: str, phase: RssPhase,
    feed_fingerprint: str,
) -> dict[str, Any]:
    api_version = client.app.web_api_version
    if not isinstance(api_version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", api_version):
        return _result("unavailable", reason="invalid_rss_api_version")
    if tuple(map(int, api_version.split("."))) < (2, 5, 1):
        return _result("unavailable", reason="rss_api_unsupported")
    _require_rss_enabled(client)
    feed = _episodes_feed(client, feed_fingerprint)
    fields = {
        "useRegex": True,
        "mustContain": pattern,
        "mustNotContain": "",
        "episodeFilter": "",
        "smartFilter": True,
        "affectedFeeds": [feed["url"]],
        "ignoreDays": 0,
        "savePath": save_path,
        "assignedCategory": "",
        "addPaused": False,
    }

    current = _read_rule(client, name, fields)
    if current and current["enabled"]:
        return _result("active")
    if phase == "preflight":
        return _result("ready")

    if current is None:
        client.rss_set_rule(rule_name=name, rule_def={**fields, "enabled": False})
        current = _read_rule(client, name, fields)
        if current is None or current["enabled"]:
            return _result("conflict", reason="disabled_rule_unverified")

    matched = client.rss_matching_articles(rule_name=name)
    if not isinstance(matched, Mapping) or any(
        key != _FEED_NAME or not isinstance(titles, list)
        or any(not isinstance(title, str) for title in titles)
        for key, titles in matched.items()
    ):
        return _result("unavailable", reason="invalid_preview")
    server_count = len(matched.get(_FEED_NAME, []))
    if server_count:
        return _result("backlog", matching_count=server_count)

    # An empty qBittorrent match map can also mean the feed disappeared. Check the
    # current cache and pattern independently before submitting the enabling write.
    _require_rss_enabled(client)
    latest = _episodes_feed(client, feed_fingerprint)
    if latest["url"] != feed["url"] or latest.get("uid") != feed.get("uid"):
        return _result("conflict", reason="feed_changed")
    cached_count = sum(bool(re.match(pattern, article["title"])) for article in latest["articles"])
    if cached_count:
        return _result("backlog", matching_count=cached_count)

    latest_rule = _read_rule(client, name, fields)
    if latest_rule != current:
        return _result("conflict", reason="rule_changed")
    client.rss_set_rule(rule_name=name, rule_def={**current, "enabled": True})
    active = _read_rule(client, name, fields)
    if active is None or not active["enabled"]:
        return _result("conflict", reason="enabled_rule_unverified")
    return _result("active")


def _require_rss_enabled(client: qbittorrentapi.Client) -> None:
    preferences = client.app_preferences()
    if not isinstance(preferences, Mapping):
        raise _RssBlocked("unavailable", "invalid_preferences")
    if preferences.get("rss_processing_enabled") is not True:
        raise _RssBlocked("blocked", "rss_processing_disabled")
    if preferences.get("rss_auto_downloading_enabled") is not True:
        raise _RssBlocked("blocked", "rss_auto_download_disabled")


def _episodes_feed(client: qbittorrentapi.Client, feed_fingerprint: str) -> Mapping[str, Any]:
    items = client.rss_items(include_feed_data=True)
    if not isinstance(items, Mapping):
        raise _RssBlocked("unavailable", "invalid_feed_list")
    candidates = _named_feeds(items)
    if not candidates:
        raise _RssBlocked("blocked", "episodes_feed_missing")
    if len(candidates) != 1:
        raise _RssBlocked("conflict", "episodes_feed_ambiguous")
    feed = candidates[0]
    if not _is_episodefeed_url(feed["url"]):
        raise _RssBlocked("blocked", "episodes_feed_origin_invalid")
    if not compare_digest(sha256(feed["url"].encode("utf-8")).hexdigest(), feed_fingerprint):
        raise _RssBlocked("blocked", "episodes_feed_account_mismatch")
    if feed.get("hasError") is not False or feed.get("isLoading") is not False:
        raise _RssBlocked("unavailable", "episodes_feed_not_ready")
    articles = feed.get("articles")
    if not isinstance(articles, list) or any(
        not isinstance(article, Mapping) or not isinstance(article.get("title"), str)
        for article in articles
    ):
        raise _RssBlocked("unavailable", "invalid_feed_cache")
    return feed


def _named_feeds(items: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    feeds = []
    for name, item in items.items():
        if not isinstance(item, Mapping):
            continue
        if isinstance(item.get("url"), str):
            if name == _FEED_NAME:
                feeds.append(item)
        else:
            feeds.extend(_named_feeds(item))
    return feeds


def _is_episodefeed_url(value: str) -> bool:
    if any(char.isspace() or not char.isprintable() for char in value) or "\\" in value:
        return False
    try:
        parsed = urlsplit(value)
        return (
            parsed.scheme == "https"
            and parsed.netloc.casefold() in {"episodefeed.com", "episodefeed.com:443"}
            and "#" not in value
        )
    except ValueError:
        return False


def _read_rule(
    client: qbittorrentapi.Client, name: str, fields: dict[str, Any]
) -> Mapping[str, Any] | None:
    rules = client.rss_rules()
    if not isinstance(rules, Mapping):
        raise _RssBlocked("unavailable", "invalid_rule_list")
    if name not in rules:
        return None
    rule = rules[name]
    if not isinstance(rule, Mapping) or not isinstance(rule.get("enabled"), bool):
        raise _RssBlocked("conflict", "existing_rule_incompatible")

    # qBittorrent 4.6+ also exposes canonical nested torrent options. A valid
    # legacy savePath alone is insufficient if those options route it elsewhere.
    torrent_params = rule.get("torrentParams")
    if "torrentParams" in rule and (
        not isinstance(torrent_params, Mapping)
        or torrent_params.get("save_path") != fields["savePath"]
        or torrent_params.get("use_auto_tmm") is not False
        or torrent_params.get("stopped") is not False
        or torrent_params.get("category") != fields["assignedCategory"]
    ):
        raise _RssBlocked("conflict", "existing_rule_incompatible")
    if any(type(rule.get(key)) is not type(value) or rule[key] != value for key, value in fields.items()):
        raise _RssBlocked("conflict", "existing_rule_incompatible")
    return rule


def _result(status: str, **params: Any) -> dict[str, Any]:
    return {"status": status, "message_key": f"tv_subscription.rss_{status}", "message_params": params}
