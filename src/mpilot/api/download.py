from __future__ import annotations

import logging
import posixpath
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, HTTPException, Request

from mpilot.api.auth import bind_requester
from mpilot.acquisition.config import get_settings
from mpilot.acquisition.domain.download_progress import render_download_status_payload
from mpilot.acquisition.domain.imdb_identity import (
    is_downloadable_snapshot_result,
    validate_imdb_results,
    validate_title_year,
)
from mpilot.acquisition.domain.quality import extract_imdb_id, infer_media_type
from mpilot.acquisition.domain.plex_naming import PlexNamingContext
from mpilot.acquisition.domain.save_paths import default_save_path_for_title, validate_save_path_override
from mpilot.acquisition.domain.tv_releases import actual_title_matches_tv_result
from mpilot.acquisition.domain.torrent_metadata import parse_torrent_name
from mpilot.acquisition.exceptions import ConfigurationError, UpstreamServiceError
from mpilot.acquisition.models import DownloadRequest, DownloadResponse, LibraryRoute, SearchResult
from mpilot.acquisition.services.movie_library import MovieClassificationRequired, route_movie, routing_enabled
from mpilot.acquisition.services.query_snapshots import QuerySnapshotStore, snapshot_result
from mpilot.acquisition.services.plex_renames import (
    process_pending_plex_renames,
    register_plex_rename,
)
from mpilot.acquisition.services.qbittorrent import (
    _TorrentPeerLinkRedirect,
    _download_torrent_file,
    add_download_to_qbittorrent,
)


logger = logging.getLogger("mpilot.acquisition.api.download")
router = APIRouter()


@dataclass(frozen=True)
class _SnapshotSelection:
    request_input: str | None
    search_query: str | None
    request_context: dict[str, Any]
    result: SearchResult


@router.post(
    "/download",
    response_model=DownloadResponse,
    operation_id="acquisition_download",
    summary="Queue a torrent or magnet in qBittorrent",
    tags=["acquisition"],
)
async def download(request: DownloadRequest, http_request: Request) -> DownloadResponse:
    try:
        effective_user_id = bind_requester(http_request, request.user_id)
        if effective_user_id != request.user_id:
            request = request.model_copy(update={"user_id": effective_user_id})
        settings = get_settings()
        if request.result_index is not None:
            if request.download_link is not None:
                raise ValueError("pass result_index or download_link, not both")
            if not request.query_id:
                raise ValueError("query_id is required with result_index")
            try:
                snapshot = QuerySnapshotStore(_query_snapshot_dir(settings)).read(request.query_id)
            except FileNotFoundError as exc:
                raise ValueError("query_id was not found") from exc
            owner = snapshot.request.get("requester_id")
            if request.user_id and owner != request.user_id:
                raise ValueError("query_id was not found")
            row = snapshot_result(snapshot.model_dump(), request.result_index, request.snapshot_version)
            request = request.model_copy(update={"download_link": row.get("download_link")})
        if not request.download_link:
            raise ValueError("download_link or a version-bound result_index is required")
        if request.snapshot_version is not None and not request.query_id:
            raise ValueError("query_id is required with snapshot_version")
        selection = _snapshot_selection(request, settings)
        try:
            save_path, metadata = await _resolve_download_context(request, settings, selection=selection)
        except MovieClassificationRequired as required:
            snapshot = QuerySnapshotStore(_query_snapshot_dir(settings)).read(required.query_id)
            latest = snapshot.snapshots[-1]
            index = next((i for i, row in enumerate(latest.results, 1) if row.download_link == request.download_link), None)
            if index is None:
                raise ValueError("selection is stale; refresh results and reselect")
            return DownloadResponse(
                action="classify_movie", query_id=required.query_id,
                continuation={"result_index": index, "snapshot_version": latest.version},
                message="", message_key="movie_theme_classification_required",
            )
        download_kwargs = {"save_path": save_path}
        if request.user_id:
            download_kwargs["requester_id"] = request.user_id
        download_status = await add_download_to_qbittorrent(
            request.download_link,
            settings,
            **download_kwargs,
        )
        if metadata.get("library_route") is not None:
            from mpilot.acquisition.services.movie_library_controls import record_library_download

            metadata["library_route"] = LibraryRoute.model_validate(record_library_download(
                settings, requester_id=request.user_id, imdb_id=metadata.get("imdb_id"),
                status=download_status, library_route=metadata["library_route"],
            ))
        naming_context = _plex_naming_context(selection)
        naming_hash = (
            download_status.hash
            if download_status is not None
            else selection.result.info_hash
            if selection is not None
            else None
        )
        if getattr(settings, "plex_naming_enabled", False) and naming_context is not None and naming_hash:
            try:
                register_plex_rename(
                    settings,
                    info_hash=naming_hash,
                    context=naming_context,
                )
                await process_pending_plex_renames(settings, info_hash=naming_hash)
            except Exception:
                # Downloading must remain successful if qBittorrent has not yet
                # exposed magnet metadata or rejects a non-essential rename.
                logger.exception("Could not apply Plex naming immediately for hash=%s", naming_hash)
        rendered_status_payload = render_download_status_payload(download_status) if download_status else None
        return DownloadResponse(
            download_status=download_status,
            rendered_status=rendered_status_payload["message"] if rendered_status_payload else None,
            rendered_status_buttons=rendered_status_payload["buttons"] if rendered_status_payload else [],
            **metadata,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ConfigurationError as exc:
        logger.error("Configuration error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except UpstreamServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


async def _resolve_download_context(
    request: DownloadRequest,
    settings,
    *,
    selection: _SnapshotSelection | None = None,
) -> tuple[str | None, dict[str, Any]]:
    if selection is None:
        selection = _snapshot_selection(request, settings)
    snapshot_input = selection.request_input if selection else None
    snapshot_title = selection.result.title if selection else None
    metadata = _snapshot_metadata(
        request_input=snapshot_input,
        search_query=selection.search_query if selection else None,
    )
    title = await _verified_snapshot_title(request.download_link, selection, settings) if selection else None
    if (not request.save_path or routing_enabled(settings)) and not title:
        title = await _download_title_from_link(request.download_link, settings)
    result_hints = [SearchResult(title=snapshot_title, download_link=request.download_link)] if snapshot_title else None
    canonical_type = selection.request_context.get("media_type") if selection else None
    media_type = canonical_type if canonical_type in {"movie", "tv"} else infer_media_type(snapshot_input or title or "", result_hints)
    if snapshot_input or title or snapshot_title:
        metadata.setdefault("media_type", media_type)

    if routing_enabled(settings) and media_type == "movie":
        imdb_id = selection.request_context.get("imdb_id") if selection else None
        if imdb_id:
            metadata["imdb_id"] = imdb_id
        path, route = route_movie(
            settings, requester_id=request.user_id, imdb_id=imdb_id,
            title=title or "", query_id=request.query_id if selection else None,
        )
        metadata["library_route"] = route
        return path, metadata

    if request.save_path:
        return validate_save_path_override(request.save_path, settings), metadata

    naming_context = _plex_naming_context(selection)
    if media_type == "tv" and naming_context is not None:
        tv_root = getattr(settings, "qbitlarr_save_path_tv", "/downloads/tv")
        return validate_save_path_override(
            posixpath.join(tv_root.rstrip("/"), naming_context.media_name),
            settings,
        ), metadata
    return default_save_path_for_title(
        settings=settings,
        media_type=media_type,
        title=title or "",
    ), metadata


async def _resolve_download_save_path(request: DownloadRequest, settings) -> str | None:
    save_path, _metadata = await _resolve_download_context(request, settings)
    return save_path


def _snapshot_download_context(request: DownloadRequest, settings) -> tuple[str | None, str | None, dict[str, str]]:
    selection = _snapshot_selection(request, settings)
    if selection is None:
        return None, None, {}

    metadata = _snapshot_metadata(
        request_input=selection.request_input,
        search_query=selection.search_query,
    )
    return selection.request_input, selection.result.title, metadata


def _plex_naming_context(selection: _SnapshotSelection | None) -> PlexNamingContext | None:
    if selection is None:
        return None
    context = selection.request_context
    canonical_title = _optional_string(context.get("canonical_title"))
    media_type = context.get("media_type")
    if canonical_title is None or media_type not in {"movie", "tv"}:
        return None
    return PlexNamingContext(
        title=canonical_title,
        media_type=media_type,
        year=_optional_year(context.get("canonical_year")),
        season=selection.result.season,
        episodes=tuple(selection.result.episodes or ()),
    )


def _snapshot_selection(request: DownloadRequest, settings) -> _SnapshotSelection | None:
    if not request.query_id:
        return None

    try:
        snapshot = QuerySnapshotStore(_query_snapshot_dir(settings)).read(request.query_id)
    except FileNotFoundError as exc:
        raise ValueError("query_id was not found") from exc

    snapshot_owner = snapshot.request.get("requester_id") if isinstance(snapshot.request, dict) else None
    if request.user_id and snapshot_owner != request.user_id:
        raise ValueError("query_id was not found")

    request_input = _optional_string(snapshot.request.get("input")) if isinstance(snapshot.request, dict) else None
    search_query = _optional_string(snapshot.request.get("query")) if isinstance(snapshot.request, dict) else None
    if request.snapshot_version is not None:
        latest = snapshot.snapshots[-1] if snapshot.snapshots else None
        if latest is None or latest.version != request.snapshot_version:
            raise ValueError("snapshot_version is stale; refresh results and reselect")
        selected_result = next((row for row in latest.results if row.download_link == request.download_link), None)
    else:
        selected_result = _find_snapshot_result_by_download_link(snapshot, request.download_link)
    if selected_result is None:
        raise ValueError("download_link is not authorized for query_id")
    if not is_downloadable_snapshot_result(selected_result):
        raise ValueError("download_link is not verified for query_id")
    return _SnapshotSelection(
        request_input=request_input,
        search_query=search_query,
        request_context=snapshot.request,
        result=selected_result,
    )


async def _verified_snapshot_title(
    download_link: str,
    selection: _SnapshotSelection,
    settings,
) -> str:
    actual_title = await _download_title_from_link(download_link, settings)
    if not actual_title:
        return selection.result.title

    context = selection.request_context
    canonical_title = _optional_string(context.get("canonical_title"))
    title_aliases = _title_aliases(context.get("title_aliases"))
    canonical_year = _optional_year(context.get("canonical_year"))
    if selection.result.verification_status == "imdb_verified":
        imdb_id = _optional_string(context.get("imdb_id")) or _optional_string(context.get("query"))
        media_type = context.get("media_type")
        if not imdb_id or not canonical_title or media_type not in {"movie", "tv"}:
            raise ValueError("snapshot identity context is incomplete")
        validation = validate_imdb_results(
            [selection.result.model_copy(update={"title": actual_title})],
            imdb_id=imdb_id,
            canonical_title=canonical_title,
            title_aliases=title_aliases,
            year=canonical_year,
            media_type=media_type,
        )
        if not validation.verified_results:
            raise ValueError("download payload failed IMDb identity verification")
        if media_type == "tv" and selection.result.content_scope is not None:
            if not actual_title_matches_tv_result(actual_title, selection.result):
                raise ValueError("download payload failed TV season or episode verification")
    elif (
        not canonical_title
        or canonical_year is None
        or validate_title_year(
            actual_title,
            canonical_title=canonical_title,
            title_aliases=title_aliases,
            year=canonical_year,
        )
        is None
    ):
        raise ValueError("download payload failed title/year verification")
    return selection.result.title


def _find_snapshot_result_by_download_link(snapshot, download_link: str):
    target = download_link.casefold()
    for entry in reversed(snapshot.snapshots):
        for result in entry.results:
            if result.download_link.casefold() == target:
                return result
    return None


def _query_snapshot_dir(settings) -> str:
    return getattr(settings, "query_snapshot_dir", "data/query-snapshots")


def _snapshot_metadata(*, request_input: str | None, search_query: str | None) -> dict[str, str]:
    metadata: dict[str, str] = {}
    imdb_id = extract_imdb_id(request_input or "") or extract_imdb_id(search_query or "")
    if imdb_id:
        metadata["imdb_id"] = imdb_id
    return metadata


def _optional_string(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _optional_year(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if 1800 <= parsed <= 2200 else None


def _title_aliases(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(item.strip() for item in value if isinstance(item, str) and item.strip()))


async def _download_title_from_link(download_link: str, settings) -> str | None:
    parsed = urlparse(download_link)
    if parsed.scheme.lower() in {"http", "https"}:
        try:
            torrent_data = await _download_torrent_file(download_link, settings)
        except _TorrentPeerLinkRedirect as redirect:
            return await _download_title_from_link(redirect.download_link, settings)
        return parse_torrent_name(torrent_data)

    if parsed.scheme.lower() == "magnet":
        names = parse_qs(parsed.query).get("dn") or []
        return names[0].strip() if names and names[0].strip() else None

    return None
