"""Requester-bound, replay-safe optional moves of registered movie downloads."""
from __future__ import annotations

import asyncio
import os
import posixpath
import secrets
import time
from pathlib import Path
from typing import Any

import qbittorrentapi

from mpilot.acquisition.domain.save_paths import validate_save_path_override
from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.services.qbittorrent import (
    _get_torrent, _requester_tag_for_user, _torrent_tags, _REQUESTER_TAG_PREFIX,
)
from mpilot.core.json_store import LockedJsonStore

_SHARED_LIBRARY_IDS = {"movie", "movie_4k", "french"}


def _store(settings) -> LockedJsonStore:
    return LockedJsonStore(Path(settings.query_snapshot_dir).parent / "movie-library-controls.json")


def _paths(settings) -> dict[str, str]:
    if not getattr(settings, "lgbt_movie_path", None) or not getattr(settings, "movie_review_path", None):
        raise ValueError("Movie library routing is not configured")
    paths = {"movie": settings.qbitlarr_save_path_movie,
             "movie_4k": settings.qbitlarr_save_path_movie_4k,
             "lgbt": settings.lgbt_movie_path, "review": settings.movie_review_path}
    if getattr(settings, "french_movie_path", None):
        paths["french"] = settings.french_movie_path
    return paths


def _admin(requester_id: str) -> bool:
    return requester_id in {value.strip() for value in os.getenv("MPILOT_LIBRARY_ADMIN_REQUESTERS", "").split(",") if value.strip()}


def resolve_library_override(settings, requester_id: str | None, imdb_id: str | None) -> str | None:
    if not requester_id or not imdb_id:
        return None
    store = _store(settings)
    with store._store_lock():
        for row in reversed(store._read()["watches"]):
            if (row.get("kind") == "override" and row.get("requester_id") == requester_id
                    and row.get("imdb_id") == imdb_id):
                # Removing an administrator's authority must also remove their
                # exceptional permission to publish private/review content.
                library_id = row.get("library_id")
                if library_id not in _paths(settings):
                    return None
                if library_id in _SHARED_LIBRARY_IDS and not _admin(requester_id):
                    return None
                return library_id
    return None


def record_library_download(settings, *, requester_id, imdb_id, status, library_route) -> dict[str, Any]:
    route = library_route.model_dump() if hasattr(library_route, "model_dump") else dict(library_route)
    if status is None:
        return route
    actual = getattr(status, "save_path", None)
    route["actual_path"] = actual
    route["status"] = "matched" if actual and actual.rstrip("/") == str(route.get("requested_path", "")).rstrip("/") else "existing_elsewhere" if actual else "requested"
    if not requester_id or not status.hash:
        return route
    store = _store(settings)
    with store._store_lock():
        payload = store._read()
        rows = payload["watches"]
        row = next((r for r in rows if r.get("kind") == "download" and r.get("hash") == status.hash
                    and r.get("requester_id") == requester_id), None)
        if row is None:
            row = {"kind": "download", "hash": status.hash, "requester_id": requester_id}
            rows.append(row)
        row.update(imdb_id=imdb_id, requested_path=route.get("requested_path"), library_id=route["library_id"])
        store._write(payload)
    route["can_change"] = True
    return route


def _registered(rows, info_hash, requester_id):
    row = next((r for r in rows if r.get("kind") == "download" and r.get("hash") == info_hash
                and r.get("requester_id") == requester_id), None)
    if row is None:
        raise LookupError("Registered movie download not found")
    return row


def has_registered_download(settings, *, info_hash: str, requester_id: str | None) -> bool:
    if not requester_id or not getattr(settings, "lgbt_movie_path", None):
        return False
    store = _store(settings)
    with store._store_lock():
        return any(row.get("kind") == "download" and row.get("hash") == info_hash
                   and row.get("requester_id") == requester_id for row in store._read()["watches"])


def library_options(settings, *, info_hash: str, requester_id: str) -> dict[str, Any]:
    paths = _paths(settings)
    store = _store(settings)
    with store._store_lock():
        payload = store._read()
        row = _registered(payload["watches"], info_hash, requester_id)
        pending = next((r for r in payload["watches"] if r.get("kind") == "move" and r.get("hash") == info_hash
                        and r.get("state") in {"submitted", "unknown"}), None)
        if pending:
            return {"message_key": "movie_library_move_pending", "buttons": (
                [{"text": "🔄", "callback_data": f"dl:{pending['token']}:move"}]
                if pending.get("requester_id") == requester_id else [])}
        buttons = []
        now = time.time()
        # Only configured movie destinations are eligible. A TV library is
        # incompatible; private-to-public publication is administrator-only.
        for library_id, path in paths.items():
            if library_id in _SHARED_LIBRARY_IDS and not _admin(requester_id):
                continue
            token = secrets.token_hex(12)
            payload["watches"].append({
                "kind": "move", "token": token, "hash": info_hash,
                "requester_id": requester_id, "imdb_id": row.get("imdb_id"),
                "library_id": library_id, "path": path, "expires_at": now + 600,
                "state": "offered",
            })
            icon = {"movie": "🎬", "movie_4k": "4K", "french": "🇫🇷", "lgbt": "🏳️‍🌈", "review": "⏳"}[library_id]
            buttons.append({"text": f"{icon} {posixpath.basename(path)}", "callback_data": f"dl:{token}:move"})
        # Expired unconsumed options carry no durable operation history.
        payload["watches"] = [r for r in payload["watches"] if not (
            r.get("kind") == "move" and r.get("state") == "offered" and r.get("expires_at", 0) < now)]
        store._write(payload)
    return {"message_key": "movie_library_destination_choices", "buttons": buttons}


async def move_library(settings, *, token: str, requester_id: str) -> dict[str, Any]:
    paths = _paths(settings)
    store = _store(settings)
    with store._store_lock():
        payload = store._read()
        move = next((r for r in payload["watches"] if r.get("kind") == "move"
                     and r.get("token") == token and r.get("requester_id") == requester_id), None)
        if move is None:
            raise LookupError("Move option not found")
        if move["library_id"] in _SHARED_LIBRARY_IDS and not _admin(requester_id):
            raise PermissionError("Publishing a movie requires administrator authority")
        if move["path"] != paths.get(move["library_id"]):
            raise ValueError("Library configuration changed; refresh destinations")
        if move["state"] == "rejected":
            raise ValueError("Move was rejected; refresh destinations")
        if move["state"] == "offered":
            if move["expires_at"] < time.time():
                raise ValueError("Move option expired; refresh destinations")
            if any(r.get("kind") == "move" and r.get("hash") == move["hash"]
                   and r.get("state") in {"submitted", "unknown"} for r in payload["watches"]):
                raise ValueError("Another move is pending for this download")
            move["state"] = "submitted"
            store._write(payload)
            submit = True
        else:
            submit = False
        operation = dict(move)

    def apply_or_reconcile():
        with qbittorrentapi.Client(host=settings.qbit_url, username=settings.qbit_username,
                                   password=settings.qbit_password) as client:
            client.auth_log_in()
            torrent = _get_torrent(client, operation["hash"], tag=_requester_tag_for_user(requester_id))
            if torrent is None:
                raise LookupError("Download not found")
            tags = {tag for tag in _torrent_tags(getattr(torrent, "tags", "")) if tag.startswith(_REQUESTER_TAG_PREFIX)}
            if len(tags) > 1:
                raise PermissionError("Shared downloads cannot be moved by one requester")
            desired = validate_save_path_override(operation["path"], settings)
            if getattr(torrent, "save_path", "").rstrip("/") == desired.rstrip("/"):
                return "complete"
            if not submit:
                return "submitted"
            # Use qBittorrent's relocation API, never filesystem mv. A timeout
            # is ambiguous: persist unknown and reconcile without retrying it.
            client.torrents_set_location(location=desired, torrent_hashes=operation["hash"])
            return "submitted"

    try:
        state = await asyncio.to_thread(apply_or_reconcile)
    except (LookupError, PermissionError, ValueError):
        state = "rejected"
        _finish_move(store, token, state)
        raise
    except Exception as exc:
        _finish_move(store, token, "unknown")
        raise UpstreamServiceError("Movie move outcome is unknown; check status before retrying") from exc
    _finish_move(store, token, state)
    return {"status": state, "message_key": "movie_library_move_" + state,
            "library_id": operation["library_id"], "name": posixpath.basename(operation["path"]),
            "buttons": ([] if state == "complete" else [{"text": "🔄", "callback_data": f"dl:{token}:move"}])}


def _finish_move(store, token, state):
    with store._store_lock():
        payload = store._read()
        move = next(r for r in payload["watches"] if r.get("token") == token)
        if move["state"] == "complete":
            return
        move["state"] = state
        if state == "complete" and move.get("imdb_id"):
            payload["watches"] = [r for r in payload["watches"] if not (
                r.get("kind") == "override" and r.get("requester_id") == move["requester_id"]
                and r.get("imdb_id") == move["imdb_id"])]
            payload["watches"].append({"kind": "override", "requester_id": move["requester_id"],
                                       "imdb_id": move["imdb_id"], "library_id": move["library_id"]})
        store._write(payload)
