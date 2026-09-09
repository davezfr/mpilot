from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from mpilot.acquisition.models import SearchResult


TvContentScope = Literal["season_pack", "episode"]

_SEASON_TOKEN_RE = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,2})(?=e\d|[^a-z0-9]|$)")
_NAMED_SEASON_RE = re.compile(
    r"(?i)\b(?:season|saison|temporada|staffel)[ ._-]*(\d{1,2})\b"
)
_X_EPISODE_RE = re.compile(r"(?i)(?<!\d)(\d{1,2})x(\d{1,3})(?!\d)")
_SEASON_EPISODE_RE = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,2})[ ._-]*e(\d{1,3})")
_EPISODE_RANGE_RE = re.compile(
    r"(?i)(?<![a-z0-9])s(\d{1,2})[ ._-]*e(\d{1,3})[ ._-]*(?:-|to)[ ._-]*e?(\d{1,3})"
)
_NAMED_EPISODE_RE = re.compile(
    r"(?i)\b(?:season|saison|temporada|staffel)[ ._-]*(\d{1,2})"
    r"[ ._-]*(?:episode|ep)[ ._-]*(\d{1,3})\b"
)


@dataclass(frozen=True)
class TvReleaseMatch:
    scope: TvContentScope
    season: int
    episodes: tuple[int, ...] = ()


def classify_tv_release(title: str, *, season: int) -> TvReleaseMatch | None:
    """Classify one release only when it belongs to exactly the selected season."""
    seasons = _season_numbers(title)
    if seasons != {season}:
        return None

    episodes = _episode_numbers(title, season=season)
    if not episodes:
        return TvReleaseMatch(scope="season_pack", season=season)
    return TvReleaseMatch(scope="episode", season=season, episodes=tuple(sorted(episodes)))


def validate_tv_season_pack_results(
    results: list[SearchResult],
    *,
    season: int,
) -> list[SearchResult]:
    validated: list[SearchResult] = []
    for result in results:
        match = classify_tv_release(result.title, season=season)
        if match is None or match.scope != "season_pack":
            continue
        validated.append(
            result.model_copy(
                update={
                    "content_scope": "season_pack",
                    "season": season,
                    "episodes": None,
                    "verification_reason": _scope_reason(result.verification_reason, "tv_season_pack"),
                }
            )
        )
    return validated


def validate_tv_episode_results(
    results: list[SearchResult],
    *,
    season: int,
    episode: int,
) -> list[SearchResult]:
    validated: list[SearchResult] = []
    for result in results:
        match = classify_tv_release(result.title, season=season)
        if match is None or match.scope != "episode" or episode not in match.episodes:
            continue
        validated.append(
            result.model_copy(
                update={
                    "content_scope": "episode",
                    "season": season,
                    "episodes": list(match.episodes),
                    "verification_reason": _scope_reason(result.verification_reason, "tv_episode"),
                }
            )
        )
    return validated


def actual_title_matches_tv_result(title: str, expected: SearchResult) -> bool:
    if expected.season is None or expected.content_scope not in {"season_pack", "episode"}:
        return False
    actual = classify_tv_release(title, season=expected.season)
    if actual is None or actual.scope != expected.content_scope:
        return False
    if expected.content_scope == "episode":
        expected_episodes = set(expected.episodes or [])
        return bool(expected_episodes) and expected_episodes.issubset(actual.episodes)
    return True


def _season_numbers(title: str) -> set[int]:
    seasons = {int(match.group(1)) for match in _SEASON_TOKEN_RE.finditer(title)}
    seasons.update(int(match.group(1)) for match in _NAMED_SEASON_RE.finditer(title))
    seasons.update(int(match.group(1)) for match in _X_EPISODE_RE.finditer(title))
    for match in re.finditer(r"(?i)(?<![a-z0-9])(?:s|(?:season|saison|temporada|staffel)[ ._-]*)(\d{1,2})[ ._]*(?:-|to)[ ._]*s?(\d{1,2})(?!\d)", title):
        start, end = int(match.group(1)), int(match.group(2))
        seasons.update(range(min(start, end), max(start, end) + 1))
    return seasons


def _episode_numbers(title: str, *, season: int) -> set[int]:
    episodes = {
        int(match.group(2))
        for match in _SEASON_EPISODE_RE.finditer(title)
        if int(match.group(1)) == season
    }
    episodes.update(
        int(match.group(2))
        for match in _X_EPISODE_RE.finditer(title)
        if int(match.group(1)) == season
    )
    episodes.update(
        int(match.group(2))
        for match in _NAMED_EPISODE_RE.finditer(title)
        if int(match.group(1)) == season
    )
    for pattern in (_EPISODE_RANGE_RE,):
        for match in pattern.finditer(title):
            if int(match.group(1)) != season:
                continue
            start = int(match.group(2))
            end = int(match.group(3))
            if start <= end and end - start <= 50:
                episodes.update(range(start, end + 1))
            else:
                episodes.update({start, end})
    for match in re.finditer(r"(?i)(?<![a-z0-9])s(\d{1,2})((?:[ ._]*e\d{1,3})+)", title):
        if int(match.group(1)) == season:
            episodes.update(int(value) for value in re.findall(r"(?i)e(\d{1,3})", match.group(2)))
    for match in re.finditer(r"(?i)(?<!\d)(\d{1,2})x(\d{1,3})((?:(?:x|-x?)(?:\d{1,3}))+)", title):
        if int(match.group(1)) != season:
            continue
        previous = int(match.group(2))
        for token in re.finditer(r"(x|-x?)(\d{1,3})", match.group(3)):
            current = int(token.group(2))
            if token.group(1).startswith("-") and previous <= current and current - previous <= 50:
                episodes.update(range(previous, current + 1))
            else:
                episodes.add(current)
            previous = current
    return {episode for episode in episodes if 1 <= episode <= 999}


def _scope_reason(reason: str | None, suffix: str) -> str:
    return f"{reason}_{suffix}" if reason else suffix
