"""Shared response, choice-card, and snapshot helpers for acquisition APIs.

Keeping rendering and snapshot serialization here gives the movie, TV-season,
and complementary-search facades one response contract without making those
facades import one another's private helpers.
"""

from __future__ import annotations

import re

from mpilot.acquisition.config import Settings
from mpilot.acquisition.domain.choice_table import (
    format_title_candidate_label,
    render_choice_rich_html,
    render_choice_table,
    render_title_choice_rich_html,
    render_title_choice_table,
    render_unverified_choice_rich_html,
    render_unverified_choice_table,
)
from mpilot.acquisition.domain.quality import (
    DEFAULT_QUALITY_PREFERENCES,
    MediaType,
    QualityPreferences,
    format_choice_label,
    format_quality,
    parse_quality,
)
from mpilot.acquisition.models import (
    ChoiceButton,
    ChoiceRichMessage,
    ChoiceUiHints,
    HandleResponse,
    ManualSearchResult,
    MovieCandidate,
    SearchRequest,
    SearchResult,
)
from mpilot.acquisition.services.query_snapshots import QuerySnapshotStore
from mpilot.api.options import (
    DEFAULT_MANUAL_RESULT_LIMIT,
    MAX_MANUAL_RESULT_LIMIT,
    manual_result_limit,
    preferences,
)
from mpilot.api.result_selection import rank_results


MANUAL_RESULT_LIMIT = DEFAULT_MANUAL_RESULT_LIMIT
DEFAULT_CHOICE_STYLE = "hermes-default"
CHOICE_STYLES = {"hermes-default", "telegram-rich"}
MANUAL_RESULTS_MESSAGE = "Here are the top results, please reply with the number:"
AUTO_FALLBACK_MESSAGE = "No suitable auto-download found. Here are the top results, please reply with the number:"
COMPLEMENTARY_TRIGGER_MESSAGE = (
    "The IMDb ID search returned no identity-verified results. "
    "A complementary title-and-year search will now be attempted."
)
DEFAULT_SEARCH_CATEGORIES = [2040, 5040]
FULL_MOVIE_TV_CATEGORIES = [2000, 5000]
CHOOSE_TITLE_MESSAGE = "I found a few possible matches. Reply with the number of the title you mean:"
CONFIRM_TV_IDENTITY_MESSAGE = "Please confirm this is the TV series you want."
CHOOSE_TV_SEASON_MESSAGE = (
    "Choose a season to search, or enter an episode code such as S01E03 to search one episode. "
    "IMDb's latest listed season may still be airing or may only be announced."
)
FULL_CATEGORY_KEYWORDS = ("4K", "2160p", "UHD", "REMUX")
_TRAILING_TITLE_YEAR_RE = re.compile(r"[\s(\[]*\b((?:19|20)\d{2})\b[\s)\]]*$")


def choice_style(settings: Settings) -> str:
    style = str(getattr(settings, "choice_style", DEFAULT_CHOICE_STYLE) or DEFAULT_CHOICE_STYLE).strip().lower()
    return style if style in CHOICE_STYLES else DEFAULT_CHOICE_STYLE


def to_manual_results(
    results: list[SearchResult],
    *,
    start_index: int = 1,
    limit: int = MANUAL_RESULT_LIMIT,
    compact_labels: bool = False,
) -> list[ManualSearchResult]:
    pool = dedupe_same_release(results) if compact_labels else results
    return [
        ManualSearchResult(
            index=index,
            title=result.title,
            quality=format_quality(parse_quality(result.title)),
            seeders=result.seeders,
            size=result.size,
            download_link=result.download_link,
            indexer=result.indexer,
            label=(format_choice_label(parse_quality(result.title)) if compact_labels else result.title),
            content_scope=result.content_scope,
            season=result.season,
            episodes=result.episodes,
        )
        for index, result in enumerate(pool[:limit], start=start_index)
    ]


def dedupe_same_release(results: list[SearchResult]) -> list[SearchResult]:
    """Keep the most-seeded copy of each compact choice label and size."""
    seen: set[tuple[str, int | None]] = set()
    deduped: list[SearchResult] = []
    for result in results:
        key = manual_release_key(result)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(result)
    return deduped


def manual_release_key(result: SearchResult) -> tuple[str, int | None]:
    return format_choice_label(parse_quality(result.title)), result.size


def auto_download_message(
    display_title: str,
    seeders: int | None,
    *,
    already_downloading: bool = False,
) -> str:
    action = "is already in the system" if already_downloading else "is now downloading"
    if seeders is None or seeders < 0:
        return f"{display_title} {action}. You can ask for a status update any time."
    return (
        f"{display_title} {action} with {seeders} {pluralize_seeder(seeders)}. "
        "You can ask for a status update any time."
    )


def download_message_params(display_title: str, seeders: int | None) -> dict[str, str]:
    params = {"title": display_title}
    if seeders is not None and seeders >= 0:
        params["seeders"] = str(seeders)
    return params


def first_known_seeders(results: list[SearchResult]) -> int | None:
    for result in results:
        if result.seeders is not None and result.seeders >= 0:
            return result.seeders
    return None


def pluralize_seeder(seeders: int) -> str:
    return "seeder" if seeders == 1 else "seeders"


def get_categories(user_message: str, *, media_type: MediaType | None = None) -> list[int]:
    normalized_message = user_message.casefold()
    categories = FULL_MOVIE_TV_CATEGORIES if any(
        keyword.casefold() in normalized_message for keyword in FULL_CATEGORY_KEYWORDS
    ) else DEFAULT_SEARCH_CATEGORIES
    if media_type == "movie":
        return [category for category in categories if category // 1000 == 2]
    if media_type == "tv":
        return [category for category in categories if category // 1000 == 5]
    return list(categories)


def needs_imdb_response(
    *,
    query_id: str,
    store: QuerySnapshotStore,
    user_message: str,
    settings: Settings,
    message: str,
    message_key: str,
    snapshot_status: str,
    requester_id: str | None,
) -> HandleResponse:
    base_request = SearchRequest(query=user_message, categories=get_categories(user_message))
    store.create(
        query_id=query_id,
        request=snapshot_request_payload(
            user_message=user_message,
            search_request=base_request,
            settings=settings,
            requester_id=requester_id,
        ),
        status=snapshot_status,
        reason=snapshot_status,
        results=[],
    )
    return HandleResponse(
        status="not_found",
        action="needs_imdb",
        message=message,
        message_key=message_key,
        query_id=query_id,
        snapshot_status=snapshot_status,
        results=[],
    )


def choose_title_response(
    candidates: list[dict],
    *,
    query_id: str,
    store: QuerySnapshotStore,
    user_message: str,
    settings: Settings,
    requester_id: str | None,
    search_query: str | None = None,
) -> HandleResponse:
    base_request = SearchRequest(query=search_query or user_message, categories=get_categories(user_message))
    movie_candidates = to_movie_candidates(candidates)
    rendered_choices_table = render_title_choice_table(movie_candidates) if movie_candidates else None
    current_choice_style = choice_style(settings)
    choices_table, choice_display = choice_rendering_fields(
        CHOOSE_TITLE_MESSAGE,
        rendered_choices_table,
        current_choice_style,
    )
    store.create(
        query_id=query_id,
        request=snapshot_request_payload(
            user_message=user_message,
            search_request=base_request,
            settings=settings,
            requester_id=requester_id,
        ),
        status="title_candidates",
        reason="title_candidates_ready",
        results=[],
    )
    return HandleResponse(
        status="success",
        action="choose_title",
        message=CHOOSE_TITLE_MESSAGE,
        message_key="title_choice_required",
        choices_table=choices_table,
        choice_display=choice_display,
        choice_buttons=candidate_choice_buttons(movie_candidates) if movie_candidates else None,
        ui_hints=choice_ui_hints(current_choice_style) if movie_candidates else None,
        choice_rich_message=(title_choice_rich_message(CHOOSE_TITLE_MESSAGE, movie_candidates) if movie_candidates else None),
        query_id=query_id,
        snapshot_status="title_candidates",
        candidates=movie_candidates,
    )


def to_movie_candidates(candidates: list[dict]) -> list[MovieCandidate]:
    return [
        MovieCandidate(
            index=index,
            title=candidate["title"],
            year=candidate.get("year"),
            imdb_id=candidate["imdb_id"],
            media_type=candidate["media_type"],
            label=format_title_candidate_label(
                title=candidate["title"],
                year=candidate.get("year"),
                media_type=candidate["media_type"],
            ),
        )
        for index, candidate in enumerate(candidates, start=1)
    ]


def manual_results_response(
    results: list[SearchResult],
    *,
    status: str,
    message: str,
    message_key: str,
    media_type: MediaType,
    prefer_premium: bool,
    requested_resolution: str | None = None,
    query_id: str | None = None,
    snapshot_status: str | None = None,
    snapshot_version: int | None = 1,
    preferences: QualityPreferences = DEFAULT_QUALITY_PREFERENCES,
    compact_labels: bool = False,
    manual_result_limit: int = DEFAULT_MANUAL_RESULT_LIMIT,
    choice_style: str = DEFAULT_CHOICE_STYLE,
    imdb_id: str | None = None,
    search_strategy: str | None = None,
    query_used: str | None = None,
    results_verified_by_imdb_id: bool | None = None,
    message_params: dict[str, str] | None = None,
    preserve_order: bool = False,
    content_scope: str | None = None,
    season: int | None = None,
    episodes: list[int] | None = None,
    show_full_titles: bool = False,
    media_title: str | None = None,
    media_year: int | None = None,
    rank_func: object | None = None,
) -> HandleResponse:
    ranked_results = results
    if not preserve_order:
        if rank_func is None:
            rank_func = rank_results
        ranked_results = rank_func(
            results,
            media_type=media_type,
            prefer_premium=prefer_premium,
            requested_resolution=requested_resolution,
            require_min_seeders=False,
            preferences=preferences,
        )
    manual_results = to_manual_results(
        ranked_results,
        compact_labels=compact_labels,
        limit=manual_result_limit,
    )
    rendered_choices_table = None
    if manual_results:
        rendered_choices_table = (
            render_unverified_choice_table(manual_results)
            if show_full_titles or results_verified_by_imdb_id is not True
            else render_choice_table(manual_results)
        )
    choices_table, choice_display = choice_rendering_fields(message, rendered_choices_table, choice_style)
    return HandleResponse(
        status=status,
        action="show_results",
        message=message,
        message_key=message_key,
        message_params=message_params or {},
        choices_table=choices_table,
        choice_display=choice_display,
        choice_buttons=(choice_buttons(manual_results, query_id=query_id, snapshot_version=snapshot_version) if manual_results else None),
        ui_hints=choice_ui_hints(choice_style) if manual_results else None,
        choice_rich_message=(
            choice_rich_message_fn(
                message,
                manual_results,
                results_verified_by_imdb_id=results_verified_by_imdb_id,
                show_full_titles=show_full_titles,
            )
            if manual_results
            else None
        ),
        query_id=query_id,
        snapshot_status=snapshot_status,
        snapshot_version=snapshot_version,
        imdb_id=imdb_id,
        media_type=media_type,
        media_title=media_title,
        media_year=media_year,
        search_strategy=search_strategy,
        query_used=query_used,
        results_verified_by_imdb_id=results_verified_by_imdb_id,
        content_scope=content_scope,
        season=season,
        episodes=episodes,
        results=manual_results,
    )


def choice_rendering_fields(
    message: str,
    choices_table: str | None,
    current_choice_style: str,
) -> tuple[str | None, str | None]:
    if not choices_table:
        return None, None
    normalized = current_choice_style if current_choice_style in CHOICE_STYLES else DEFAULT_CHOICE_STYLE
    if normalized == "telegram-rich":
        return None, choice_plain_display(message, choices_table)
    return choices_table, choice_markdown_display(message, choices_table)


def choice_plain_display(message: str, choices_table: str) -> str:
    return f"{message}\n\n{choices_table}"


def choice_markdown_display(message: str, choices_table: str) -> str:
    return f"{message}\n\n```text\n{choices_table}\n```"


def choice_buttons(
    results: list[ManualSearchResult],
    *,
    query_id: str | None = None,
    snapshot_version: int | None = None,
) -> list[ChoiceButton]:
    return [
        ChoiceButton(
            index=result.index,
            text=str(result.index),
            value=str(result.index),
            query_id=query_id,
            snapshot_version=snapshot_version,
        )
        for result in results
    ]


def candidate_choice_buttons(candidates: list[MovieCandidate]) -> list[ChoiceButton]:
    return [ChoiceButton(index=candidate.index, text=str(candidate.index), value=str(candidate.index)) for candidate in candidates]


def choice_rich_message_fn(
    message: str,
    results: list[ManualSearchResult],
    *,
    results_verified_by_imdb_id: bool | None,
    show_full_titles: bool = False,
) -> ChoiceRichMessage:
    html = (
        render_unverified_choice_rich_html(message, results)
        if show_full_titles or results_verified_by_imdb_id is not True
        else render_choice_rich_html(message, results)
    )
    return ChoiceRichMessage(format="telegram-html", html=html, skip_entity_detection=True)


def title_choice_rich_message(message: str, candidates: list[MovieCandidate]) -> ChoiceRichMessage:
    return ChoiceRichMessage(
        format="telegram-html",
        html=render_title_choice_rich_html(message, candidates),
        skip_entity_detection=True,
    )


def choice_ui_hints(current_choice_style: str) -> ChoiceUiHints:
    normalized = current_choice_style if current_choice_style in CHOICE_STYLES else DEFAULT_CHOICE_STYLE
    return ChoiceUiHints(
        choice_style=normalized,
        recommended_button_layout="inline-row" if normalized == "telegram-rich" else "vertical",
        closed_choice=True,
    )


def snapshot_request_payload(
    *,
    user_message: str,
    search_request: SearchRequest,
    settings: Settings,
    requester_id: str | None,
    imdb_id: str | None = None,
    media_type: MediaType | None = None,
    canonical_title: str | None = None,
    canonical_year: int | None = None,
    title_aliases: list[str] | None = None,
) -> dict:
    del settings
    return {
        "input": user_message,
        "requester_id": requester_id,
        "identifier": search_request.identifier,
        "query": search_request.query,
        "categories": search_request.categories,
        "imdb_id": imdb_id,
        "media_type": media_type,
        "canonical_title": canonical_title,
        "canonical_year": canonical_year,
        "title_aliases": list(title_aliases or []),
    }


def optional_metadata_string(metadata: dict | None, key: str) -> str | None:
    value = metadata.get(key) if isinstance(metadata, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def optional_metadata_year(metadata: dict | None) -> int | None:
    value = metadata.get("year") if isinstance(metadata, dict) else None
    try:
        year = int(value)
    except (TypeError, ValueError):
        return None
    return year if 1800 <= year <= 2200 else None


def metadata_title_aliases(metadata: dict | None) -> list[str]:
    values = metadata.get("title_aliases") if isinstance(metadata, dict) else None
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(value.strip() for value in values if isinstance(value, str) and value.strip()))


def query_snapshot_dir(settings: Settings) -> str:
    return getattr(settings, "query_snapshot_dir", "data/query-snapshots")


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
    "FULL_MOVIE_TV_CATEGORIES",
    "MANUAL_RESULTS_MESSAGE",
    "MAX_MANUAL_RESULT_LIMIT",
    "choice_buttons",
    "choice_rich_message_fn",
    "choice_rendering_fields",
    "choice_style",
    "choice_ui_hints",
    "choose_title_response",
    "dedupe_same_release",
    "download_message_params",
    "first_known_seeders",
    "get_categories",
    "manual_release_key",
    "manual_result_limit",
    "manual_results_response",
    "metadata_title_aliases",
    "needs_imdb_response",
    "optional_metadata_string",
    "optional_metadata_year",
    "preferences",
    "pluralize_seeder",
    "query_snapshot_dir",
    "snapshot_request_payload",
    "title_choice_rich_message",
    "to_manual_results",
    "to_movie_candidates",
]
