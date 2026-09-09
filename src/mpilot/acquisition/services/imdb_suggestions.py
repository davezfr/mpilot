from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import quote

import httpx

from mpilot.acquisition.config import Settings
from mpilot.acquisition.domain.quality import normalize_user_message
from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.http import http_client
from mpilot.acquisition.services.telemetry import upstream_call


logger = logging.getLogger("mpilot.acquisition.imdb_suggestions")

IMDB_SUGGESTION_URL = "https://v2.sg.media-imdb.com/suggestion/x/{query}.json"
_IMDB_ID_RE = re.compile(r"^tt\d{6,12}$")
_TRAILING_YEAR_RE = re.compile(r"[\s(\[]*\b((?:19|20)\d{2})\b[\s)\]]*$")
_MOVIE_QIDS = {"movie", "tvmovie", "video"}
_TV_QIDS = {"tvseries", "tvminiseries"}
_COMMON_CONTRACTIONS = (
    (re.compile(r"\bwe\s+are\b", re.IGNORECASE), "we're"),
    (re.compile(r"\byou\s+are\b", re.IGNORECASE), "you're"),
    (re.compile(r"\bthey\s+are\b", re.IGNORECASE), "they're"),
    (re.compile(r"\bi\s+am\b", re.IGNORECASE), "i'm"),
    (re.compile(r"\bit\s+is\b", re.IGNORECASE), "it's"),
    (re.compile(r"\bthat\s+is\b", re.IGNORECASE), "that's"),
    (re.compile(r"\bthere\s+is\b", re.IGNORECASE), "there's"),
    (re.compile(r"\bwhat\s+is\b", re.IGNORECASE), "what's"),
    (re.compile(r"\bwho\s+is\b", re.IGNORECASE), "who's"),
)


async def search_imdb_title_candidates(
    title: str,
    settings: Settings,
    *,
    year: int | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Return exact IMDb title candidates from IMDb's public suggestion feed.

    Plex pages already provide a concrete public title and release year. This
    resolver keeps that year as a hard identity constraint instead of allowing
    a fuzzy title fallback to silently return an older work with the same name.
    """

    cleaned_title = " ".join(title.split()).strip()
    if not cleaned_title or limit <= 0:
        return []

    url = IMDB_SUGGESTION_URL.format(query=quote(cleaned_title, safe=""))
    headers = {
        "Accept": "application/json",
        "User-Agent": "MPilot/0.1 (IMDb title confirmation resolver)",
    }
    try:
        async with http_client(timeout=settings.request_timeout_seconds, headers=headers) as client:
            with upstream_call("metadata", "imdb", "title_suggestion"):
                response = await client.get(url)
                response.raise_for_status()
                payload = response.json()
    except httpx.HTTPStatusError as exc:
        logger.warning("IMDb suggestion request failed with HTTP %s", exc.response.status_code)
        raise UpstreamServiceError(
            f"IMDb title lookup failed with HTTP {exc.response.status_code}"
        ) from exc
    except httpx.RequestError as exc:
        logger.warning("IMDb suggestion request failed: %s", exc.__class__.__name__)
        raise UpstreamServiceError("IMDb title lookup is unreachable") from exc
    except ValueError as exc:
        raise UpstreamServiceError("IMDb title lookup returned invalid JSON") from exc

    return _parse_imdb_suggestions(payload, title=cleaned_title, year=year, limit=limit)


async def search_imdb_keyword_candidates(
    query: str,
    settings: Settings,
    *,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Resolve a keyword through exact IMDb titles and conservative aliases.

    Ordinary keyword searches reach this only after Wikidata returned no
    candidates. Each IMDb response is still exact-matched against the attempted
    title, and the caller still requires user confirmation before release
    search. Common expanded contractions are retried so natural input such as
    ``We are the Millers`` can resolve to ``We're the Millers``.
    """

    if limit <= 0:
        return []

    attempts = _keyword_title_attempts(query)
    for title, year in attempts:
        candidates = await search_imdb_title_candidates(
            title,
            settings,
            year=year,
            limit=limit,
        )
        if candidates:
            return candidates
    return []


def _parse_imdb_suggestions(
    payload: Any,
    *,
    title: str,
    year: int | None,
    limit: int,
) -> list[dict[str, Any]]:
    rows = payload.get("d") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []

    expected_title = _title_match_key(title)
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        imdb_id = row.get("id")
        candidate_title = row.get("l")
        candidate_year = _parse_year(row.get("y"))
        media_type = _media_type(row.get("qid"))
        if (
            not isinstance(imdb_id, str)
            or not _IMDB_ID_RE.fullmatch(imdb_id)
            or not isinstance(candidate_title, str)
            or _title_match_key(candidate_title) != expected_title
            or media_type is None
            or (year is not None and candidate_year != year)
            or imdb_id in seen
        ):
            continue
        seen.add(imdb_id)
        candidates.append(
            {
                "title": " ".join(candidate_title.split()),
                "year": candidate_year,
                "imdb_id": imdb_id,
                "wikidata_qid": None,
                "media_type": media_type,
            }
        )
        if len(candidates) >= limit:
            break
    return candidates


def _title_match_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", title.casefold())


def _keyword_title_attempts(query: str) -> list[tuple[str, int | None]]:
    cleaned = normalize_user_message(query).strip()
    if not cleaned:
        return []

    attempts: list[tuple[str, int | None]] = []
    _append_keyword_attempts(attempts, cleaned, year=None)

    match = _TRAILING_YEAR_RE.search(cleaned)
    if match:
        without_year = cleaned[: match.start()].rstrip(" ([")
        if without_year:
            _append_keyword_attempts(attempts, without_year, year=int(match.group(1)))
    return attempts


def _append_keyword_attempts(
    attempts: list[tuple[str, int | None]],
    title: str,
    *,
    year: int | None,
) -> None:
    candidate = " ".join(title.split()).strip()
    if candidate and (candidate, year) not in attempts:
        attempts.append((candidate, year))

    contracted = candidate
    for pattern, replacement in _COMMON_CONTRACTIONS:
        contracted = pattern.sub(replacement, contracted)
    if contracted and (contracted, year) not in attempts:
        attempts.append((contracted, year))


def _parse_year(value: Any) -> int | None:
    try:
        year = int(value)
    except (TypeError, ValueError):
        return None
    return year if 1800 <= year <= 2200 else None


def _media_type(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.casefold()
    if normalized in _MOVIE_QIDS:
        return "movie"
    if normalized in _TV_QIDS:
        return "tv"
    return None
