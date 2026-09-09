from __future__ import annotations

import asyncio
import logging
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import qbittorrentapi

from mpilot.acquisition.config import Settings
from mpilot.acquisition.domain.plex_naming import (
    PlexNamingContext,
    TorrentContentFile,
    build_plex_rename_plan,
)
from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.models import TorrentStatus
from mpilot.acquisition.services.qbittorrent import _get_torrent, _torrent_status_from_client_torrent
from mpilot.core.json_store import LockedJsonStore


logger = logging.getLogger("mpilot.acquisition.plex-renames")
_DEFAULT_MAX_ERRORS = 20
_PROCESS_LOCK = threading.Lock()


class PlexRenameStore(LockedJsonStore):
    def upsert(self, *, info_hash: str, context: PlexNamingContext) -> dict[str, Any]:
        normalized_hash = _normalize_hash(info_hash)
        with self._store_lock():
            payload = self._read()
            now = _now()
            for intent in payload["watches"]:
                if intent.get("info_hash") != normalized_hash:
                    continue
                intent.update(
                    {
                        "context": context.to_dict(),
                        "status": "pending",
                        "updated_at": now,
                        "completed_at": None,
                        "last_error": None,
                        "error_count": 0,
                    }
                )
                self._write(payload)
                return dict(intent)

            intent = {
                "info_hash": normalized_hash,
                "context": context.to_dict(),
                "status": "pending",
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
                "last_error": None,
                "error_count": 0,
            }
            payload["watches"].append(intent)
            self._write(payload)
            return dict(intent)

    def pending(self, *, info_hash: str | None = None) -> list[dict[str, Any]]:
        target = _normalize_hash(info_hash) if info_hash else None
        with self._store_lock():
            return [
                dict(intent)
                for intent in self._read()["watches"]
                if intent.get("status") == "pending"
                and (target is None or intent.get("info_hash") == target)
            ]

    def mark_completed(self, *, info_hash: str, operation_count: int) -> None:
        self._update(
            info_hash=info_hash,
            values={
                "status": "completed",
                "operation_count": max(operation_count, 0),
                "completed_at": _now(),
                "updated_at": _now(),
                "last_error": None,
            },
        )

    def mark_error(self, *, info_hash: str, error: str, max_errors: int = _DEFAULT_MAX_ERRORS) -> None:
        target = _normalize_hash(info_hash)
        with self._store_lock():
            payload = self._read()
            for intent in payload["watches"]:
                if intent.get("info_hash") != target:
                    continue
                error_count = int(intent.get("error_count") or 0) + 1
                intent.update(
                    {
                        "error_count": error_count,
                        "last_error": error[:500],
                        "updated_at": _now(),
                    }
                )
                if error_count >= max_errors:
                    intent["status"] = "abandoned"
                self._write(payload)
                return

    def _update(self, *, info_hash: str, values: dict[str, Any]) -> None:
        target = _normalize_hash(info_hash)
        with self._store_lock():
            payload = self._read()
            for intent in payload["watches"]:
                if intent.get("info_hash") == target:
                    intent.update(values)
                    self._write(payload)
                    return


def plex_rename_store(settings: Settings) -> PlexRenameStore:
    configured = str(getattr(settings, "plex_rename_store_path", "") or "").strip()
    if configured:
        return PlexRenameStore(configured)
    snapshot_dir = Path(getattr(settings, "query_snapshot_dir", "data/query-snapshots"))
    return PlexRenameStore(snapshot_dir.parent / "plex-renames.json")


def register_plex_rename(
    settings: Settings,
    *,
    info_hash: str,
    context: PlexNamingContext,
) -> dict[str, Any] | None:
    if not getattr(settings, "plex_naming_enabled", True):
        return None
    return plex_rename_store(settings).upsert(info_hash=info_hash, context=context)


async def process_pending_plex_renames(
    settings: Settings,
    *,
    info_hash: str | None = None,
) -> dict[str, Any]:
    if not getattr(settings, "plex_naming_enabled", True):
        return {"status": "disabled", "processed_count": 0, "renamed_count": 0}

    store = plex_rename_store(settings)
    intents = store.pending(info_hash=info_hash)
    if not intents:
        return {"status": "success", "processed_count": 0, "renamed_count": 0}

    try:
        return await asyncio.to_thread(_process_pending_locked, settings, store, intents)
    except qbittorrentapi.LoginFailed as exc:
        raise UpstreamServiceError("qBittorrent login failed") from exc
    except qbittorrentapi.APIConnectionError as exc:
        raise UpstreamServiceError("qBittorrent is unreachable") from exc


def _process_pending_locked(
    settings: Settings,
    store: PlexRenameStore,
    intents: list[dict[str, Any]],
) -> dict[str, Any]:
    with _PROCESS_LOCK:
        # Refresh after acquiring the process lock so another pass cannot leave
        # this one acting on an intent that was just completed.
        pending_hashes = {str(intent.get("info_hash") or "") for intent in intents}
        refreshed = [
            intent
            for intent in store.pending()
            if str(intent.get("info_hash") or "") in pending_hashes
        ]
        if not refreshed:
            return {"status": "success", "processed_count": 0, "renamed_count": 0}
        return _process_pending_sync(settings, store, refreshed)


def _process_pending_sync(
    settings: Settings,
    store: PlexRenameStore,
    intents: list[dict[str, Any]],
) -> dict[str, Any]:
    processed_count = 0
    renamed_count = 0
    with qbittorrentapi.Client(
        host=settings.qbit_url,
        username=settings.qbit_username,
        password=settings.qbit_password,
    ) as qbit_client:
        qbit_client.auth_log_in()
        for intent in intents:
            info_hash = str(intent.get("info_hash") or "")
            context = PlexNamingContext.from_dict(intent.get("context"))
            if not info_hash or context is None:
                if info_hash:
                    store.mark_error(info_hash=info_hash, error="invalid Plex naming intent")
                continue

            try:
                outcome = _normalize_one(qbit_client, info_hash=info_hash, context=context)
            except qbittorrentapi.APIError as exc:
                store.mark_error(info_hash=info_hash, error=f"{exc.__class__.__name__}: {exc}")
                logger.warning(
                    "qBittorrent rejected Plex naming for hash=%s: %s",
                    info_hash,
                    exc.__class__.__name__,
                )
                continue
            except Exception as exc:
                store.mark_error(info_hash=info_hash, error=f"{exc.__class__.__name__}: {exc}")
                logger.exception("Plex naming failed unexpectedly for hash=%s", info_hash)
                continue

            if outcome is None:
                continue
            operation_count, _status = outcome
            processed_count += 1
            if operation_count:
                renamed_count += 1
            store.mark_completed(info_hash=info_hash, operation_count=operation_count)

    return {
        "status": "success",
        "processed_count": processed_count,
        "renamed_count": renamed_count,
    }


def _normalize_one(
    qbit_client: Any,
    *,
    info_hash: str,
    context: PlexNamingContext,
) -> tuple[int, TorrentStatus] | None:
    torrent = _get_torrent(qbit_client, info_hash)
    if torrent is None:
        return None

    raw_files = qbit_client.torrents_files(torrent_hash=info_hash)
    files = [
        TorrentContentFile(
            path=str(getattr(item, "name", "") or ""),
            size=_safe_int(getattr(item, "size", 0)),
        )
        for item in raw_files
    ]
    if not files:
        # Magnet metadata has not arrived yet. Keep the intent pending.
        return None

    operations = build_plex_rename_plan(files, context)
    operation_count = len(operations)
    for operation in operations:
        if operation.kind == "file":
            qbit_client.torrents_rename_file(
                torrent_hash=info_hash,
                old_path=operation.old_path,
                new_path=operation.new_path,
            )
        else:
            qbit_client.torrents_rename_folder(
                torrent_hash=info_hash,
                old_path=operation.old_path,
                new_path=operation.new_path,
            )

    current_name = str(getattr(torrent, "name", "") or "").strip()
    if current_name != context.torrent_name:
        qbit_client.torrents_rename(
            torrent_hash=info_hash,
            new_torrent_name=context.torrent_name,
        )
        operation_count += 1

    refreshed = _get_torrent(qbit_client, info_hash) or torrent
    status = _torrent_status_from_client_torrent(refreshed)
    logger.info(
        "Applied Plex naming for hash=%s media=%r operations=%s",
        info_hash,
        context.torrent_name,
        operation_count,
    )
    return operation_count, status


def _normalize_hash(value: str | None) -> str:
    return str(value or "").strip().casefold()


def _safe_int(value: Any) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
