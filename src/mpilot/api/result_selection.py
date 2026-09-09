"""Release validation, ranking, and existing-download selection.

This module owns the policy that turns provider results into safe release
choices.  Response rendering lives in :mod:`response_helpers`; title/IMDb
resolution lives in :mod:`title_resolution` and :mod:`imdb_workflow`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from urllib.parse import urlparse

from mpilot.acquisition.config import Settings
from mpilot.acquisition.domain.imdb_identity import validate_imdb_results
from mpilot.acquisition.domain.quality import (
    DEFAULT_QUALITY_PREFERENCES,
    MediaType,
    QualityPreferences,
    calculate_quality_preference,
    calculate_score,
    clean_display_title,
    combine_quality_and_swarm_score,
    is_low_resolution_release,
    parse_quality,
)
from mpilot.acquisition.domain.torrent_metadata import parse_torrent_name
from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.models import SearchResult, TorrentStatus
from mpilot.acquisition.services.qbittorrent import (
    _build_torrent_add_payload,
    _download_torrent_file,
    list_downloads_from_qbittorrent,
)
from mpilot.api.options import manual_result_limit, preferences


logger = logging.getLogger("mpilot.acquisition.api.result-selection")

METADATA_VERIFICATION_LIMIT = 10
METADATA_VERIFICATION_BATCH_SIZE = 2
MANUAL_AVAILABILITY_BATCH_SIZE = 5
MANUAL_AVAILABILITY_SCAN_MULTIPLIER = 3


def _manual_release_key(result: SearchResult) -> tuple[str, int | None]:
    from mpilot.acquisition.domain.quality import format_choice_label

    return format_choice_label(parse_quality(result.title)), result.size


def _availability_checks_enabled(settings: Settings) -> bool:
    return bool(
        str(getattr(settings, "prowlarr_url", "") or "").strip()
        and str(getattr(settings, "prowlarr_api_key", "") or "").strip()
    )


def _is_direct_peer_link(download_link: str) -> bool:
    return urlparse(download_link).scheme.lower() in {"magnet", "bc"}


async def is_download_source_available(result: SearchResult, settings: Settings) -> bool:
    try:
        await _build_torrent_add_payload(result.download_link, settings)
    except UpstreamServiceError:
        logger.info("Skipping unavailable manual result indexer=%s", result.indexer or "unknown")
        return False
    return True


async def available_manual_results(
    results: list[SearchResult],
    settings: Settings,
    *,
    limit: int,
    availability_func: Callable[[SearchResult, Settings], Awaitable[bool]] | None = None,
) -> list[SearchResult]:
    if not _availability_checks_enabled(settings):
        return results
    availability_func = availability_func or is_download_source_available
    direct_peer_results = [result for result in results if _is_direct_peer_link(result.download_link)]
    http_results = [result for result in results if not _is_direct_peer_link(result.download_link)]
    available: list[SearchResult] = []
    seen: set[tuple[str, int | None]] = set()

    def keep(result: SearchResult) -> None:
        key = _manual_release_key(result)
        if key not in seen:
            seen.add(key)
            available.append(result)

    for result in direct_peer_results:
        keep(result)
        if len(available) >= limit:
            return available

    max_http_checks = max(limit, limit * MANUAL_AVAILABILITY_SCAN_MULTIPLIER)
    http_candidates = http_results[:max_http_checks]
    for start in range(0, len(http_candidates), MANUAL_AVAILABILITY_BATCH_SIZE):
        batch = http_candidates[start : start + MANUAL_AVAILABILITY_BATCH_SIZE]
        checks = await asyncio.gather(*(availability_func(result, settings) for result in batch))
        for result, is_available in zip(batch, checks):
            if is_available:
                keep(result)
            if len(available) >= limit:
                return available
    return available


def result_rank_score(
    result: SearchResult,
    *,
    media_type: MediaType,
    prefer_premium: bool,
    requested_resolution: str | None,
    require_min_seeders: bool,
    preferences: QualityPreferences = DEFAULT_QUALITY_PREFERENCES,
) -> int | None:
    if require_min_seeders:
        return calculate_score(
            result,
            media_type=media_type,
            prefer_premium=prefer_premium,
            requested_resolution=requested_resolution,
            preferences=preferences,
        )
    preference_score = calculate_quality_preference(
        result,
        media_type=media_type,
        prefer_premium=prefer_premium,
        requested_resolution=requested_resolution,
        preferences=preferences,
        allow_resolution_fallback=requested_resolution is None and not prefer_premium,
    )
    if preference_score is None:
        return None
    return combine_quality_and_swarm_score(preference_score, result.seeders)


def rank_results(
    results: list[SearchResult],
    *,
    media_type: MediaType,
    prefer_premium: bool,
    requested_resolution: str | None,
    require_min_seeders: bool,
    preferences: QualityPreferences = DEFAULT_QUALITY_PREFERENCES,
) -> list[SearchResult]:
    ranked: list[tuple[int, int, int, SearchResult]] = []
    for result in results:
        if is_low_resolution_release(result.title):
            continue
        score = result_rank_score(
            result,
            media_type=media_type,
            prefer_premium=prefer_premium,
            requested_resolution=requested_resolution,
            require_min_seeders=require_min_seeders,
            preferences=preferences,
        )
        if score is None:
            continue
        ranked.append((score, result.seeders or 0, result.size or 0, result))
    ranked.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return [item[3] for item in ranked]


def select_best_result(
    results: list[SearchResult],
    *,
    media_type: MediaType,
    prefer_premium: bool,
    requested_resolution: str | None = None,
    preferences: QualityPreferences = DEFAULT_QUALITY_PREFERENCES,
) -> SearchResult | None:
    ranked_results = rank_results(
        results,
        media_type=media_type,
        prefer_premium=prefer_premium,
        requested_resolution=requested_resolution,
        require_min_seeders=True,
        preferences=preferences,
    )
    return ranked_results[0] if ranked_results else None


async def get_torrent_metadata_title(result: SearchResult, settings: Settings) -> str | None:
    parsed = urlparse(result.download_link)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.path.rstrip("/").endswith("/download"):
        return None
    try:
        content = await _download_torrent_file(result.download_link, settings)
    except UpstreamServiceError:
        return None
    return parse_torrent_name(content)


async def result_with_torrent_metadata_title(
    result: SearchResult,
    settings: Settings,
    *,
    metadata_title_func: Callable[[SearchResult, Settings], Awaitable[str | None]] | None = None,
) -> SearchResult:
    metadata_title_func = metadata_title_func or get_torrent_metadata_title
    metadata_title = await metadata_title_func(result, settings)
    if not metadata_title:
        return result
    return result.model_copy(update={"title": metadata_title})


async def select_best_verified_result(
    results: list[SearchResult],
    settings: Settings,
    *,
    media_type: MediaType,
    prefer_premium: bool,
    requested_resolution: str | None = None,
    identity_context: dict | None = None,
    preferences_func: Callable[[Settings], QualityPreferences] | None = None,
    metadata_title_func: Callable[[SearchResult, Settings], Awaitable[str | None]] | None = None,
) -> SearchResult | None:
    preferences_func = preferences_func or preferences
    current_preferences = preferences_func(settings)
    ranked_results = rank_results(
        results,
        media_type=media_type,
        prefer_premium=prefer_premium,
        requested_resolution=requested_resolution,
        require_min_seeders=True,
        preferences=current_preferences,
    )
    if not ranked_results:
        return None

    best_score: int | None = None
    best_result: SearchResult | None = None
    verification_results = ranked_results[:METADATA_VERIFICATION_LIMIT]
    for start in range(0, len(verification_results), METADATA_VERIFICATION_BATCH_SIZE):
        batch = verification_results[start : start + METADATA_VERIFICATION_BATCH_SIZE]
        original_scores = [
            calculate_score(
                result,
                media_type=media_type,
                prefer_premium=prefer_premium,
                requested_resolution=requested_resolution,
                preferences=preferences_func(settings),
            )
            for result in batch
        ]
        if best_score is not None and all(
            original_score is None or best_score >= original_score for original_score in original_scores
        ):
            break

        verified_results = await asyncio.gather(
            *(
                result_with_torrent_metadata_title(
                    result,
                    settings,
                    metadata_title_func=metadata_title_func,
                )
                for result in batch
            )
        )
        for original_score, verified_result in zip(original_scores, verified_results):
            if best_score is not None and original_score is not None and best_score >= original_score:
                return best_result
            if identity_context is not None:
                identity_validation = validate_imdb_results([verified_result], **identity_context)
                if not identity_validation.verified_results:
                    logger.info(
                        "Skipping torrent metadata title that failed IMDb identity verification: %s",
                        verified_result.title,
                    )
                    continue
                verified_result = identity_validation.verified_results[0]
            verified_score = calculate_score(
                verified_result,
                media_type=media_type,
                prefer_premium=prefer_premium,
                requested_resolution=requested_resolution,
                preferences=preferences_func(settings),
            )
            if verified_score is not None and (best_score is None or verified_score > best_score):
                best_score = verified_score
                best_result = verified_result

    if identity_context is not None:
        return best_result
    return best_result or ranked_results[0]


def _existing_download_matches_quality(
    download: TorrentStatus,
    *,
    media_type: MediaType,
    prefer_premium: bool,
    requested_resolution: str | None,
    preferences: QualityPreferences,
) -> bool:
    parsed = parse_quality(download.name)
    if requested_resolution:
        return parsed.resolution == requested_resolution
    if prefer_premium:
        return parsed.is_premium
    return (
        parsed.resolution == preferences.resolution
        and parsed.source == preferences.source
        and parsed.codec == preferences.codec
    )


def title_match_key(title: str) -> str:
    import re

    return re.sub(r"[^a-z0-9]+", "", title.casefold())


async def find_existing_download_for_results(
    results: list[SearchResult],
    settings: Settings,
    *,
    media_type: MediaType,
    prefer_premium: bool,
    requested_resolution: str | None,
    manual_result_limit_func: Callable[[Settings], int] | None = None,
    preferences_func: Callable[[Settings], QualityPreferences] | None = None,
    list_downloads_func: Callable[[Settings], Awaitable[list[TorrentStatus]]] | None = None,
) -> TorrentStatus | None:
    manual_result_limit_func = manual_result_limit_func or manual_result_limit
    preferences_func = preferences_func or preferences
    list_downloads_func = list_downloads_func or list_downloads_from_qbittorrent
    result_limit = manual_result_limit_func(settings)
    title_keys = {title_match_key(clean_display_title(result.title)) for result in results[:result_limit]}
    title_keys.discard("")
    if not title_keys:
        return None
    try:
        downloads = await list_downloads_func(settings)
    except (AttributeError, UpstreamServiceError):
        logger.warning("Could not check existing qBittorrent downloads before auto-selection")
        return None

    current_preferences = preferences_func(settings)
    for download in downloads:
        if not _existing_download_matches_quality(
            download,
            media_type=media_type,
            prefer_premium=prefer_premium,
            requested_resolution=requested_resolution,
            preferences=current_preferences,
        ):
            continue
        if title_match_key(clean_display_title(download.name)) in title_keys:
            return download
    return None


__all__ = [
    "MANUAL_AVAILABILITY_BATCH_SIZE",
    "MANUAL_AVAILABILITY_SCAN_MULTIPLIER",
    "METADATA_VERIFICATION_BATCH_SIZE",
    "METADATA_VERIFICATION_LIMIT",
    "available_manual_results",
    "find_existing_download_for_results",
    "get_torrent_metadata_title",
    "is_download_source_available",
    "rank_results",
    "result_rank_score",
    "result_with_torrent_metadata_title",
    "select_best_result",
    "select_best_verified_result",
    "title_match_key",
]
