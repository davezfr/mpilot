"""Canonical IMDb workflow for identity validation and queue orchestration.

The public handle facade only resolves the request shape and supplies the
provider boundaries. This module keeps the workflow stages explicit:
metadata/TV identity, indexer search and identity gating, then manual,
confirmation, or automatic queue handling.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import BackgroundTasks

from mpilot.acquisition.config import Settings
from mpilot.acquisition.domain.imdb_identity import validate_imdb_results
from mpilot.acquisition.domain.plex_naming import PlexNamingContext
from mpilot.acquisition.domain.quality import (
    MediaType,
    QualityPreferences,
    clean_display_title,
    contains_premium_quality_request,
    extract_requested_resolution,
    format_quality,
    infer_media_type,
    parse_quality,
)
from mpilot.acquisition.domain.save_paths import default_save_path_for_title, validate_save_path_override
from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.models import HandleResponse, SearchRequest, SearchResult, TorrentStatus
from mpilot.acquisition.services.plex_renames import process_pending_plex_renames, register_plex_rename
from mpilot.acquisition.services.query_snapshots import QuerySnapshotStore
from mpilot.acquisition.services.movie_library import MovieClassificationRequired, route_movie, routing_enabled
from mpilot.acquisition.services.telemetry import search_phase

from mpilot.api.response_helpers import (
    AUTO_FALLBACK_MESSAGE,
    COMPLEMENTARY_TRIGGER_MESSAGE,
    CONFIRM_TV_IDENTITY_MESSAGE,
    MANUAL_RESULTS_MESSAGE,
    auto_download_message,
    choice_style,
    download_message_params,
    first_known_seeders,
    get_categories,
    manual_result_limit,
    manual_results_response,
    metadata_title_aliases,
    optional_metadata_string,
    optional_metadata_year,
    preferences,
    snapshot_request_payload,
    to_manual_results,
)
from mpilot.api.result_selection import (
    available_manual_results,
    find_existing_download_for_results,
    rank_results,
    select_best_verified_result,
)


logger = logging.getLogger("mpilot.acquisition.api.imdb-workflow")
_INLINE_ALTERNATIVE_LIMIT = 3


@dataclass(frozen=True)
class ImdbWorkflowServices:
    """External service seams used by the IMDb workflow."""

    resolve_imdb_metadata: Callable[..., Awaitable[dict | None]]
    search_prowlarr: Callable[..., Awaitable[list[SearchResult]]]
    list_downloads_from_qbittorrent: Callable[..., Awaitable[list[TorrentStatus]]]
    tag_download_for_requester: Callable[..., Awaitable[str | None]]
    add_download_to_qbittorrent: Callable[..., Awaitable[TorrentStatus | None]]
    get_torrent_metadata_title: Callable[..., Awaitable[str | None]]
    is_download_source_available: Callable[..., Awaitable[bool]]
    ensure_plex_naming: Callable[..., Awaitable[None]]


@dataclass(frozen=True)
class ImdbRequestContext:
    imdb_id: str
    settings: Settings
    user_message: str
    query_id: str
    store: QuerySnapshotStore
    save_path_override: str | None
    requester_id: str | None
    mode: str
    requested_resolution: str | None
    imdb_metadata: dict | None
    metadata_error: UpstreamServiceError | None
    canonical_media_type: MediaType | None
    base_request: SearchRequest
    canonical_title: str | None
    canonical_year: int | None
    title_aliases: list[str]


@dataclass(frozen=True)
class ImdbSearchContext:
    request: ImdbRequestContext
    raw_results: list[SearchResult]
    media_type: MediaType
    snapshot_request: dict
    primary_results: list[SearchResult]
    identity_metadata: dict


async def handle_imdb_request(
    imdb_id: str,
    settings: Settings,
    *,
    user_message: str,
    query_id: str,
    store: QuerySnapshotStore,
    background_tasks: BackgroundTasks,
    save_path_override: str | None,
    requester_id: str | None,
    mode: str = "auto",
    services: ImdbWorkflowServices,
) -> HandleResponse:
    """Run the canonical IMDb search and download workflow."""
    del background_tasks
    request_context = await _resolve_imdb_request(
        imdb_id,
        settings,
        user_message=user_message,
        query_id=query_id,
        store=store,
        save_path_override=save_path_override,
        requester_id=requester_id,
        mode=mode,
        services=services,
    )
    if request_context.canonical_media_type == "tv" and request_context.canonical_title:
        return _tv_identity_confirmation_response(request_context)

    search_context = await _search_and_validate(request_context, services)
    if not search_context.primary_results:
        return _complementary_search_response(search_context)
    return await _complete_verified_workflow(search_context, services)


async def _resolve_imdb_request(
    imdb_id: str,
    settings: Settings,
    *,
    user_message: str,
    query_id: str,
    store: QuerySnapshotStore,
    save_path_override: str | None,
    requester_id: str | None,
    mode: str,
    services: ImdbWorkflowServices,
) -> ImdbRequestContext:
    """Resolve IMDb metadata and construct the immutable request context."""
    imdb_metadata: dict | None = None
    metadata_error: UpstreamServiceError | None = None
    canonical_media_type: MediaType | None = None
    try:
        with search_phase("metadata"):
            imdb_metadata = await services.resolve_imdb_metadata(imdb_id, settings)
    except UpstreamServiceError as exc:
        metadata_error = exc
        logger.warning("IMDb identity metadata lookup failed for imdb_id=%s: %s", imdb_id, exc)
    else:
        resolved_media_type = imdb_metadata.get("media_type") if isinstance(imdb_metadata, dict) else None
        if resolved_media_type in {"movie", "tv"}:
            canonical_media_type = resolved_media_type

    requested_resolution = extract_requested_resolution(user_message)
    base_request = SearchRequest(
        query=imdb_id,
        categories=get_categories(user_message, media_type=canonical_media_type),
        media_type=canonical_media_type,
        result_resolution=requested_resolution or preferences(settings).resolution,
    )
    return ImdbRequestContext(
        imdb_id=imdb_id,
        settings=settings,
        user_message=user_message,
        query_id=query_id,
        store=store,
        save_path_override=save_path_override,
        requester_id=requester_id,
        mode=mode,
        requested_resolution=requested_resolution,
        imdb_metadata=imdb_metadata,
        metadata_error=metadata_error,
        canonical_media_type=canonical_media_type,
        base_request=base_request,
        canonical_title=optional_metadata_string(imdb_metadata, "canonical_title"),
        canonical_year=optional_metadata_year(imdb_metadata),
        title_aliases=metadata_title_aliases(imdb_metadata),
    )


def _tv_identity_confirmation_response(context: ImdbRequestContext) -> HandleResponse:
    snapshot_request = snapshot_request_payload(
        user_message=context.user_message,
        search_request=context.base_request,
        settings=context.settings,
        requester_id=context.requester_id,
        imdb_id=context.imdb_id,
        media_type="tv",
        canonical_title=context.canonical_title,
        canonical_year=context.canonical_year,
        title_aliases=context.title_aliases,
    )
    context.store.create(
        query_id=context.query_id,
        request=snapshot_request,
        status="tv_identity_confirmation_required",
        reason="tv_identity_confirmation_required",
        results=[],
        metadata={
            "search_strategy": "tv_season",
            "content_scope": "series",
            "canonical_title": context.canonical_title,
        },
    )
    return HandleResponse(
        status="success",
        action="confirm_tv",
        message=CONFIRM_TV_IDENTITY_MESSAGE,
        message_key="tv_identity_confirmation_required",
        message_params={"title": context.canonical_title},
        query_id=context.query_id,
        snapshot_status="tv_identity_confirmation_required",
        imdb_id=context.imdb_id,
        media_type="tv",
        media_title=context.canonical_title,
        media_year=context.canonical_year,
        search_strategy="tv_season",
        content_scope="series",
        results=[],
    )


async def _search_and_validate(
    context: ImdbRequestContext,
    services: ImdbWorkflowServices,
) -> ImdbSearchContext:
    """Search Prowlarr, apply the IMDb identity gate, and save empty states."""
    with search_phase("indexer"):
        raw_results = await services.search_prowlarr(context.base_request, context.settings)
    media_type = context.canonical_media_type or infer_media_type(context.user_message, raw_results)
    saved_request = snapshot_request_payload(
        user_message=context.user_message,
        search_request=context.base_request,
        settings=context.settings,
        requester_id=context.requester_id,
        imdb_id=context.imdb_id,
        media_type=media_type,
        canonical_title=context.canonical_title,
        canonical_year=context.canonical_year,
        title_aliases=context.title_aliases,
    )
    if not raw_results:
        identity_metadata = {
            "search_strategy": "imdb",
            "raw_result_count": 0,
            "identity_verified_count": 0,
            "identity_rejected_count": 0,
            "identity_rejection_counts": {},
        }
        context.store.create(
            query_id=context.query_id,
            request=saved_request,
            status="imdb_empty",
            reason="imdb_no_results",
            results=[],
            metadata=identity_metadata,
        )
        return ImdbSearchContext(context, raw_results, media_type, saved_request, [], identity_metadata)

    identity_metadata_incomplete = (
        context.imdb_metadata is None
        or not context.canonical_title
        or (media_type == "movie" and context.canonical_year is None)
    )
    if identity_metadata_incomplete:
        context.store.create(
            query_id=context.query_id,
            request=saved_request,
            status="imdb_identity_unavailable",
            reason="imdb_identity_metadata_unavailable",
            results=[],
            metadata={
                "search_strategy": "imdb",
                "raw_result_count": len(raw_results),
                "identity_verified_count": 0,
                "identity_rejected_count": len(raw_results),
                "identity_rejection_counts": {"identity_metadata_incomplete": len(raw_results)},
            },
        )
        if context.metadata_error is not None:
            raise UpstreamServiceError("IMDb result identity could not be verified") from context.metadata_error
        raise UpstreamServiceError("IMDb result identity metadata is unavailable")

    with search_phase("validation"):
        identity_validation = validate_imdb_results(
            raw_results,
            imdb_id=context.imdb_id,
            canonical_title=context.canonical_title,
            title_aliases=context.title_aliases,
            year=context.canonical_year,
            media_type=media_type,
        )
    primary_results = identity_validation.verified_results
    identity_metadata = {
        "search_strategy": "imdb",
        "raw_result_count": len(raw_results),
        "identity_verified_count": len(primary_results),
        "identity_rejected_count": identity_validation.rejected_count,
        "identity_rejection_counts": identity_validation.rejection_counts,
        "results_verified_by_imdb_id": bool(primary_results),
    }
    logger.info(
        "IMDb identity gate kept %s/%s results for imdb_id=%s (rejections=%s)",
        len(primary_results),
        len(raw_results),
        context.imdb_id,
        identity_validation.rejection_counts,
    )
    if not primary_results:
        context.store.create(
            query_id=context.query_id,
            request=saved_request,
            status="imdb_empty",
            reason="imdb_no_identity_verified_results",
            results=[],
            metadata=identity_metadata,
        )
    return ImdbSearchContext(context, raw_results, media_type, saved_request, primary_results, identity_metadata)


def _complementary_search_response(search: ImdbSearchContext) -> HandleResponse:
    context = search.request
    return HandleResponse(
        status="success",
        action="complementary_search",
        message=COMPLEMENTARY_TRIGGER_MESSAGE,
        message_key="imdb_empty_complementary_starting",
        query_id=context.query_id,
        snapshot_status="imdb_empty",
        imdb_id=context.imdb_id,
        media_type=search.media_type,
        search_strategy="imdb",
        results_verified_by_imdb_id=False,
        results=[],
    )


async def _complete_verified_workflow(
    search: ImdbSearchContext,
    services: ImdbWorkflowServices,
) -> HandleResponse:
    """Choose an existing, manual, confirmed, or automatic download path."""
    context = search.request
    prefer_premium = contains_premium_quality_request(context.user_message)
    current_preferences = preferences(context.settings)
    if context.mode != "manual":
        existing_download = await find_existing_download_for_results(
            search.primary_results,
            context.settings,
            media_type=search.media_type,
            prefer_premium=prefer_premium,
            requested_resolution=context.requested_resolution,
            list_downloads_func=services.list_downloads_from_qbittorrent,
        )
        if existing_download:
            return await _existing_download_response(
                search,
                existing_download,
                prefer_premium=prefer_premium,
                preferences=current_preferences,
                services=services,
            )

    primary_ranked = rank_results(
        search.primary_results,
        media_type=search.media_type,
        prefer_premium=prefer_premium,
        requested_resolution=context.requested_resolution,
        require_min_seeders=False,
        preferences=current_preferences,
    )
    if context.mode == "manual":
        return await _manual_workflow_response(
            search,
            primary_ranked,
            prefer_premium=prefer_premium,
            preferences=current_preferences,
            services=services,
        )

    with search_phase("validation"):
        selected = await select_best_verified_result(
            search.primary_results,
            context.settings,
            media_type=search.media_type,
            prefer_premium=prefer_premium,
            requested_resolution=context.requested_resolution,
            identity_context={
                "imdb_id": context.imdb_id,
                "canonical_title": context.canonical_title,
                "title_aliases": context.title_aliases,
                "year": context.canonical_year,
                "media_type": search.media_type,
            },
            metadata_title_func=services.get_torrent_metadata_title,
        )
    _save_ready_snapshot(search, primary_ranked)
    if selected is None:
        return _auto_fallback_response(
            search,
            primary_ranked,
            prefer_premium=prefer_premium,
            preferences=current_preferences,
        )
    if context.mode == "confirm":
        return _confirm_response(search, primary_ranked, selected)
    return await _queue_selected_result(search, primary_ranked, selected, services)


async def _existing_download_response(
    search: ImdbSearchContext,
    existing_download: TorrentStatus,
    *,
    prefer_premium: bool,
    preferences: QualityPreferences,
    services: ImdbWorkflowServices,
) -> HandleResponse:
    context = search.request
    await services.tag_download_for_requester(context.settings, existing_download.hash, context.requester_id)
    await services.ensure_plex_naming(
        context.settings,
        status=existing_download,
        title=context.canonical_title,
        year=context.canonical_year,
        media_type=search.media_type,
    )
    ranked = rank_results(
        search.primary_results,
        media_type=search.media_type,
        prefer_premium=prefer_premium,
        requested_resolution=context.requested_resolution,
        require_min_seeders=False,
        preferences=preferences,
    )
    context.store.create(
        query_id=context.query_id,
        request=search.snapshot_request,
        status="already_in_qbittorrent",
        reason="matching_download_exists",
        results=ranked,
        metadata=search.identity_metadata,
    )
    display_title = clean_display_title(existing_download.name)
    quality = format_quality(parse_quality(existing_download.name))
    logger.info(
        "Existing qBittorrent download matched imdb_id=%s media_type=%s quality=%s hash=%s",
        context.imdb_id,
        search.media_type,
        quality,
        existing_download.hash,
    )
    seeders = existing_download.seeds or first_known_seeders(ranked)
    return HandleResponse(
        status="success",
        action="auto_download",
        search_strategy="imdb",
        results_verified_by_imdb_id=True,
        imdb_id=context.imdb_id,
        media_type=search.media_type,
        title=display_title,
        quality=quality,
        query_id=context.query_id,
        snapshot_status="already_in_qbittorrent",
        download_status=existing_download,
        message=auto_download_message(display_title, seeders, already_downloading=True),
        message_key="download_already_active",
        message_params=download_message_params(display_title, seeders),
        alternatives=to_manual_results(ranked[:_INLINE_ALTERNATIVE_LIMIT], compact_labels=True) or None,
    )


async def _manual_workflow_response(
    search: ImdbSearchContext,
    ranked: list[SearchResult],
    *,
    prefer_premium: bool,
    preferences: QualityPreferences,
    services: ImdbWorkflowServices,
) -> HandleResponse:
    context = search.request
    current_limit = manual_result_limit(context.settings)
    with search_phase("validation"):
        available = await available_manual_results(
            ranked,
            context.settings,
            limit=current_limit,
            availability_func=services.is_download_source_available,
        )
    context.store.create(
        query_id=context.query_id,
        request=search.snapshot_request,
        status="imdb_ready",
        reason="imdb_results_ready",
        results=available,
        metadata=search.identity_metadata,
    )
    return manual_results_response(
        available,
        status="success" if available else "not_found",
        message=MANUAL_RESULTS_MESSAGE,
        message_key="release_choices",
        media_type=search.media_type,
        prefer_premium=prefer_premium,
        requested_resolution=context.requested_resolution,
        query_id=context.query_id,
        snapshot_status="imdb_ready",
        preferences=preferences,
        compact_labels=True,
        manual_result_limit=current_limit,
        choice_style=choice_style(context.settings),
        imdb_id=context.imdb_id,
        search_strategy="imdb",
        results_verified_by_imdb_id=True,
        preserve_order=True,
        media_title=context.canonical_title,
        media_year=context.canonical_year,
    )


def _save_ready_snapshot(search: ImdbSearchContext, ranked: list[SearchResult]) -> None:
    context = search.request
    context.store.create(
        query_id=context.query_id,
        request=search.snapshot_request,
        status="imdb_ready",
        reason="imdb_results_ready",
        results=ranked,
        metadata=search.identity_metadata,
    )


def _auto_fallback_response(
    search: ImdbSearchContext,
    ranked: list[SearchResult],
    *,
    prefer_premium: bool,
    preferences: QualityPreferences,
) -> HandleResponse:
    context = search.request
    logger.info(
        "No auto-download candidate met the threshold for imdb_id=%s media_type=%s",
        context.imdb_id,
        search.media_type,
    )
    return manual_results_response(
        ranked,
        status="not_found",
        message=AUTO_FALLBACK_MESSAGE,
        message_key="auto_download_unavailable_release_choices",
        media_type=search.media_type,
        prefer_premium=prefer_premium,
        requested_resolution=context.requested_resolution,
        query_id=context.query_id,
        snapshot_status="imdb_ready",
        preferences=preferences,
        compact_labels=True,
        manual_result_limit=manual_result_limit(context.settings),
        choice_style=choice_style(context.settings),
        imdb_id=context.imdb_id,
        search_strategy="imdb",
        results_verified_by_imdb_id=True,
        media_title=context.canonical_title,
        media_year=context.canonical_year,
    )


def _confirm_response(
    search: ImdbSearchContext,
    ranked: list[SearchResult],
    selected: SearchResult,
) -> HandleResponse:
    context = search.request
    quality = format_quality(parse_quality(selected.title))
    display_title = clean_display_title(selected.title)
    alternatives = to_manual_results(
        [result for result in ranked if result.download_link != selected.download_link][:_INLINE_ALTERNATIVE_LIMIT],
        compact_labels=True,
    ) or None
    logger.info(
        "Confirm-mode selection for imdb_id=%s media_type=%s quality=%s seeders=%s indexer=%s",
        context.imdb_id,
        search.media_type,
        quality,
        selected.seeders,
        selected.indexer,
    )
    return HandleResponse(
        status="success",
        action="confirm",
        search_strategy="imdb",
        results_verified_by_imdb_id=True,
        imdb_id=context.imdb_id,
        media_type=search.media_type,
        title=display_title,
        quality=quality,
        query_id=context.query_id,
        snapshot_status="imdb_ready",
        message=(
            f"Top pick: {display_title} in {quality}. "
            "Send the download_link to /download (or call acquisition_download) to queue it."
        ),
        message_key="download_confirmation_required",
        message_params={"title": display_title, "quality": quality},
        results=to_manual_results([selected], compact_labels=True),
        alternatives=alternatives,
    )


async def _queue_selected_result(
    search: ImdbSearchContext,
    ranked: list[SearchResult],
    selected: SearchResult,
    services: ImdbWorkflowServices,
) -> HandleResponse:
    context = search.request
    quality = format_quality(parse_quality(selected.title))
    display_title = clean_display_title(selected.title)
    alternatives = to_manual_results(
        [result for result in ranked if result.download_link != selected.download_link][:_INLINE_ALTERNATIVE_LIMIT],
        compact_labels=True,
    ) or None
    library_route = None
    if routing_enabled(context.settings) and search.media_type == "movie":
        try:
            save_path, library_route = route_movie(
                context.settings, requester_id=context.requester_id, imdb_id=context.imdb_id,
                title=selected.title, query_id=context.query_id,
            )
        except MovieClassificationRequired:
            snapshot = context.store.read(context.query_id)
            latest = snapshot.snapshots[-1]
            index = next(i for i, row in enumerate(latest.results, 1) if row.download_link == selected.download_link)
            return HandleResponse(
                status="success", action="classify_movie", message="",
                message_key="movie_theme_classification_required", query_id=context.query_id,
                imdb_id=context.imdb_id, media_type="movie", snapshot_version=latest.version,
                continuation={"result_index": index, "snapshot_version": latest.version},
                snapshot_status="imdb_ready", search_strategy="imdb",
            )
    else:
        save_path = save_path_for_download(
            settings=context.settings,
            media_type=search.media_type,
            title=selected.title,
            override=context.save_path_override,
        )
    logger.info(
        "Auto-selected imdb_id=%s media_type=%s quality=%s seeders=%s indexer=%s save_path=%s",
        context.imdb_id,
        search.media_type,
        quality,
        selected.seeders,
        selected.indexer,
        save_path,
    )
    download_status = await services.add_download_to_qbittorrent(
        selected.download_link,
        context.settings,
        save_path=save_path,
        requester_id=context.requester_id,
    )
    if library_route is not None:
        from mpilot.acquisition.services.movie_library_controls import record_library_download

        library_route = record_library_download(
            context.settings, requester_id=context.requester_id, imdb_id=context.imdb_id,
            status=download_status, library_route=library_route,
        )
    await services.ensure_plex_naming(
        context.settings,
        status=download_status,
        title=context.canonical_title,
        year=context.canonical_year,
        media_type=search.media_type,
    )
    return HandleResponse(
        status="success",
        action="auto_download",
        search_strategy="imdb",
        results_verified_by_imdb_id=True,
        imdb_id=context.imdb_id,
        media_type=search.media_type,
        title=display_title,
        quality=quality,
        query_id=context.query_id,
        snapshot_status="imdb_ready",
        download_status=download_status,
        library_route=library_route,
        message=auto_download_message(display_title, selected.seeders),
        message_key="download_started",
        message_params=download_message_params(display_title, selected.seeders),
        alternatives=alternatives,
    )


def save_path_for_download(
    *,
    settings: Settings,
    media_type: MediaType,
    title: str,
    override: str | None = None,
) -> str:
    if override:
        return validate_save_path_override(override, settings)
    return default_save_path_for_title(settings=settings, media_type=media_type, title=title)


async def ensure_plex_naming(
    settings: Settings,
    *,
    status: TorrentStatus | None,
    title: str | None,
    year: int | None,
    media_type: MediaType,
) -> None:
    if not getattr(settings, "plex_naming_enabled", False) or status is None or not title:
        return
    try:
        register_plex_rename(
            settings,
            info_hash=status.hash,
            context=PlexNamingContext(title=title, year=year, media_type=media_type),
        )
        await process_pending_plex_renames(settings, info_hash=status.hash)
    except Exception:
        logger.exception("Could not apply Plex naming immediately for hash=%s", status.hash)


__all__ = [
    "ImdbRequestContext",
    "ImdbSearchContext",
    "ImdbWorkflowServices",
    "ensure_plex_naming",
    "handle_imdb_request",
    "save_path_for_download",
]
