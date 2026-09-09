from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

from mpilot.acquisition.domain.tv_releases import classify_tv_release


MediaType = Literal["movie", "tv"]

_INVALID_PATH_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")
_SEASON_EPISODE_RE = re.compile(r"(?i)\bS(\d{1,2})[ ._-]*E(\d{1,3})(?:[ ._-]*(?:E|-E)(\d{1,3}))?")
_X_EPISODE_RE = re.compile(r"(?i)\b(\d{1,2})x(\d{1,3})(?:[ ._-]*(?:x|-)(\d{1,3}))?")
_NAMED_EPISODE_RE = re.compile(
    r"(?i)\bSeason[ ._-]*(\d{1,2})[ ._-]*(?:Episode|Ep)[ ._-]*(\d{1,3})\b"
)
_IDENTITY_TOKEN_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_VIDEO_EXTENSIONS = {".avi", ".m2ts", ".m4v", ".mkv", ".mov", ".mp4", ".ts", ".webm"}
_SIDECAR_EXTENSIONS = {".ass", ".srt", ".ssa", ".sub", ".vtt"}


@dataclass(frozen=True)
class PlexNamingContext:
    title: str
    media_type: MediaType
    year: int | None = None
    season: int | None = None
    episodes: tuple[int, ...] = ()

    @property
    def media_name(self) -> str:
        title = sanitize_plex_name(self.title)
        return f"{title} ({self.year})" if self.year is not None else title

    @property
    def root_folder_name(self) -> str:
        if self.media_type == "tv" and self.season is not None:
            return f"Season {self.season:02d}"
        return self.media_name

    @property
    def torrent_name(self) -> str:
        if self.media_type != "tv" or self.season is None:
            return self.media_name
        if len(self.episodes) == 1:
            return f"{self.media_name} - S{self.season:02d}E{self.episodes[0]:02d}"
        return f"{self.media_name} - Season {self.season:02d}"

    def to_dict(self) -> dict[str, object]:
        return {
            "title": self.title,
            "media_type": self.media_type,
            "year": self.year,
            "season": self.season,
            "episodes": list(self.episodes),
        }

    @classmethod
    def from_dict(cls, value: object) -> PlexNamingContext | None:
        if not isinstance(value, dict):
            return None
        title = value.get("title")
        media_type = value.get("media_type")
        if not isinstance(title, str) or not title.strip() or media_type not in {"movie", "tv"}:
            return None
        year = value.get("year")
        season = value.get("season")
        episodes = value.get("episodes")
        return cls(
            title=title.strip(),
            media_type=media_type,
            year=year if isinstance(year, int) and 1800 <= year <= 2200 else None,
            season=season if isinstance(season, int) and 1 <= season <= 99 else None,
            episodes=tuple(
                item
                for item in episodes
                if isinstance(item, int) and 1 <= item <= 999
            )
            if isinstance(episodes, list)
            else (),
        )


@dataclass(frozen=True)
class TorrentContentFile:
    path: str
    size: int = 0


@dataclass(frozen=True)
class PlexRenameOperation:
    kind: Literal["file", "folder"]
    old_path: str
    new_path: str


def sanitize_plex_name(value: str) -> str:
    """Return a portable Plex title component without changing its identity."""
    cleaned = value.replace(":", " - ")
    cleaned = _INVALID_PATH_CHARS_RE.sub(" ", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" .")
    return cleaned or "Untitled"


def format_media_heading(*, title: str, year: int | None, media_type: MediaType) -> str:
    icon = "🎬" if media_type == "movie" else "📺"
    display_title = _WHITESPACE_RE.sub(" ", title).strip()
    display_name = f"{display_title} ({year})" if year is not None else display_title
    return f"{icon} {display_name}"


def build_plex_rename_plan(
    files: list[TorrentContentFile],
    context: PlexNamingContext,
) -> list[PlexRenameOperation]:
    """Build conservative qBittorrent path renames for Plex discovery.

    Shared top-level release folders are normalized. Primary videos and
    matching sidecars are renamed only when their existing names do not begin
    with a usable media identity. Existing source, codec, quality, and release
    group suffixes are preserved. Samples, extras, and unrelated files are
    deliberately left untouched.
    """
    normalized_files = [
        TorrentContentFile(path=normalized, size=max(int(item.size or 0), 0))
        for item in files
        if (normalized := _safe_torrent_path(item.path)) is not None
    ]
    if not normalized_files:
        return []

    videos = [item for item in normalized_files if _suffix(item.path) in _VIDEO_EXTENSIONS]
    if not videos:
        return []

    root = _shared_top_level_root(normalized_files)
    file_operations = (
        _movie_file_operations(normalized_files, videos, context)
        if context.media_type == "movie"
        else _tv_file_operations(normalized_files, videos, context)
    )
    operations = _dedupe_operations(file_operations)

    if root and root != context.root_folder_name:
        operations.append(
            PlexRenameOperation(
                kind="folder",
                old_path=root,
                new_path=context.root_folder_name,
            )
        )
    return operations


def _movie_file_operations(
    files: list[TorrentContentFile],
    videos: list[TorrentContentFile],
    context: PlexNamingContext,
) -> list[PlexRenameOperation]:
    primary = max(videos, key=lambda item: (item.size, item.path))
    target = _release_preserving_path(primary.path, context)
    return _video_and_sidecar_operations(files, primary.path, target)


def _tv_file_operations(
    files: list[TorrentContentFile],
    videos: list[TorrentContentFile],
    context: PlexNamingContext,
) -> list[PlexRenameOperation]:
    grouped: dict[tuple[int, tuple[int, ...]], list[TorrentContentFile]] = {}
    for video in videos:
        identity = _episode_identity(video.path, context)
        if identity is None:
            continue
        grouped.setdefault(identity, []).append(video)

    operations: list[PlexRenameOperation] = []
    for (season, episodes), matches in sorted(grouped.items()):
        primary = max(matches, key=lambda item: (item.size, item.path))
        target = _release_preserving_path(
            primary.path,
            context,
            episode_identity=(season, episodes),
        )
        operations.extend(_video_and_sidecar_operations(files, primary.path, target))
    return operations


def _video_and_sidecar_operations(
    files: list[TorrentContentFile],
    old_video_path: str,
    new_video_path: str,
) -> list[PlexRenameOperation]:
    operations = _file_operation(old_video_path, new_video_path)
    old_stem = posixpath.splitext(old_video_path)[0]
    new_stem = posixpath.splitext(new_video_path)[0]
    video_stems = [posixpath.splitext(item.path)[0] for item in files if _suffix(item.path) in _VIDEO_EXTENSIONS]
    for item in files:
        suffix = _suffix(item.path)
        if suffix not in _SIDECAR_EXTENSIONS:
            continue
        item_stem = posixpath.splitext(item.path)[0]
        if any(len(stem) > len(old_stem) and (item_stem == stem or item_stem.startswith(stem + ".")) for stem in video_stems):
            continue
        tail = item_stem[len(old_stem):] if item_stem.startswith(old_stem) else None
        if tail is None or (tail and not re.fullmatch(r"(?:\.(?:[a-zA-Z]{2,3}(?:-[a-zA-Z]{2,4})?|forced|sdh|cc|default|hi))+", tail, re.IGNORECASE)):
            continue
        operations.extend(_file_operation(item.path, f"{new_stem}{tail}{suffix}"))
    return operations


def _file_operation(old_path: str, new_path: str) -> list[PlexRenameOperation]:
    if old_path == new_path:
        return []
    return [PlexRenameOperation(kind="file", old_path=old_path, new_path=new_path)]


def _episode_identity(
    path: str,
    context: PlexNamingContext,
    *,
    allow_context_fallback: bool = True,
) -> tuple[int, tuple[int, ...]] | None:
    for pattern in (_SEASON_EPISODE_RE, _X_EPISODE_RE, _NAMED_EPISODE_RE):
        match = pattern.search(path)
        if match is None:
            continue
        season = int(match.group(1))
        if context.season is not None and season != context.season:
            return None
        parsed = classify_tv_release(path, season=season)
        if parsed is None or parsed.scope != "episode":
            return None
        return season, parsed.episodes

    if allow_context_fallback and context.season is not None and len(context.episodes) == 1:
        return context.season, context.episodes
    return None


def _release_preserving_path(
    path: str,
    context: PlexNamingContext,
    *,
    episode_identity: tuple[int, tuple[int, ...]] | None = None,
) -> str:
    parent = posixpath.dirname(path)
    suffix = _suffix(path)
    filename = posixpath.basename(path)
    stem = filename[: -len(suffix)] if suffix else filename
    title_span = _find_title_span(stem, context.title)
    identity_prefix = _identity_prefix(context, episode_identity)

    if title_span is None:
        new_stem = f"{identity_prefix} - {stem}"
    else:
        title_start, title_end = title_span
        title_has_prefix = any(character.isalnum() for character in stem[:title_start])
        identity_complete = _identity_complete(
            stem[title_end:],
            context,
            episode_identity=episode_identity,
        )
        if identity_complete:
            if not title_has_prefix:
                return path
            new_stem = stem[title_start:]
        else:
            new_stem = f"{identity_prefix}{stem[title_end:]}"

    name = f"{new_stem}{suffix}"
    return posixpath.join(parent, name) if parent else name


def _identity_prefix(
    context: PlexNamingContext,
    episode_identity: tuple[int, tuple[int, ...]] | None,
) -> str:
    if episode_identity is None:
        return context.media_name
    season, episodes = episode_identity
    episode_token = f"S{season:02d}E{episodes[0]:02d}"
    if len(episodes) > 1:
        episode_token += "".join(f"E{episode:02d}" for episode in episodes[1:])
    return f"{context.media_name} - {episode_token}"


def _identity_complete(
    tail: str,
    context: PlexNamingContext,
    *,
    episode_identity: tuple[int, tuple[int, ...]] | None,
) -> bool:
    if episode_identity is not None:
        explicit = _episode_identity(
            tail,
            context,
            allow_context_fallback=False,
        )
        return explicit == episode_identity
    if context.year is None:
        return True
    return str(context.year) in _identity_tokens(tail)


def _find_title_span(stem: str, title: str) -> tuple[int, int] | None:
    expected = _identity_tokens(title)
    if not expected:
        return None
    actual = [
        (_normalize_identity_token(match.group(0)), match.start(), match.end())
        for match in _IDENTITY_TOKEN_RE.finditer(stem)
    ]
    width = len(expected)
    for index in range(len(actual) - width + 1):
        if [token for token, _start, _end in actual[index : index + width]] != expected:
            continue
        return actual[index][1], actual[index + width - 1][2]
    return None


def _identity_tokens(value: str) -> list[str]:
    return [
        token
        for match in _IDENTITY_TOKEN_RE.finditer(value)
        if (token := _normalize_identity_token(match.group(0)))
    ]


def _normalize_identity_token(value: str) -> str:
    return _NON_ALNUM_RE.sub("", value).casefold()


def _shared_top_level_root(files: list[TorrentContentFile]) -> str | None:
    parts = [PurePosixPath(item.path).parts for item in files]
    if not parts or any(len(item) < 2 for item in parts):
        return None
    roots = {item[0] for item in parts}
    return next(iter(roots)) if len(roots) == 1 else None


def _safe_torrent_path(value: str) -> str | None:
    stripped = str(value or "").strip().replace("\\", "/")
    if not stripped or stripped.startswith("/"):
        return None
    normalized = posixpath.normpath(stripped)
    if normalized in {".", ".."} or normalized.startswith("../"):
        return None
    return normalized


def _suffix(path: str) -> str:
    return PurePosixPath(path).suffix.casefold()


def _dedupe_operations(operations: list[PlexRenameOperation]) -> list[PlexRenameOperation]:
    seen_old: set[str] = set()
    seen_new: set[str] = set()
    deduped: list[PlexRenameOperation] = []
    for operation in operations:
        if operation.old_path in seen_old or operation.new_path in seen_new:
            continue
        seen_old.add(operation.old_path)
        seen_new.add(operation.new_path)
        deduped.append(operation)
    return deduped
