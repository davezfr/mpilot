from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable

import httpx

from mpilot.acquisition.config import Settings
from mpilot.acquisition.domain.quality import extract_imdb_id, normalize_user_message, parse_quality
from mpilot.acquisition.domain.search_results import build_prowlarr_search_params, normalize_search_results
from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.http import http_client
from mpilot.acquisition.models import IndexerImdbSearchMode, ProwlarrIndexer, SearchRequest, SearchResult
from mpilot.acquisition.services.telemetry import upstream_call


logger = logging.getLogger("qbitlarr-api.prowlarr")
PROWLARR_SEARCH_MAX_ATTEMPTS = 2
_BARE_IMDB_RE = re.compile(r"^(?:imdb:)?(tt\d{6,12})$", flags=re.IGNORECASE)
_HD_PARENT_CATEGORIES = {2040: 2000, 5040: 5000}
_TV_RELEASE_MARKER_RE = re.compile(
    r"\b(?:S\d{1,2}(?:E\d{1,3})?|Season\s+\d{1,2}|Complete\s+Season)\b",
    flags=re.IGNORECASE,
)


async def search_prowlarr(
    request: SearchRequest,
    settings: Settings,
) -> list[SearchResult]:
    imdb_id = _exact_imdb_id(request)
    if imdb_id and _imdb_routing_configured(settings):
        return await _search_imdb_by_indexer_mode(request, settings, imdb_id=imdb_id)
    return await _search_prowlarr_once(request, settings)


async def _search_imdb_by_indexer_mode(
    request: SearchRequest,
    settings: Settings,
    *,
    imdb_id: str,
) -> list[SearchResult]:
    native_ids = _scoped_indexer_ids(
        getattr(settings, "prowlarr_imdb_native_indexer_ids", None),
        request.indexer_ids,
    )
    keyword_ids = _scoped_indexer_ids(
        getattr(settings, "prowlarr_imdb_keyword_indexer_ids", None),
        request.indexer_ids,
    )
    searches = []
    if keyword_ids:
        searches.append(
            (
                "keyword",
                _search_prowlarr_once(
                    request.model_copy(
                        update={
                            "identifier": None,
                            "query": imdb_id,
                            "indexer_ids": keyword_ids,
                        }
                    ),
                    settings,
                    search_type="search",
                ),
            )
        )
    if native_ids:
        searches.append(
            (
                "native",
                _search_prowlarr_once(
                    request.model_copy(
                        update={
                            "identifier": None,
                            "query": f"{{ImdbId:{imdb_id}}}",
                            "indexer_ids": native_ids,
                        }
                    ),
                    settings,
                    search_type=_native_imdb_search_type(request),
                ),
            )
        )

    if not searches:
        logger.info("No configured IMDb-capable indexers are in scope for imdb_id=%s", imdb_id)
        return []

    groups = await _gather_partial_searches(
        searches,
        scope=f"IMDb routing for {imdb_id}",
    )
    tagged_groups = [
        [result.model_copy(update={"source_search_mode": mode}) for result in group]
        for mode, group in groups
    ]
    merged = _merge_search_results(tagged_groups)
    logger.info(
        "IMDb-routed Prowlarr search returned %s usable results (keyword_ids=%s native_ids=%s)",
        len(merged),
        keyword_ids,
        native_ids,
    )
    return merged


async def _search_prowlarr_once(
    request: SearchRequest,
    settings: Settings,
    *,
    search_type: str = "search",
) -> list[SearchResult]:
    compatibility_groups = await _hd_category_compatibility_groups(request, settings)
    if compatibility_groups is not None:
        hd_ids, parent_ids = compatibility_groups
        searches: list[tuple[str, Awaitable[list[SearchResult]]]] = []
        if hd_ids:
            searches.append(
                (
                    f"native HD categories indexers={hd_ids}",
                    _search_resolution_filtered_results(
                        request.model_copy(update={"indexer_ids": hd_ids}),
                        settings,
                        search_type=search_type,
                    ),
                )
            )
        if parent_ids:
            parent_categories = list(
                dict.fromkeys(
                    _HD_PARENT_CATEGORIES[category]
                    for category in request.categories or []
                    if category in _HD_PARENT_CATEGORIES
                )
            )
            searches.append(
                (
                    f"parent categories indexers={parent_ids}",
                    _search_resolution_filtered_results(
                        request.model_copy(
                            update={"categories": parent_categories, "indexer_ids": parent_ids}
                        ),
                        settings,
                        search_type=search_type,
                    ),
                )
            )
        if searches:
            successful = await _gather_partial_searches(
                searches,
                scope="HD category compatibility routing",
            )
            return _merge_search_results([group for _label, group in successful])
        return []

    return await _search_prowlarr_request(request, settings, search_type=search_type)


async def _gather_partial_searches(
    searches: list[tuple[str, Awaitable[list[SearchResult]]]],
    *,
    scope: str,
) -> list[tuple[str, list[SearchResult]]]:
    """Keep successful independent Prowlarr branches when peers fail.

    Search routing deliberately fans out across indexer groups. One unavailable
    indexer must not discard results already returned by another group. If no
    branch completes successfully, preserve the existing upstream-error
    contract by raising the first failure.
    """

    outcomes = await asyncio.gather(
        *(search for _label, search in searches),
        return_exceptions=True,
    )
    successful: list[tuple[str, list[SearchResult]]] = []
    failures: list[UpstreamServiceError] = []
    for (label, _search), outcome in zip(searches, outcomes):
        if isinstance(outcome, asyncio.CancelledError):
            raise outcome
        if isinstance(outcome, BaseException):
            if not isinstance(outcome, UpstreamServiceError):
                raise outcome
            failures.append(outcome)
            logger.warning("%s branch %s failed: %s", scope, label, outcome)
            continue
        successful.append((label, outcome))

    if successful:
        if failures:
            logger.warning(
                "%s completed with %s successful branch(es) and %s failed branch(es)",
                scope,
                len(successful),
                len(failures),
            )
        return successful
    if failures:
        raise failures[0]
    return []


async def _search_prowlarr_request(
    request: SearchRequest,
    settings: Settings,
    *,
    search_type: str,
) -> list[SearchResult]:
    params = build_prowlarr_search_params(request, search_type=search_type)
    url = f"{settings.prowlarr_url}/api/v1/search"
    headers = {"X-Api-Key": settings.prowlarr_api_key}

    for attempt in range(1, PROWLARR_SEARCH_MAX_ATTEMPTS + 1):
        try:
            async with http_client(timeout=settings.request_timeout_seconds) as client:
                with upstream_call("indexer", "prowlarr", "search"):
                    response = await client.get(url, params=params, headers=headers)
                    response.raise_for_status()
                    payload = response.json()
                break
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            logger.warning("Prowlarr search failed with HTTP %s", status_code)
            raise UpstreamServiceError(f"Prowlarr search failed with HTTP {status_code}") from exc
        except httpx.TimeoutException as exc:
            if attempt < PROWLARR_SEARCH_MAX_ATTEMPTS:
                logger.warning("Prowlarr search timed out; retrying once")
                continue
            logger.warning("Prowlarr search request failed: %s", exc.__class__.__name__)
            raise UpstreamServiceError("Prowlarr is unreachable") from exc
        except httpx.RequestError as exc:
            logger.warning("Prowlarr search request failed: %s", exc.__class__.__name__)
            raise UpstreamServiceError("Prowlarr is unreachable") from exc
        except ValueError as exc:
            logger.warning("Prowlarr returned invalid JSON")
            raise UpstreamServiceError("Prowlarr returned invalid JSON") from exc

    if not isinstance(payload, list):
        raise UpstreamServiceError("Prowlarr returned an unexpected response shape")

    filtered_payload = _filter_payload_by_media_type(payload, request.media_type)
    results = normalize_search_results(
        filtered_payload,
        prowlarr_url=settings.prowlarr_url,
        prowlarr_download_url=settings.prowlarr_download_url,
        prowlarr_api_key=settings.prowlarr_api_key,
    )
    logger.info("Prowlarr search returned %s usable results", len(results))
    return results


def _native_imdb_search_type(request: SearchRequest) -> str:
    return "tvsearch" if request.media_type == "tv" else "movie"


def _filter_payload_by_media_type(payload: list, media_type: str | None) -> list:
    if media_type not in {"movie", "tv"}:
        return payload

    filtered = []
    for item in payload:
        if not isinstance(item, dict):
            filtered.append(item)
            continue

        category_ids = _raw_result_category_ids(item)
        has_movie_category = any(category_id // 1000 == 2 for category_id in category_ids)
        has_tv_category = any(category_id // 1000 == 5 for category_id in category_ids)
        title = str(item.get("title") or item.get("fileName") or "")

        if media_type == "movie" and (has_tv_category or _TV_RELEASE_MARKER_RE.search(title)):
            continue
        if media_type == "tv" and has_movie_category and not has_tv_category:
            continue
        filtered.append(item)

    if len(filtered) != len(payload):
        logger.info(
            "Canonical media-type filter kept %s/%s Prowlarr results for media_type=%s",
            len(filtered),
            len(payload),
            media_type,
        )
    return filtered


def _raw_result_category_ids(item: dict) -> set[int]:
    category_ids: set[int] = set()
    stack = list(item.get("categories") or [])
    while stack:
        category = stack.pop()
        if isinstance(category, dict):
            try:
                category_ids.add(int(category["id"]))
            except (KeyError, TypeError, ValueError):
                pass
            children = category.get("subCategories")
            if isinstance(children, list):
                stack.extend(children)
            continue
        try:
            category_ids.add(int(category))
        except (TypeError, ValueError):
            pass
    return category_ids


async def _search_resolution_filtered_results(
    request: SearchRequest,
    settings: Settings,
    *,
    search_type: str,
) -> list[SearchResult]:
    results = await _search_prowlarr_request(request, settings, search_type=search_type)
    required_resolution = request.result_resolution or getattr(settings, "prefer_resolution", "1080p")
    filtered = [result for result in results if parse_quality(result.title).resolution == required_resolution]
    logger.info(
        "HD resolution filter kept %s/%s %s results (indexer_ids=%s categories=%s)",
        len(filtered),
        len(results),
        required_resolution,
        request.indexer_ids,
        request.categories,
    )
    return filtered


async def _hd_category_compatibility_groups(
    request: SearchRequest,
    settings: Settings,
) -> tuple[list[int], list[int]] | None:
    requested_categories = request.categories or []
    if not requested_categories or any(category not in _HD_PARENT_CATEGORIES for category in requested_categories):
        return None

    try:
        payload = await _get_prowlarr_json(f"{settings.prowlarr_url}/api/v1/indexer", settings)
    except UpstreamServiceError:
        logger.warning("Could not inspect indexer category capabilities; using the original HD search")
        return None
    if not isinstance(payload, list):
        return None

    requested_ids = set(request.indexer_ids) if request.indexer_ids is not None else None
    hd_ids: list[int] = []
    parent_ids: list[int] = []
    enabled_ids: list[int] = []
    requested_hd = set(requested_categories)
    requested_parents = {_HD_PARENT_CATEGORIES[category] for category in requested_categories}
    for item in payload:
        if not isinstance(item, dict) or item.get("enable", item.get("enabled", True)) is False:
            continue
        try:
            indexer_id = int(item["id"])
        except (KeyError, TypeError, ValueError):
            continue
        if requested_ids is not None and indexer_id not in requested_ids:
            continue
        enabled_ids.append(indexer_id)
        supported_categories = _indexer_category_ids(item)
        if supported_categories & requested_hd:
            hd_ids.append(indexer_id)
        elif supported_categories & requested_parents:
            parent_ids.append(indexer_id)

    classified = set(hd_ids) | set(parent_ids)
    requested_order = request.indexer_ids if request.indexer_ids is not None else enabled_ids
    hd_ids.extend(indexer_id for indexer_id in requested_order if indexer_id not in classified)

    logger.info(
        "HD category routing selected native_hd_ids=%s parent_category_ids=%s",
        hd_ids,
        parent_ids,
    )
    return hd_ids, parent_ids


def _indexer_category_ids(item: dict) -> set[int]:
    capabilities = item.get("capabilities")
    if not isinstance(capabilities, dict):
        return set()
    category_ids: set[int] = set()
    stack = list(capabilities.get("categories") or [])
    while stack:
        category = stack.pop()
        if not isinstance(category, dict):
            continue
        try:
            category_ids.add(int(category["id"]))
        except (KeyError, TypeError, ValueError):
            pass
        children = category.get("subCategories")
        if isinstance(children, list):
            stack.extend(children)
    return category_ids


async def list_prowlarr_indexers(settings: Settings) -> list[ProwlarrIndexer]:
    url = f"{settings.prowlarr_url}/api/v1/indexer"
    payload = await _get_prowlarr_json(url, settings)
    if not isinstance(payload, list):
        raise UpstreamServiceError("Prowlarr returned an unexpected indexer response shape")

    indexers: list[ProwlarrIndexer] = []
    for item in payload:
        if not isinstance(item, dict) or "id" not in item:
            continue
        indexers.append(
            ProwlarrIndexer(
                id=int(item["id"]),
                name=_optional_str(item.get("name")),
                enabled=_optional_bool(item.get("enable", item.get("enabled"))),
                protocol=_optional_str(item.get("protocol")),
                supports_imdb_parameter=_supports_imdb_parameter(item),
                imdb_search_mode=_configured_imdb_search_mode(int(item["id"]), settings),
                complementary_search_enabled=int(item["id"])
                in (getattr(settings, "prowlarr_complementary_indexer_ids", None) or []),
            )
        )
    return indexers


async def check_prowlarr_health(settings: Settings) -> dict[str, str]:
    url = f"{settings.prowlarr_url}/api/v1/system/status"
    try:
        await _get_prowlarr_json(url, settings)
    except UpstreamServiceError as exc:
        return {"status": "error", "detail": str(exc)}
    return {"status": "ok"}


async def _get_prowlarr_json(url: str, settings: Settings):
    headers = {"X-Api-Key": settings.prowlarr_api_key}
    try:
        async with http_client(timeout=settings.request_timeout_seconds) as client:
            with upstream_call("indexer", "prowlarr", "metadata"):
                response = await client.get(url, headers=headers)
                response.raise_for_status()
                return response.json()
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        logger.warning("Prowlarr request failed with HTTP %s", status_code)
        raise UpstreamServiceError(f"Prowlarr request failed with HTTP {status_code}") from exc
    except httpx.RequestError as exc:
        logger.warning("Prowlarr request failed: %s", exc.__class__.__name__)
        raise UpstreamServiceError("Prowlarr is unreachable") from exc
    except ValueError as exc:
        logger.warning("Prowlarr returned invalid JSON")
        raise UpstreamServiceError("Prowlarr returned invalid JSON") from exc


def _optional_str(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_bool(value) -> bool | None:
    if value is None:
        return None
    return bool(value)


def _exact_imdb_id(request: SearchRequest) -> str | None:
    if request.identifier and request.query:
        return None
    value = request.identifier or request.query
    if not value:
        return None
    normalized = normalize_user_message(value).strip()
    match = _BARE_IMDB_RE.fullmatch(normalized)
    if match:
        return match.group(1).lower()
    imdb_id = extract_imdb_id(normalized)
    if imdb_id and "imdb.com/title/" in normalized.casefold():
        return imdb_id
    return None


def _imdb_routing_configured(settings: Settings) -> bool:
    configured = getattr(settings, "imdb_indexer_routing_configured", None)
    if configured is not None:
        return bool(configured)
    return any(
        getattr(settings, name, None) is not None
        for name in (
            "prowlarr_imdb_native_indexer_ids",
            "prowlarr_imdb_keyword_indexer_ids",
            "prowlarr_imdb_disabled_indexer_ids",
        )
    )


def _scoped_indexer_ids(configured_ids: list[int] | None, requested_ids: list[int] | None) -> list[int]:
    configured = list(dict.fromkeys(configured_ids or []))
    if requested_ids is None:
        return configured
    requested = set(requested_ids)
    return [indexer_id for indexer_id in configured if indexer_id in requested]


def _merge_search_results(groups: list[list[SearchResult]]) -> list[SearchResult]:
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


def _supports_imdb_parameter(item: dict) -> bool:
    capabilities = item.get("capabilities")
    if not isinstance(capabilities, dict):
        return False
    values = [
        *(capabilities.get("movieSearchParams") or []),
        *(capabilities.get("tvSearchParams") or []),
    ]
    return any(str(value).casefold() == "imdbid" for value in values)


def _configured_imdb_search_mode(indexer_id: int, settings: Settings) -> IndexerImdbSearchMode:
    if not _imdb_routing_configured(settings):
        return "legacy_keyword"
    if indexer_id in (getattr(settings, "prowlarr_imdb_native_indexer_ids", None) or []):
        return "native"
    if indexer_id in (getattr(settings, "prowlarr_imdb_keyword_indexer_ids", None) or []):
        return "keyword"
    if indexer_id in (getattr(settings, "prowlarr_imdb_disabled_indexer_ids", None) or []):
        return "disabled"
    return "unconfigured"
