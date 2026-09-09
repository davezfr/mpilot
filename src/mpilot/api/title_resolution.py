"""Movie/TV title and external-identity resolution for the handle workflow."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from mpilot.acquisition.config import Settings
from mpilot.acquisition.domain.quality import normalize_user_message
from mpilot.acquisition.services.telemetry import search_phase
from mpilot.api.response_helpers import optional_metadata_string, optional_metadata_year


MOVIE_CANDIDATE_LIMIT = 5
_TRAILING_TITLE_YEAR_RE = re.compile(r"[\s(\[]*\b((?:19|20)\d{2})\b[\s)\]]*$")


@dataclass(frozen=True)
class TitleResolutionDependencies:
    resolve_plex_metadata: Callable[[str, Settings], Awaitable[dict[str, Any] | None]]
    resolve_external_movie_id: Callable[[str, Settings], Awaitable[dict[str, Any] | None]]
    search_imdb_title_candidates: Callable[..., Awaitable[list[dict[str, Any]]]]
    search_imdb_keyword_candidates: Callable[..., Awaitable[list[dict[str, Any]]]]
    search_movie_candidates: Callable[..., Awaitable[list[dict[str, Any]]]]


@dataclass(frozen=True)
class TitleResolution:
    title_query: str
    plex_resolution: dict[str, Any] | None
    external_resolution: dict[str, Any] | None
    candidates: list[dict[str, Any]]

    @property
    def plex_title(self) -> str | None:
        return optional_metadata_string(self.plex_resolution, "title")

    @property
    def plex_year(self) -> int | None:
        return optional_metadata_year(self.plex_resolution)


async def resolve_title_candidates(
    user_message: str,
    settings: Settings,
    *,
    dependencies: TitleResolutionDependencies,
) -> TitleResolution:
    """Resolve Plex/external links and conservative title candidates."""
    with search_phase("metadata"):
        plex_resolution = await dependencies.resolve_plex_metadata(user_message, settings)
    title_query = user_message
    plex_title = optional_metadata_string(plex_resolution, "title")
    plex_year = optional_metadata_year(plex_resolution)
    if plex_title:
        title_query = f"{plex_title} {plex_year}" if plex_year is not None else plex_title
    elif plex_resolution is not None:
        # A recognized Plex URL without usable title metadata is already a
        # resolved input shape. Keep the old short-circuit and request an IMDb
        # identity instead of issuing broader title searches.
        return TitleResolution(title_query, plex_resolution, None, [])

    with search_phase("metadata"):
        external_resolution = await dependencies.resolve_external_movie_id(user_message, settings)
    if external_resolution and external_resolution.get("imdb_id"):
        return TitleResolution(title_query, plex_resolution, external_resolution, [])
    if external_resolution:
        return TitleResolution(title_query, plex_resolution, external_resolution, [])

    if plex_title:
        with search_phase("metadata"):
            candidates = await dependencies.search_imdb_title_candidates(
                plex_title,
                settings,
                year=plex_year,
                limit=MOVIE_CANDIDATE_LIMIT,
            )
    else:
        with search_phase("metadata"):
            candidates = await dependencies.search_movie_candidates(
                title_query,
                settings,
                limit=MOVIE_CANDIDATE_LIMIT,
            )
        candidates = apply_explicit_title_year(title_query, candidates)
        if not candidates:
            with search_phase("metadata"):
                candidates = await dependencies.search_imdb_keyword_candidates(
                    title_query,
                    settings,
                    limit=MOVIE_CANDIDATE_LIMIT,
                )
    return TitleResolution(title_query, plex_resolution, external_resolution, candidates)


def apply_explicit_title_year(query: str, candidates: list[dict]) -> list[dict]:
    """Treat a trailing year as a hard constraint unless it is part of a title."""
    cleaned_query = normalize_user_message(query).strip()
    match = _TRAILING_TITLE_YEAR_RE.search(cleaned_query)
    if not match:
        return candidates

    title_without_year = cleaned_query[: match.start()].rstrip(" ([")
    if not title_without_year:
        return candidates

    query_key = re.sub(r"[^a-z0-9]+", "", cleaned_query.casefold())
    literal_title_matches = [
        candidate
        for candidate in candidates
        if re.sub(r"[^a-z0-9]+", "", str(candidate.get("title") or "").casefold()) == query_key
    ]
    if literal_title_matches:
        return literal_title_matches

    explicit_year = int(match.group(1))
    return [candidate for candidate in candidates if candidate.get("year") == explicit_year]


__all__ = [
    "MOVIE_CANDIDATE_LIMIT",
    "TitleResolution",
    "TitleResolutionDependencies",
    "apply_explicit_title_year",
    "optional_metadata_string",
    "optional_metadata_year",
    "resolve_title_candidates",
]
