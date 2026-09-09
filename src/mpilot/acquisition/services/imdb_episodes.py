from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from mpilot.acquisition.config import Settings
from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.http import http_client
from mpilot.acquisition.services.metadata_cache import SEASONS_CACHE_KIND, get_metadata_cache
from mpilot.acquisition.services.telemetry import upstream_call


logger = logging.getLogger("mpilot.acquisition.imdb_episodes")

IMDB_GRAPHQL_URL = "https://api.graphql.imdb.com/"
_IMDB_ID_RE = re.compile(r"^tt\d{6,12}$")
_SEASONS_QUERY = """
query MPilotTitleSeasons($id: ID!) {
  title(id: $id) {
    id
    episodes {
      seasons {
        number
      }
    }
  }
}
""".strip()


async def resolve_imdb_seasons(imdb_id: str, settings: Settings) -> list[int]:
    """Return positive season numbers currently listed by IMDb for one series.

    IMDb may already list an upcoming season, and the highest listed season may
    still be airing. Callers must therefore present these as known seasons, not
    as proof that the series or its latest season is complete.
    """

    normalized = imdb_id.strip().lower()
    if not _IMDB_ID_RE.fullmatch(normalized):
        return []

    ttl_seconds, capacity = _season_cache_options(settings)
    cache_key = f"{type(settings).__name__}:{normalized}"
    return await get_metadata_cache().get_or_load(
        SEASONS_CACHE_KIND,
        cache_key,
        lambda: _resolve_imdb_seasons_uncached(normalized, settings),
        ttl_seconds=ttl_seconds,
        capacity=capacity,
    )


async def _resolve_imdb_seasons_uncached(imdb_id: str, settings: Settings) -> list[int]:
    normalized = imdb_id

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": "https://www.imdb.com",
        "Referer": f"https://www.imdb.com/title/{normalized}/episodes/",
        "User-Agent": "MPilot/0.1 (IMDb season metadata resolver)",
        "X-Imdb-Client-Name": "imdb-web-next-localized",
        "X-Imdb-User-Country": "US",
        "X-Imdb-User-Language": "en-US",
    }
    try:
        async with http_client(timeout=settings.request_timeout_seconds, headers=headers) as client:
            with upstream_call("metadata", "imdb", "seasons"):
                response = await client.post(
                    IMDB_GRAPHQL_URL,
                    json={"query": _SEASONS_QUERY, "variables": {"id": normalized}},
                )
                response.raise_for_status()
                payload = response.json()
    except httpx.HTTPStatusError as exc:
        logger.warning("IMDb season request failed with HTTP %s", exc.response.status_code)
        raise UpstreamServiceError(
            f"IMDb season lookup failed with HTTP {exc.response.status_code}"
        ) from exc
    except httpx.RequestError as exc:
        logger.warning("IMDb season request failed: %s", exc.__class__.__name__)
        raise UpstreamServiceError("IMDb season lookup is unreachable") from exc
    except ValueError as exc:
        raise UpstreamServiceError("IMDb season lookup returned invalid JSON") from exc

    return _parse_imdb_seasons(payload, imdb_id=normalized)


def _season_cache_options(settings: Settings) -> tuple[float, int]:
    try:
        ttl_seconds = float(getattr(settings, "season_cache_ttl_seconds", 0.0))
        capacity = int(getattr(settings, "season_cache_capacity", 0))
    except (TypeError, ValueError):
        return 0.0, 0
    if ttl_seconds < 0 or capacity < 0:
        return 0.0, 0
    return ttl_seconds, capacity


def _parse_imdb_seasons(payload: Any, *, imdb_id: str) -> list[int]:
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    title = data.get("title") if isinstance(data, dict) else None
    if not isinstance(title, dict) or title.get("id") != imdb_id:
        return []
    episodes = title.get("episodes")
    rows = episodes.get("seasons") if isinstance(episodes, dict) else None
    if not isinstance(rows, list):
        return []

    seasons: set[int] = set()
    for row in rows:
        value = row.get("number") if isinstance(row, dict) else None
        try:
            season = int(value)
        except (TypeError, ValueError):
            continue
        if 1 <= season <= 99:
            seasons.add(season)
    return sorted(seasons)
