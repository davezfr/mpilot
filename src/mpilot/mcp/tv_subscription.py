"""Qbot's consent and recovery workflow for TV subscriptions."""

from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from copy import copy
from dataclasses import dataclass
from typing import Any

import httpx

from mpilot.acquisition.client import AcquisitionApiError, get_acquisition_client
from mpilot.acquisition.domain.quality import extract_external_movie_id, extract_imdb_id
from mpilot.core.json_store import LockedJsonStore
from mpilot.mcp.acquisition_notifications import default_watch_store_path
from mpilot.mcp.episodefeed_subscription import EpisodeFeedSubscription


_IMDB = re.compile(r"tt[0-9]{7,12}")
_IMDB_LINK = re.compile(
    r"https://(?:www\.|m\.)?imdb\.com/title/(tt[0-9]{7,12})/?(?:\?ref_=[a-z0-9_]{1,96})?",
    re.I,
)
_OFFER_TTL = 15 * 60
_OPERATION_TIMEOUT = 150
_CLAIM_TTL = 300
_PROVIDER_STATUSES = {
    "not_found", "unavailable", "login_required", "preference_conflict",
    "identity_mismatch", "save_unverified", "ambiguous", "feed_mismatch",
}


@dataclass
class _Progress:
    stage: str = "episodefeed"
    episodefeed_saved: bool = False


def _owner() -> str:
    return os.getenv("MPILOT_TV_RSS_OWNER_REQUESTER_ID", "").strip()


def _authorized_requester(requester_id: str | None, owner: str) -> bool:
    if not owner or not requester_id:
        return False
    if requester_id == owner:
        return True
    imessage_owner = os.getenv("MPILOT_TV_RSS_IMESSAGE_OWNER_REQUESTER_ID", "").strip()
    return requester_id == imessage_owner and bool(re.fullmatch(r"imessage:[0-9a-f]{32}", imessage_owner))


def enabled() -> bool:
    return bool(_owner() and EpisodeFeedSubscription.from_env())


def explicit_request(message: str) -> str | None:
    """Return a title or an empty string for explicit acceptance of a fresh offer."""
    match = re.fullmatch(
        r"(?:(?:请(?:帮我)?|我想|我要)\s*)?(?:订阅|訂閱)\s*(.*?)\s*"
        r"|(?:please\s+)?subscribe(?:\s+to)?(?:\s+(.*?))?\s*"
        r"|(?:abonne-moi|abonnez-moi|s'abonner)(?:\s+à)?(?:\s+(.*?))?\s*",
        message.strip().rstrip("。！!"), re.I,
    )
    if not match:
        return None
    title = next((value for value in match.groups() if value is not None), "").strip(" \t《》「」“”")
    references = {"", "这部剧", "這部劇", "这部", "這部", "this show", "this series", "cette série"}
    if title.casefold() in references:
        return ""
    if _IMDB.fullmatch(title.casefold()):
        return title.casefold()
    if link := _IMDB_LINK.fullmatch(title):
        return link.group(1).casefold()
    # Acquisition normally accepts an IMDb ID embedded anywhere in a search.
    # A subscription command allows a complete ID/link or a literal title.
    if (re.search(r"[?!？！;；]|的[话話]$|可不可以$|是否可以$|可以[吗嗎]$", title)
            or re.search(r"(?:[\s，,》」”a-z0-9]|[这這]部[剧劇]?)(?:如果|除非|前提是)", title, re.I)
            or re.search(r"\s+(?:only\s+if|if\s+(?:it|the)|unless|sauf\s+si|si\s+c['’]est|"
                         r"à\s+condition\s+que)\s+", title, re.I)
            or "://" in title
            or extract_imdb_id(title) or extract_external_movie_id(title)):
        return None
    return title


class SubscriptionStore(LockedJsonStore):
    def _row(self, payload: dict, owner: str, imdb: str) -> dict:
        for row in payload["watches"]:
            if (row["owner"], row["imdb_id"]) == (owner, imdb):
                return row
        row = {"owner": owner, "imdb_id": imdb}
        payload["watches"].append(row)
        return row

    @staticmethod
    def _active(payload: dict, owner: str, imdb: str) -> bool:
        return any(
            (row["owner"], row["imdb_id"], row.get("status")) == (owner, imdb, "active")
            for row in payload["watches"]
        )

    def already_active(self, owner: str, imdb: str) -> bool:
        with self._store_lock():
            return self._active(self._read(), owner, imdb)

    def offer(self, requester_id: str, imdb: str, title: str, query_id: str, *, owner: str) -> bool:
        with self._store_lock():
            payload = self._read()
            if self._active(payload, owner, imdb):
                return False
            row = self._row(payload, requester_id, imdb)
            row.update(title=title, offer_query_id=query_id, offer_expires=time.time() + _OFFER_TTL)
            self._write(payload)
        return True

    def offered(self, requester_id: str, query_id: str) -> dict | None:
        with self._store_lock():
            for row in self._read()["watches"]:
                if (row["owner"] == requester_id and row.get("offer_query_id") == query_id
                        and row.get("offer_expires", 0) > time.time()):
                    return dict(row)
        return None

    def claim(self, owner: str, imdb: str, title: str) -> str | None:
        with self._store_lock():
            payload = self._read()
            row = self._row(payload, owner, imdb)
            if row.get("claim_expires", 0) > time.time():
                return None
            token = uuid.uuid4().hex
            row.update(title=title, claim=token, claim_expires=time.time() + _CLAIM_TTL,
                       attempted_at=time.time())
            self._write(payload)
            return token

    def finish(self, owner: str, imdb: str, claim: str, result: dict, *, keep_claim: bool = False) -> None:
        with self._store_lock():
            payload = self._read()
            row = self._row(payload, owner, imdb)
            if row.get("claim") != claim:
                return
            row.update(status=result["status"], stage=result.get("stage"), updated_at=time.time())
            if result["status"] == "active" or result.get("episodefeed_saved"):
                row["episodefeed_saved"] = True
            if not keep_claim:
                row.pop("claim")
                row.pop("claim_expires")
            if result["status"] == "active":
                row.pop("offer_query_id", None)
                row.pop("offer_expires", None)
            self._write(payload)


def _store() -> SubscriptionStore:
    return SubscriptionStore(default_watch_store_path().with_name("tv-subscriptions.json"))


def _identity(data: dict, *, title_key: str) -> tuple[str, str] | None:
    imdb, title = data.get("imdb_id"), data.get(title_key)
    if (data.get("media_type") == "tv" and isinstance(imdb, str) and _IMDB.fullmatch(imdb)
            and isinstance(title, str) and title.strip()):
        return imdb, title.strip()
    return None


async def _ongoing(imdb: str) -> bool:
    try:
        async with httpx.AsyncClient(base_url="https://api.tvmaze.com", timeout=5) as client:
            response = await client.get("/lookup/shows", params={"imdb": imdb}, follow_redirects=True)
            response.raise_for_status()
            show = response.json()
        return (show.get("externals", {}).get("imdb") == imdb
                and show.get("status") in {"Running", "In Development"})
    except (httpx.HTTPError, AttributeError, ValueError):
        return False


async def add_offer(response: dict, resolved: dict, requester_id: str | None) -> dict:
    """Add an independent opt-in offer without changing the existing search action."""
    owner = _owner()
    if (not requester_id or not _authorized_requester(requester_id, owner) or not enabled()
            or resolved.get("action") != "confirm_tv"):
        return response
    identity = _identity(resolved, title_key="media_title")
    query_id = resolved.get("query_id")
    if not identity or not isinstance(query_id, str) or not query_id:
        return response
    imdb, title = identity
    store = _store()
    try:
        if store.already_active(owner, imdb) or not await _ongoing(imdb):
            return response
        if not store.offer(requester_id, imdb, title, query_id, owner=owner):
            return response
    except OSError:
        return response
    return {**response, "tv_subscription_offer": {
        "question_key": "ask_to_subscribe_to_new_tv_episodes",
        "query_id": query_id,
        "imdb_id": imdb,
        "title": title,
        "requires_user_confirmation": True,
    }}


def _result(status: str, *, stage: str | None = None, imdb: str | None = None,
            title: str | None = None, reason: str | None = None) -> dict:
    params = {key: value for key, value in (("imdb_id", imdb), ("title", title), ("reason", reason))
              if value is not None}
    return {"status": status, "message_key": f"tv_subscription.{status}", "message_params": params,
            **({"stage": stage} if stage else {})}


async def _resolve(client: Any, title: str, requester_id: str) -> tuple[str, str] | dict:
    payload = await client.handle(user_message=title, user_id=requester_id, mode="manual")
    if payload.get("action") == "choose_title":
        choices = []
        for row in payload.get("candidates") or []:
            identity = _identity(row, title_key="title")
            if identity:
                imdb, name = identity
                choices.append({"imdb_id": imdb, "title": name, "year": row.get("year")})
        if not choices:
            return _result("tv_identity_required")
        # A unique exact series title is enough; fuzzy/ambiguous results need a
        # fresh explicit subscription request naming the selected IMDb identity.
        if len(choices) != 1 or choices[0]["title"].casefold() != title.casefold():
            return {**_result("choose_title"), "candidates": choices}
        payload = await client.handle(user_message=choices[0]["imdb_id"], user_id=requester_id, mode="manual")
    if payload.get("action") != "confirm_tv":
        return _result("tv_identity_required")
    return _identity(payload, title_key="media_title") or _result("tv_identity_required")


async def _offered_identity(
    client: Any, store: SubscriptionStore, query_id: str, requester_id: str,
) -> tuple[str, str] | None:
    offered = store.offered(requester_id, query_id)
    if not offered:
        return None
    snapshot = await client.get_query_snapshot(query_id)
    request = snapshot.get("request") or {}
    identity = _identity(request, title_key="canonical_title")
    if request.get("requester_id") == requester_id and identity and identity[0] == offered["imdb_id"]:
        return identity
    return None


async def _apply(
    client: Any, provider: EpisodeFeedSubscription, owner: str, imdb: str, title: str,
    progress: _Progress,
) -> dict:
    info = await provider.inspect(imdb)
    if info.get("cleanup_verified") is False:
        return _result("episodefeed_tab_cleanup_unverified", stage="episodefeed", imdb=imdb, title=title)
    if info.get("status") not in {"found", "subscribed"}:
        return _provider_result(info, imdb, title)
    release_title, show_id = info.get("release_title"), info.get("show_id")
    feed_fingerprint = info.get("feed_fingerprint")
    if (not isinstance(release_title, str) or not release_title
            or not isinstance(show_id, str) or not show_id
            or not isinstance(feed_fingerprint, str) or not re.fullmatch(r"[a-f0-9]{64}", feed_fingerprint)):
        return _result("episodefeed_unavailable", stage="episodefeed", imdb=imdb, title=title)
    args = {"imdb_id": imdb, "release_title": release_title, "requester_id": owner,
            "feed_fingerprint": feed_fingerprint}
    progress.episodefeed_saved = info["status"] == "subscribed"
    progress.stage = "rss"
    try:
        preflight = await client.ensure_tv_subscription_rss(**args, phase="preflight")
    except AcquisitionApiError as error:
        return _rss_error(error, imdb, title, already_saved=info["status"] == "subscribed")
    if preflight.get("status") not in {"ready", "active"}:
        return _rss_result(preflight, imdb, title, already_saved=info["status"] == "subscribed")
    if info["status"] != "subscribed":
        progress.stage = "episodefeed"
        saved = await provider.subscribe(imdb, show_id, feed_fingerprint=feed_fingerprint)
        if saved.get("cleanup_verified") is False:
            return {**_result("episodefeed_tab_cleanup_unverified", stage="episodefeed", imdb=imdb, title=title),
                    "episodefeed_saved": saved.get("status") == "subscribed"}
        if saved.get("status") != "subscribed":
            return _provider_result(saved, imdb, title)
        if (saved.get("show_id") != show_id or saved.get("release_title") != release_title
                or saved.get("feed_fingerprint") != feed_fingerprint):
            return _result("episodefeed_identity_mismatch", stage="episodefeed", imdb=imdb, title=title)
        progress.episodefeed_saved = True
    progress.stage = "rss"
    try:
        activated = await client.ensure_tv_subscription_rss(**args, phase="activate")
    except AcquisitionApiError as error:
        return _rss_error(error, imdb, title, already_saved=True)
    if activated.get("status") == "active":
        return _result("active", imdb=imdb, title=title)
    return _rss_result(activated, imdb, title, already_saved=True)


def _provider_result(info: dict, imdb: str, title: str) -> dict:
    status = info.get("status")
    if status not in _PROVIDER_STATUSES:
        status = "unavailable"
    return _result(f"episodefeed_{status}", stage="episodefeed", imdb=imdb, title=title)


def _rss_result(info: dict, imdb: str, title: str, *, already_saved: bool) -> dict:
    status = info.get("status")
    if status not in {"blocked", "conflict", "backlog", "unavailable"}:
        status = "unavailable"
    params = info.get("message_params") or {}
    reason = params.get("reason")
    result = {**_result(f"rss_{status}", stage="rss", imdb=imdb, title=title,
                        reason=reason if isinstance(reason, str) else None),
              "episodefeed_saved": already_saved}
    if type(params.get("matching_count")) is int:
        result["message_params"]["matching_count"] = params["matching_count"]
    return result


def _rss_error(error: AcquisitionApiError, imdb: str, title: str, *, already_saved: bool) -> dict:
    reason = "owner_not_configured" if error.status_code == 403 else (
        "acquisition_upgrade_required" if error.status_code == 404 else "acquisition_unavailable"
    )
    return _rss_result({"status": "unavailable", "message_params": {"reason": reason}},
                       imdb, title, already_saved=already_saved)


async def qbot_tv_subscription(user_message: str, requester_id: str, query_id: str | None = None) -> dict:
    """Subscribe a TV series to EpisodeFeed and qBittorrent's Episodes RSS.

    Requires the latest original message to explicitly request TV subscription.
    Pass that message unchanged, with the authenticated private-chat requester.
    For a fresh tv_subscription_offer, use its query_id after an explicit reply
    such as "subscribe to this show". A generic yes or a request
    to find/download an episode does not authorize a subscription.
    If several identities are returned, ask for a new explicit subscription
    message with the chosen IMDb link. Treat only status=active as success.
    If EpisodeFeed was saved and RSS remains blocked, tell the user which
    stage is pending; a new explicit request rechecks both services.
    """
    owner = _owner()
    if not _authorized_requester(requester_id, owner):
        return _result("not_authorized")
    title = explicit_request(user_message)
    if title is None:
        return _result("consent_required")
    provider = EpisodeFeedSubscription.from_env()
    if not provider:
        return _result("not_configured")
    client, store = get_acquisition_client(), _store()
    try:
        bound_requester = client._bound_requester_id(requester_id)
    except AcquisitionApiError:
        return _result("not_authorized")
    if bound_requester != requester_id:
        return _result("not_authorized")
    try:
        if title:
            identity = await _resolve(client, title, requester_id)
        elif query_id:
            identity = await _offered_identity(client, store, query_id, requester_id)
        else:
            identity = None
        if isinstance(identity, dict):
            return identity
        if not identity:
            return _result("offer_expired")
        imdb, title = identity
        token = store.claim(owner, imdb, title)
    except (AcquisitionApiError, OSError):
        return _result("identity_unavailable")
    if not token:
        return _result("in_progress", imdb=imdb, title=title)
    progress = _Progress()
    result = None
    keep_claim = False
    rss_client = client
    if requester_id != owner and client.requester_id:
        # Keep the query client bound to the conversation and the RSS client bound to the service account.
        rss_client = copy(client)
        rss_client.requester_id = owner
    try:
        async with asyncio.timeout(_OPERATION_TIMEOUT):
            result = await _apply(rss_client, provider, owner, imdb, title, progress)
    except TimeoutError:
        keep_claim = True
    except asyncio.CancelledError:
        keep_claim = True
        raise
    except OSError:
        pass
    finally:
        if result is None:
            result = {**_result("verification_incomplete", stage=progress.stage, imdb=imdb, title=title),
                      "episodefeed_saved": progress.episodefeed_saved}
        store.finish(owner, imdb, token, result, keep_claim=keep_claim)
    return result
