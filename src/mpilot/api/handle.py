"""Public acquisition handle facade.

This module owns request authentication and input routing. The workflow
stages live in :mod:`title_resolution`, :mod:`imdb_workflow`,
:mod:`result_selection`, and :mod:`response_helpers` so the movie and TV
facades share the same policies without importing private handle helpers.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from mpilot.acquisition.config import Settings, get_settings
from mpilot.acquisition.domain.quality import extract_imdb_id, normalize_user_message
from mpilot.acquisition.exceptions import ConfigurationError, UpstreamServiceError
from mpilot.acquisition.models import HandleRequest, HandleResponse
from mpilot.acquisition.services.imdb_suggestions import (
    search_imdb_keyword_candidates,
    search_imdb_title_candidates,
)
from mpilot.acquisition.services.plex_metadata import resolve_plex_metadata
from mpilot.acquisition.services.prowlarr import search_prowlarr
from mpilot.acquisition.services.qbittorrent import (
    add_download_to_qbittorrent,
    list_downloads_from_qbittorrent,
    tag_download_for_requester,
)
from mpilot.acquisition.services.query_snapshots import QuerySnapshotStore, create_query_id
from mpilot.acquisition.services.telemetry import track_search_request
from mpilot.acquisition.services.wikidata import (
    resolve_external_movie_id,
    resolve_imdb_metadata,
    search_movie_candidates,
)

from mpilot.api.auth import bind_requester
from mpilot.api import result_selection
from mpilot.api.imdb_workflow import (
    ImdbWorkflowServices,
    ensure_plex_naming,
    handle_imdb_request,
)
from mpilot.api.response_helpers import (
    AUTO_FALLBACK_MESSAGE,
    CHOOSE_TITLE_MESSAGE,
    CHOOSE_TV_SEASON_MESSAGE,
    CHOICE_STYLES,
    COMPLEMENTARY_TRIGGER_MESSAGE,
    CONFIRM_TV_IDENTITY_MESSAGE,
    DEFAULT_CHOICE_STYLE,
    DEFAULT_MANUAL_RESULT_LIMIT,
    DEFAULT_SEARCH_CATEGORIES,
    FULL_MOVIE_TV_CATEGORIES,
    MANUAL_RESULTS_MESSAGE,
    MANUAL_RESULT_LIMIT,
    MAX_MANUAL_RESULT_LIMIT,
    choose_title_response,
    get_categories,
    needs_imdb_response,
    query_snapshot_dir,
)
from mpilot.api.title_resolution import MOVIE_CANDIDATE_LIMIT, TitleResolutionDependencies, resolve_title_candidates


logger = logging.getLogger("mpilot.acquisition.api.handle")
router = APIRouter()

EXTERNAL_ID_UNRESOLVED_MESSAGE = (
    "I couldn't match that link to a movie reliably. "
    "For faster and more precise results, please send the IMDb link or IMDb ID instead."
)
KEYWORD_UNRESOLVED_MESSAGE = (
    "I couldn't find a movie or show matching that title. "
    "Please send the IMDb link or IMDb ID and I'll take it from there."
)
METADATA_VERIFICATION_LIMIT = 10
METADATA_VERIFICATION_BATCH_SIZE = 2
MANUAL_AVAILABILITY_BATCH_SIZE = 5
MANUAL_AVAILABILITY_SCAN_MULTIPLIER = 3


@router.post(
    "/handle",
    response_model=HandleResponse,
    operation_id="acquisition_handle",
    summary="Search or download a movie or TV show",
    description=(
        "Use MPilot acquisition to handle one movie or TV request. IMDb IDs and supported Douban/AlloCine "
        "links resolve to the canonical IMDb flow. Public Plex share/watch links resolve to a title-and-year "
        "confirmation flow; by default all input returns ranked choices."
    ),
    tags=["acquisition"],
)
@track_search_request("handle")
async def handle(request: HandleRequest, background_tasks: BackgroundTasks, http_request: Request) -> HandleResponse:
    """Authenticate a request and route it to the appropriate workflow."""
    try:
        effective_user_id = bind_requester(http_request, request.user_id)
        if effective_user_id != request.user_id:
            request = request.model_copy(update={"user_id": effective_user_id})
        settings = get_settings()
        user_message = normalize_user_message(request.user_message)
        imdb_id = extract_imdb_id(user_message)
        query_id = create_query_id()
        store = QuerySnapshotStore(query_snapshot_dir(settings))
        mode = _resolve_mode(request.mode, settings)

        if imdb_id:
            logger.info("Handling IMDb request for user_id=%s mode=%s", request.user_id or "anonymous", mode)
            return await _handle_imdb_request(
                imdb_id,
                settings,
                user_message=user_message,
                query_id=query_id,
                store=store,
                background_tasks=background_tasks,
                save_path_override=request.save_path,
                requester_id=request.user_id,
                mode=mode,
            )

        resolution = await resolve_title_candidates(
            user_message,
            settings,
            dependencies=TitleResolutionDependencies(
                resolve_plex_metadata=resolve_plex_metadata,
                resolve_external_movie_id=resolve_external_movie_id,
                search_imdb_title_candidates=search_imdb_title_candidates,
                search_imdb_keyword_candidates=search_imdb_keyword_candidates,
                search_movie_candidates=search_movie_candidates,
            ),
        )
        plex_title = resolution.plex_title
        if resolution.plex_resolution is not None and not plex_title:
            logger.info(
                "Could not extract title metadata from Plex URL for user_id=%s",
                request.user_id or "anonymous",
            )
            return needs_imdb_response(
                query_id=query_id,
                store=store,
                user_message=user_message,
                settings=settings,
                message=KEYWORD_UNRESOLVED_MESSAGE,
                message_key="title_unresolved_needs_imdb",
                snapshot_status="plex_metadata_unresolved",
                requester_id=request.user_id,
            )

        external_resolution = resolution.external_resolution
        if external_resolution and external_resolution.get("imdb_id"):
            logger.info(
                "Resolved %s source_id=%s to imdb_id=%s for user_id=%s mode=%s",
                external_resolution.get("source"),
                external_resolution.get("source_id"),
                external_resolution.get("imdb_id"),
                request.user_id or "anonymous",
                mode,
            )
            return await _handle_imdb_request(
                str(external_resolution["imdb_id"]),
                settings,
                user_message=user_message,
                query_id=query_id,
                store=store,
                background_tasks=background_tasks,
                save_path_override=request.save_path,
                requester_id=request.user_id,
                mode=mode,
            )
        if external_resolution:
            logger.info(
                "Could not resolve external movie source=%s source_id=%s for user_id=%s",
                external_resolution.get("source"),
                external_resolution.get("source_id"),
                request.user_id or "anonymous",
            )
            return needs_imdb_response(
                query_id=query_id,
                store=store,
                user_message=user_message,
                settings=settings,
                message=EXTERNAL_ID_UNRESOLVED_MESSAGE,
                message_key="external_id_unresolved_needs_imdb",
                snapshot_status="external_id_unresolved",
                requester_id=request.user_id,
            )

        logger.info("Handling keyword request for user_id=%s", request.user_id or "anonymous")
        candidates = resolution.candidates
        if not candidates:
            logger.info(
                "No movie/show candidate matched the keyword for user_id=%s",
                request.user_id or "anonymous",
            )
            return needs_imdb_response(
                query_id=query_id,
                store=store,
                user_message=user_message,
                settings=settings,
                message=KEYWORD_UNRESOLVED_MESSAGE,
                message_key="title_unresolved_needs_imdb",
                snapshot_status="keyword_unresolved",
                requester_id=request.user_id,
            )

        logger.info(
            "Keyword matched %d candidates for user_id=%s",
            len(candidates),
            request.user_id or "anonymous",
        )
        return choose_title_response(
            candidates,
            query_id=query_id,
            store=store,
            user_message=user_message,
            settings=settings,
            requester_id=request.user_id,
            search_query=resolution.title_query,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ConfigurationError as exc:
        logger.error("Configuration error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except UpstreamServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


async def _handle_imdb_request(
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
) -> HandleResponse:
    """Keep provider monkeypatch seams at the facade while delegating stages."""
    return await handle_imdb_request(
        imdb_id,
        settings,
        user_message=user_message,
        query_id=query_id,
        store=store,
        background_tasks=background_tasks,
        save_path_override=save_path_override,
        requester_id=requester_id,
        mode=mode,
        services=_workflow_services(),
    )


def _workflow_services() -> ImdbWorkflowServices:
    return ImdbWorkflowServices(
        resolve_imdb_metadata=resolve_imdb_metadata,
        search_prowlarr=search_prowlarr,
        list_downloads_from_qbittorrent=list_downloads_from_qbittorrent,
        tag_download_for_requester=tag_download_for_requester,
        add_download_to_qbittorrent=add_download_to_qbittorrent,
        get_torrent_metadata_title=result_selection.get_torrent_metadata_title,
        is_download_source_available=result_selection.is_download_source_available,
        ensure_plex_naming=ensure_plex_naming,
    )


def _resolve_mode(request_mode: str | None, settings: Settings) -> str:
    if request_mode:
        return request_mode
    default = getattr(settings, "default_mode", "manual") or "manual"
    return default if default in ("auto", "manual", "confirm") else "manual"


__all__ = [
    "AUTO_FALLBACK_MESSAGE",
    "CHOOSE_TITLE_MESSAGE",
    "CHOOSE_TV_SEASON_MESSAGE",
    "CHOICE_STYLES",
    "COMPLEMENTARY_TRIGGER_MESSAGE",
    "CONFIRM_TV_IDENTITY_MESSAGE",
    "DEFAULT_CHOICE_STYLE",
    "DEFAULT_MANUAL_RESULT_LIMIT",
    "DEFAULT_SEARCH_CATEGORIES",
    "EXTERNAL_ID_UNRESOLVED_MESSAGE",
    "FULL_MOVIE_TV_CATEGORIES",
    "KEYWORD_UNRESOLVED_MESSAGE",
    "MANUAL_RESULTS_MESSAGE",
    "MANUAL_RESULT_LIMIT",
    "MAX_MANUAL_RESULT_LIMIT",
    "MOVIE_CANDIDATE_LIMIT",
    "get_categories",
    "handle",
    "router",
]
