"""Read-only IMDb evidence used by movie theme review.

This module deliberately returns source material only.  Whether a theme is
primary, incidental, or absent belongs to the caller's review/classification
step and cannot be inferred safely from IMDb keywords alone.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from mpilot.acquisition.config import Settings
from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.http import http_client
from mpilot.acquisition.services.telemetry import upstream_call


logger = logging.getLogger("mpilot.acquisition.movie_theme_metadata")

IMDB_GRAPHQL_URL = "https://api.graphql.imdb.com/"
_IMDB_ID_RE = re.compile(r"^tt\d{6,12}$")
_MAX_RESPONSE_BYTES = 256_000
_MAX_PLOTS = 3
_MAX_PLOT_CHARS = 4_000
_MAX_TOTAL_PLOT_CHARS = 8_000
_MAX_GENRES = 20
_MAX_KEYWORDS = 50
_MAX_SPOKEN_LANGUAGES = 50
_MAX_LABEL_CHARS = 160
_MAX_REQUEST_TIMEOUT_SECONDS = 15.0
_LANGUAGE_CODE_RE = re.compile(r"^[a-z]{2,3}$")
_NON_LANGUAGE_CODES = {"mis", "mul", "und", "zxx"}
_MOVIE_TITLE_TYPES = {"movie", "tvmovie", "video"}
_TV_TITLE_TYPES = {"tvseries", "tvminiseries"}

_MOVIE_THEME_QUERY = """
query MPilotMovieThemeMetadata($id: ID!) {
  title(id: $id) {
    id
    titleText {
      text
    }
    releaseYear {
      year
    }
    titleType {
      id
      text
    }
    spokenLanguages {
      spokenLanguages {
        id
        text
      }
    }
    plots(first: 3) {
      edges {
        node {
          plotText {
            plainText
          }
        }
      }
    }
    genres {
      genres {
        id
        text
      }
    }
    keywords(first: 50) {
      edges {
        node {
          text
        }
      }
    }
  }
}
""".strip()


async def fetch_movie_theme_metadata(
    imdb_id: str,
    settings: Settings,
) -> dict[str, Any]:
    """Fetch bounded evidence for an exact IMDb title.

    ``not_found`` means that the requested identity is invalid, missing, or was
    not returned exactly by IMDb. ``unavailable`` means IMDb returned the exact
    identity but no synopsis evidence. Transport, HTTP, invalid-response, and
    GraphQL failures raise :class:`UpstreamServiceError`, keeping missing,
    unavailable evidence, and upstream failure distinct.
    """

    normalized = imdb_id.strip().lower()
    if not _IMDB_ID_RE.fullmatch(normalized):
        return _empty_result("not_found", imdb_id=None)

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": "https://www.imdb.com",
        "Referer": f"https://www.imdb.com/title/{normalized}/",
        "User-Agent": "MPilot/0.1 (IMDb movie theme evidence fetcher)",
        "X-Imdb-Client-Name": "imdb-web-next-localized",
        "X-Imdb-User-Country": "US",
        "X-Imdb-User-Language": "en-US",
    }
    try:
        async with http_client(
            timeout=_request_timeout(settings), headers=headers
        ) as client:
            with upstream_call("metadata", "imdb", "movie_theme_evidence"):
                async with client.stream(
                    "POST",
                    IMDB_GRAPHQL_URL,
                    json={"query": _MOVIE_THEME_QUERY, "variables": {"id": normalized}},
                ) as response:
                    response.raise_for_status()
                    body = await _read_bounded_response(response)
        payload = json.loads(body)
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "IMDb movie theme request failed with HTTP %s", exc.response.status_code
        )
        raise UpstreamServiceError(
            f"IMDb movie theme lookup failed with HTTP {exc.response.status_code}"
        ) from exc
    except httpx.RequestError as exc:
        logger.warning("IMDb movie theme request failed: %s", exc.__class__.__name__)
        raise UpstreamServiceError("IMDb movie theme lookup is unreachable") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpstreamServiceError(
            "IMDb movie theme lookup returned invalid JSON"
        ) from exc

    if not isinstance(payload, dict):
        raise UpstreamServiceError(
            "IMDb movie theme lookup returned an invalid response"
        )
    if payload.get("errors"):
        raise UpstreamServiceError("IMDb movie theme lookup returned a GraphQL error")
    return _parse_movie_theme_metadata(payload, imdb_id=normalized)


async def _read_bounded_response(response: httpx.Response) -> bytes:
    declared_length = response.headers.get("content-length")
    if declared_length:
        try:
            if int(declared_length) > _MAX_RESPONSE_BYTES:
                raise UpstreamServiceError(
                    "IMDb movie theme response exceeded size limit"
                )
        except ValueError:
            pass

    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
            raise UpstreamServiceError("IMDb movie theme response exceeded size limit")
        body.extend(chunk)
    return bytes(body)


def _request_timeout(settings: Settings) -> float:
    try:
        configured = float(settings.request_timeout_seconds)
    except (AttributeError, TypeError, ValueError):
        return _MAX_REQUEST_TIMEOUT_SECONDS
    if configured <= 0:
        return 1.0
    return min(configured, _MAX_REQUEST_TIMEOUT_SECONDS)


def _parse_movie_theme_metadata(
    payload: Any,
    *,
    imdb_id: str,
) -> dict[str, Any]:
    data = payload.get("data") if isinstance(payload, dict) else None
    title = data.get("title") if isinstance(data, dict) else None
    if not isinstance(title, dict) or title.get("id") != imdb_id:
        return _empty_result("not_found", imdb_id=imdb_id)

    title_text = _nested_text(title, "titleText", "text", limit=_MAX_LABEL_CHARS)
    if not title_text:
        return _empty_result("not_found", imdb_id=imdb_id)

    release_year = title.get("releaseYear")
    year = release_year.get("year") if isinstance(release_year, dict) else None
    if not isinstance(year, int) or isinstance(year, bool) or not 1870 <= year <= 2200:
        year = None

    title_type = title.get("titleType")
    type_id = _normalize_media_type(
        _mapping_text(title_type, "id", limit=_MAX_LABEL_CHARS)
    )

    plots = _parse_plots(title.get("plots"))
    genres = _parse_genres(title.get("genres"))
    keywords = _parse_keywords(title.get("keywords"))
    spoken_languages = _parse_spoken_languages(title.get("spokenLanguages"))
    return {
        "status": "available" if plots else "unavailable",
        "imdb_id": imdb_id,
        "title": title_text,
        "year": year,
        "media_type": type_id,
        "plots": list(plots),
        "genres": list(genres),
        "keywords": list(keywords),
        "primary_language": spoken_languages[0] if spoken_languages else None,
        "spoken_languages": list(spoken_languages),
        "source_url": f"https://www.imdb.com/title/{imdb_id}/",
    }


def _empty_result(status: str, *, imdb_id: str | None) -> dict[str, Any]:
    return {
        "status": status,
        "imdb_id": imdb_id,
        "title": None,
        "year": None,
        "media_type": None,
        "plots": [],
        "genres": [],
        "keywords": [],
        "primary_language": None,
        "spoken_languages": [],
        "source_url": None,
    }


def _normalize_media_type(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.casefold()
    if normalized in _MOVIE_TITLE_TYPES:
        return "movie"
    if normalized in _TV_TITLE_TYPES:
        return "tv"
    return None


def _parse_plots(value: Any) -> tuple[str, ...]:
    edges = value.get("edges") if isinstance(value, dict) else None
    if not isinstance(edges, list):
        return ()

    plots: list[str] = []
    remaining = _MAX_TOTAL_PLOT_CHARS
    for edge in edges[:_MAX_PLOTS]:
        node = edge.get("node") if isinstance(edge, dict) else None
        plot_text = node.get("plotText") if isinstance(node, dict) else None
        text = _mapping_text(
            plot_text, "plainText", limit=min(_MAX_PLOT_CHARS, remaining)
        )
        if not text:
            continue
        plots.append(text)
        remaining -= len(text)
        if remaining <= 0:
            break
    return tuple(plots)


def _parse_genres(value: Any) -> tuple[str, ...]:
    rows = value.get("genres") if isinstance(value, dict) else None
    return _unique_mapping_text(rows, key="text", maximum=_MAX_GENRES)


def _parse_keywords(value: Any) -> tuple[str, ...]:
    edges = value.get("edges") if isinstance(value, dict) else None
    if not isinstance(edges, list):
        return ()
    nodes = [edge.get("node") for edge in edges if isinstance(edge, dict)]
    return _unique_mapping_text(nodes, key="text", maximum=_MAX_KEYWORDS)


def _parse_spoken_languages(value: Any) -> tuple[str, ...]:
    """Return IMDb's ordered original-release spoken-language codes.

    IMDb defines the first language as the most frequently spoken. Treat the
    whole list as unavailable when any row is malformed so a later language is
    never accidentally promoted to primary.
    """

    rows = value.get("spokenLanguages") if isinstance(value, dict) else None
    if not isinstance(rows, list) or not rows:
        return ()

    result: list[str] = []
    seen: set[str] = set()
    for row in rows[:_MAX_SPOKEN_LANGUAGES]:
        raw_code = row.get("id") if isinstance(row, dict) else None
        if not isinstance(raw_code, str):
            return ()
        code = raw_code.strip().casefold()
        if (
            not _LANGUAGE_CODE_RE.fullmatch(code)
            or code in _NON_LANGUAGE_CODES
            or code in seen
        ):
            return ()
        seen.add(code)
        result.append(code)
    return tuple(result)


def _unique_mapping_text(value: Any, *, key: str, maximum: int) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for row in value:
        text = _mapping_text(row, key, limit=_MAX_LABEL_CHARS)
        if not text or text.casefold() in seen:
            continue
        seen.add(text.casefold())
        result.append(text)
        if len(result) >= maximum:
            break
    return tuple(result)


def _nested_text(value: Any, outer: str, inner: str, *, limit: int) -> str | None:
    nested = value.get(outer) if isinstance(value, dict) else None
    return _mapping_text(nested, inner, limit=limit)


def _mapping_text(value: Any, key: str, *, limit: int) -> str | None:
    raw = value.get(key) if isinstance(value, dict) else None
    if not isinstance(raw, str):
        return None
    cleaned = " ".join(raw.split())
    if not cleaned:
        return None
    return cleaned[:limit]


__all__ = ["fetch_movie_theme_metadata"]
