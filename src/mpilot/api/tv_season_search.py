from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from mpilot.api.auth import require_snapshot_owner
from mpilot.api.response_helpers import choice_style, manual_result_limit, manual_results_response, preferences
from mpilot.api.result_selection import rank_results
from mpilot.acquisition.config import Settings, get_settings
from mpilot.acquisition.domain.imdb_identity import validate_imdb_results
from mpilot.acquisition.domain.quality import contains_premium_quality_request, extract_requested_resolution
from mpilot.acquisition.domain.tv_releases import (
    validate_tv_episode_results,
    validate_tv_season_pack_results,
)
from mpilot.acquisition.exceptions import ConfigurationError, UpstreamServiceError
from mpilot.acquisition.models import HandleResponse, SearchRequest, SearchResult, TvSeasonSearchRequest
from mpilot.acquisition.services.prowlarr import search_prowlarr
from mpilot.acquisition.services.query_snapshots import QuerySnapshotStore
from mpilot.acquisition.services.telemetry import search_phase, track_search_request


logger = logging.getLogger("mpilot.acquisition.api.tv-season-search")
router = APIRouter()

TV_CATEGORIES = [5040]
EPISODE_FALLBACK = (1, 2, 3)


@router.post(
    "/queries/{query_id}/tv-season-search",
    response_model=HandleResponse,
    operation_id="acquisition_search_tv_season",
    summary="Search one selected TV season with season-pack priority",
    description=(
        "Continue an ownership-bound TV query after the user selects a season. "
        "Search exact season packs first; only when no pack is verified, search the first three episodes."
    ),
    tags=["acquisition"],
)
@track_search_request("tv_season_search")
async def search_tv_season(
    query_id: str,
    selection: TvSeasonSearchRequest,
    request: Request,
) -> HandleResponse:
    try:
        settings = get_settings()
        store = QuerySnapshotStore(settings.query_snapshot_dir)
        snapshot = store.read(query_id)
        context = snapshot.request if isinstance(snapshot.request, dict) else {}
        owner_id = context.get("requester_id")
        require_snapshot_owner(request, owner_id if isinstance(owner_id, str) else None)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Query snapshot not found") from exc
    except ConfigurationError as exc:
        logger.error("Configuration error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    imdb_id = _optional_string(context.get("imdb_id")) or _optional_string(context.get("query"))
    canonical_title = _optional_string(context.get("canonical_title"))
    canonical_year = _optional_year(context.get("canonical_year"))
    title_aliases = _title_aliases(context.get("title_aliases"))
    if context.get("media_type") != "tv" or not imdb_id or not canonical_title:
        raise HTTPException(status_code=400, detail="Query is not a resolved TV season workflow")
    if snapshot.status == "tv_identity_confirmation_required":
        raise HTTPException(status_code=409, detail="TV identity must be confirmed before season search")

    season = selection.season
    original_input = _optional_string(context.get("input")) or imdb_id
    requested_resolution = extract_requested_resolution(original_input)
    prefer_premium = contains_premium_quality_request(original_input)
    categories = _categories(context.get("categories"))
    identity_context = {
        "imdb_id": imdb_id,
        "canonical_title": canonical_title,
        "title_aliases": title_aliases,
        "year": canonical_year,
        "media_type": "tv",
    }
    episode = selection.episode
    if episode is not None:
        return await _search_single_tv_episode(
            settings,
            store=store,
            query_id=query_id,
            imdb_id=imdb_id,
            canonical_title=canonical_title,
            canonical_year=canonical_year,
            season=season,
            episode=episode,
            categories=categories,
            requested_resolution=requested_resolution,
            prefer_premium=prefer_premium,
            identity_context=identity_context,
        )

    try:
        with search_phase("indexer"):
            raw_season_results = await _search_tv_releases(
                settings,
                imdb_id=imdb_id,
                canonical_title=canonical_title,
                season=season,
                episode=None,
                categories=categories,
                requested_resolution=requested_resolution,
            )
    except UpstreamServiceError as exc:
        store.append(
            query_id=query_id,
            status="tv_season_search_error",
            reason="tv_season_search_upstream_error",
            results=[],
            metadata={"season": season, "content_scope": "season_pack"},
        )
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    with search_phase("validation"):
        identity_verified = validate_imdb_results(raw_season_results, **identity_context).verified_results
        season_packs = validate_tv_season_pack_results(identity_verified, season=season)
        ranked_packs = _dedupe_release_titles(
            rank_results(
                season_packs,
                media_type="tv",
                prefer_premium=prefer_premium,
                requested_resolution=requested_resolution,
                require_min_seeders=False,
                preferences=preferences(settings),
            )
        )
    if ranked_packs:
        query_used = f"{canonical_title} S{season:02d}"
        saved_snapshot = store.append(
            query_id=query_id,
            status="tv_season_pack_ready",
            reason="tv_season_pack_results_ready",
            results=ranked_packs,
            metadata={
                "season": season,
                "content_scope": "season_pack",
                "query_used": query_used,
                "raw_result_count": len(raw_season_results),
                "identity_verified_count": len(identity_verified),
                "season_pack_count": len(ranked_packs),
            },
        )
        return manual_results_response(
            ranked_packs,
            status="success",
            message=f"I found complete-season releases for season {season}. Choose one:",
            message_key="tv_season_pack_choices",
            message_params={"title": canonical_title, "season": str(season)},
            media_type="tv",
            prefer_premium=prefer_premium,
            requested_resolution=requested_resolution,
            query_id=query_id,
            snapshot_status="tv_season_pack_ready",
            snapshot_version=saved_snapshot.snapshots[-1].version,
            preferences=preferences(settings),
            compact_labels=False,
            manual_result_limit=manual_result_limit(settings),
            choice_style=choice_style(settings),
            imdb_id=imdb_id,
            search_strategy="tv_season",
            query_used=query_used,
            results_verified_by_imdb_id=True,
            preserve_order=True,
            content_scope="season_pack",
            season=season,
            show_full_titles=True,
            media_title=canonical_title,
            media_year=canonical_year,
        )

    try:
        episode_results = await _episode_fallback_results(
            settings,
            imdb_id=imdb_id,
            canonical_title=canonical_title,
            season=season,
            categories=categories,
            requested_resolution=requested_resolution,
            prefer_premium=prefer_premium,
            identity_context=identity_context,
            broad_results=raw_season_results,
        )
    except UpstreamServiceError as exc:
        store.append(
            query_id=query_id,
            status="tv_episode_fallback_error",
            reason="tv_episode_fallback_upstream_error",
            results=[],
            metadata={"season": season, "content_scope": "episode_bundle"},
        )
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    available_episodes = sorted(
        {episode for result in episode_results for episode in (result.episodes or []) if episode in EPISODE_FALLBACK}
    )
    if not episode_results:
        store.append(
            query_id=query_id,
            status="tv_season_empty",
            reason="tv_season_pack_and_episode_fallback_empty",
            results=[],
            metadata={
                "season": season,
                "content_scope": "episode_bundle",
                "requested_episodes": list(EPISODE_FALLBACK),
                "raw_result_count": len(raw_season_results),
            },
        )
        return HandleResponse(
            status="not_found",
            action="show_results",
            message=f"No verified season {season} pack or first-three-episode releases were found.",
            message_key="tv_season_no_results",
            message_params={"title": canonical_title, "season": str(season)},
            query_id=query_id,
            snapshot_status="tv_season_empty",
            imdb_id=imdb_id,
            media_type="tv",
            search_strategy="tv_season",
            content_scope="episode_bundle",
            season=season,
            episodes=[],
            results_verified_by_imdb_id=True,
            results=[],
        )

    saved_snapshot = store.append(
        query_id=query_id,
        status="tv_episode_fallback_ready",
        reason="tv_episode_fallback_results_ready",
        results=episode_results,
        metadata={
            "season": season,
            "content_scope": "episode_bundle",
            "requested_episodes": list(EPISODE_FALLBACK),
            "available_episodes": available_episodes,
            "season_pack_count": 0,
        },
    )
    response = manual_results_response(
        episode_results,
        status="success",
        message=(
            f"No complete-season release was found for season {season}. "
            "I found verified releases for the available first three episodes. Download them together?"
        ),
        message_key="tv_episode_bundle_confirmation",
        message_params={
            "title": canonical_title,
            "season": str(season),
            "episodes": ",".join(str(value) for value in available_episodes),
        },
        media_type="tv",
        prefer_premium=prefer_premium,
        requested_resolution=requested_resolution,
        query_id=query_id,
        snapshot_status="tv_episode_fallback_ready",
        snapshot_version=saved_snapshot.snapshots[-1].version,
        preferences=preferences(settings),
        compact_labels=False,
        manual_result_limit=len(episode_results),
        choice_style=choice_style(settings),
        imdb_id=imdb_id,
        search_strategy="tv_season",
        results_verified_by_imdb_id=True,
        preserve_order=True,
        content_scope="episode_bundle",
        season=season,
        episodes=available_episodes,
        show_full_titles=True,
        media_title=canonical_title,
        media_year=canonical_year,
    )
    return response.model_copy(
        update={
            "action": "confirm_episode_bundle",
            "choice_buttons": None,
            "ui_hints": None,
        }
    )


async def _search_single_tv_episode(
    settings: Settings,
    *,
    store: QuerySnapshotStore,
    query_id: str,
    imdb_id: str,
    canonical_title: str,
    canonical_year: int | None,
    season: int,
    episode: int,
    categories: list[int],
    requested_resolution: str | None,
    prefer_premium: bool,
    identity_context: dict[str, Any],
) -> HandleResponse:
    selection_code = f"S{season:02d}E{episode:02d}"
    try:
        with search_phase("indexer"):
            raw_results = await _search_tv_releases(
                settings,
                imdb_id=imdb_id,
                canonical_title=canonical_title,
                season=season,
                episode=episode,
                categories=categories,
                requested_resolution=requested_resolution,
            )
    except UpstreamServiceError as exc:
        store.append(
            query_id=query_id,
            status="tv_episode_search_error",
            reason="tv_episode_search_upstream_error",
            results=[],
            metadata={"season": season, "episode": episode, "content_scope": "episode"},
        )
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    with search_phase("validation"):
        identity_verified = validate_imdb_results(raw_results, **identity_context).verified_results
        exact_episode_results = validate_tv_episode_results(
            identity_verified,
            season=season,
            episode=episode,
        )
        ranked_results = _dedupe_release_titles(
            rank_results(
                exact_episode_results,
                media_type="tv",
                prefer_premium=prefer_premium,
                requested_resolution=requested_resolution,
                require_min_seeders=False,
                preferences=preferences(settings),
            )
        )
    query_used = f"{canonical_title} {selection_code}"
    if not ranked_results:
        store.append(
            query_id=query_id,
            status="tv_episode_empty",
            reason="tv_episode_results_empty",
            results=[],
            metadata={
                "season": season,
                "episode": episode,
                "content_scope": "episode",
                "query_used": query_used,
                "raw_result_count": len(raw_results),
                "identity_verified_count": len(identity_verified),
            },
        )
        return HandleResponse(
            status="not_found",
            action="show_results",
            message=f"No verified releases were found for {selection_code}.",
            message_key="tv_episode_no_results",
            message_params={
                "title": canonical_title,
                "season": str(season),
                "episode": str(episode),
                "selection": selection_code,
            },
            query_id=query_id,
            snapshot_status="tv_episode_empty",
            imdb_id=imdb_id,
            media_type="tv",
            media_title=canonical_title,
            media_year=canonical_year,
            search_strategy="tv_season",
            query_used=query_used,
            content_scope="episode",
            season=season,
            episodes=[episode],
            results_verified_by_imdb_id=True,
            results=[],
        )

    saved_snapshot = store.append(
        query_id=query_id,
        status="tv_episode_ready",
        reason="tv_episode_results_ready",
        results=ranked_results,
        metadata={
            "season": season,
            "episode": episode,
            "content_scope": "episode",
            "query_used": query_used,
            "raw_result_count": len(raw_results),
            "identity_verified_count": len(identity_verified),
            "episode_result_count": len(ranked_results),
        },
    )
    return manual_results_response(
        ranked_results,
        status="success",
        message=f"I found verified releases for {selection_code}. Choose one:",
        message_key="tv_episode_choices",
        message_params={
            "title": canonical_title,
            "season": str(season),
            "episode": str(episode),
            "selection": selection_code,
        },
        media_type="tv",
        prefer_premium=prefer_premium,
        requested_resolution=requested_resolution,
        query_id=query_id,
        snapshot_status="tv_episode_ready",
        snapshot_version=saved_snapshot.snapshots[-1].version,
        preferences=preferences(settings),
        compact_labels=False,
        manual_result_limit=manual_result_limit(settings),
        choice_style=choice_style(settings),
        imdb_id=imdb_id,
        search_strategy="tv_season",
        query_used=query_used,
        results_verified_by_imdb_id=True,
        preserve_order=True,
        content_scope="episode",
        season=season,
        episodes=[episode],
        show_full_titles=True,
        media_title=canonical_title,
        media_year=canonical_year,
    )


async def _episode_fallback_results(
    settings: Settings,
    *,
    imdb_id: str,
    canonical_title: str,
    season: int,
    categories: list[int],
    requested_resolution: str | None,
    prefer_premium: bool,
    identity_context: dict[str, Any],
    broad_results: list[SearchResult],
) -> list[SearchResult]:
    with search_phase("validation"):
        broad_verified = validate_imdb_results(broad_results, **identity_context).verified_results

    def best(results: list[SearchResult], episode: int) -> SearchResult | None:
        exact = validate_tv_episode_results(results, season=season, episode=episode)
        ranked = rank_results(
            exact, media_type="tv", prefer_premium=prefer_premium,
            requested_resolution=requested_resolution, require_min_seeders=False,
            preferences=preferences(settings),
        )
        return ranked[0] if ranked else None

    with search_phase("validation"):
        by_episode = {episode: best(broad_verified, episode) for episode in EPISODE_FALLBACK}
    missing = [episode for episode, result in by_episode.items() if result is None]
    with search_phase("indexer"):
        groups = await asyncio.gather(*[
            _search_tv_releases(
                settings, imdb_id=imdb_id, canonical_title=canonical_title,
                season=season, episode=episode, categories=categories,
                requested_resolution=requested_resolution,
            )
            for episode in missing
        ], return_exceptions=True)
    failures: list[Exception] = []
    for episode, group in zip(missing, groups):
        if isinstance(group, Exception):
            failures.append(group)
            logger.warning("TV episode fallback search failed for S%02dE%02d: %s", season, episode, group)
            continue
        with search_phase("validation"):
            verified = validate_imdb_results(group, **identity_context).verified_results
            by_episode[episode] = best(verified, episode)
    selected = [result for result in by_episode.values() if result is not None]
    if not selected and failures and len(failures) == len(missing):
        first = failures[0]
        if isinstance(first, UpstreamServiceError):
            raise first
        raise UpstreamServiceError("TV episode fallback search failed") from first
    return _merge_episode_selections(selected)


async def _search_tv_releases(
    settings: Settings,
    *,
    imdb_id: str,
    canonical_title: str,
    season: int,
    episode: int | None,
    categories: list[int],
    requested_resolution: str | None,
) -> list[SearchResult]:
    native_ids = list(dict.fromkeys(getattr(settings, "prowlarr_imdb_native_indexer_ids", None) or []))
    keyword_ids = list(dict.fromkeys(getattr(settings, "prowlarr_imdb_keyword_indexer_ids", None) or []))
    routing_configured = any(
        getattr(settings, name, None) is not None
        for name in (
            "prowlarr_imdb_native_indexer_ids",
            "prowlarr_imdb_keyword_indexer_ids",
            "prowlarr_imdb_disabled_indexer_ids",
        )
    )
    searches: list[tuple[str, Any]] = []
    if native_ids:
        searches.append(
            (
                "native",
                search_prowlarr(
                    SearchRequest(
                        query=imdb_id,
                        categories=categories,
                        indexer_ids=native_ids,
                        media_type="tv",
                        season=season,
                        episode=episode,
                        result_resolution=requested_resolution or preferences(settings).resolution,
                    ),
                    settings,
                ),
            )
        )
    if keyword_ids or not routing_configured:
        suffix = f"S{season:02d}" + (f"E{episode:02d}" if episode is not None else "")
        searches.append(
            (
                "keyword",
                search_prowlarr(
                    SearchRequest(
                        query=f"{canonical_title} {suffix}",
                        categories=categories,
                        indexer_ids=keyword_ids or None,
                        media_type="tv",
                        result_resolution=requested_resolution or preferences(settings).resolution,
                    ),
                    settings,
                ),
            )
        )
    if not searches:
        return []

    groups = await asyncio.gather(*(search for _mode, search in searches), return_exceptions=True)
    successful: list[list[SearchResult]] = []
    failures: list[Exception] = []
    for (mode, _search), group in zip(searches, groups):
        if isinstance(group, Exception):
            failures.append(group)
            logger.warning("TV %s search failed: %s", mode, group)
            continue
        successful.append(
            [
                result
                if result.source_search_mode == mode
                else result.model_copy(update={"source_search_mode": mode})
                for result in group
            ]
        )
    if not successful and failures:
        first = failures[0]
        if isinstance(first, UpstreamServiceError):
            raise first
        raise UpstreamServiceError("TV season search failed") from first
    return _merge_results(successful)


def _merge_results(groups: list[list[SearchResult]]) -> list[SearchResult]:
    merged: list[SearchResult] = []
    seen: set[str] = set()
    for group in groups:
        for result in group:
            key = result.download_link.casefold()
            if key in seen:
                continue
            seen.add(key)
            merged.append(result)
    return merged


def _merge_episode_selections(results: list[SearchResult]) -> list[SearchResult]:
    merged: list[SearchResult] = []
    positions: dict[str, int] = {}
    for result in results:
        key = result.download_link.casefold()
        if key not in positions:
            positions[key] = len(merged)
            merged.append(result)
            continue
        position = positions[key]
        existing = merged[position]
        episodes = sorted(set(existing.episodes or []) | set(result.episodes or []))
        merged[position] = existing.model_copy(update={"episodes": episodes})
    return merged


def _dedupe_release_titles(results: list[SearchResult]) -> list[SearchResult]:
    deduped: list[SearchResult] = []
    seen: set[str] = set()
    for result in results:
        key = _release_title_key(result.title)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(result)
    return deduped


def _release_title_key(title: str) -> str:
    normalized = re.sub(
        r"(?i)\b(?:season|saison|temporada|staffel)[ ._-]*(\d{1,2})\b",
        lambda match: f"s{int(match.group(1)):02d}",
        title,
    )
    normalized = re.sub(
        r"(?i)(?<![a-z0-9])s(\d{1,2})(?![a-z0-9])",
        lambda match: f"s{int(match.group(1)):02d}",
        normalized,
    )
    tokens = re.findall(r"[a-z0-9]+", normalized.casefold())
    collapsed: list[str] = []
    for token in tokens:
        if collapsed and token == collapsed[-1] and re.fullmatch(r"s\d{2}", token):
            continue
        collapsed.append(token)
    return " ".join(collapsed)


def _optional_string(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _optional_year(value: object) -> int | None:
    try:
        year = int(value)
    except (TypeError, ValueError):
        return None
    return year if 1800 <= year <= 2200 else None


def _title_aliases(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(item.strip() for item in value if isinstance(item, str) and item.strip()))


def _categories(value: object) -> list[int]:
    if not isinstance(value, list):
        return list(TV_CATEGORIES)
    tv_categories = [item for item in value if isinstance(item, int) and item // 1000 == 5]
    return tv_categories or list(TV_CATEGORIES)
