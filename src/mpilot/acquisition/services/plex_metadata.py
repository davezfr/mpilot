from __future__ import annotations

import json
import logging
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import httpx

from mpilot.acquisition.config import Settings
from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.http import http_client
from mpilot.acquisition.services.telemetry import upstream_call


logger = logging.getLogger("mpilot.acquisition.plex_metadata")

_PLEX_HOSTS = {"l.plex.tv", "watch.plex.tv"}
_PLEX_URL_RE = re.compile(r"https://(?:l|watch)\.plex\.tv/[^\s<>\"']+", re.IGNORECASE)
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 3
_MAX_HTML_BYTES = 2 * 1024 * 1024
_YEAR_RE = re.compile(r"\b((?:18|19|20|21)\d{2})\b")
_DOCUMENT_TITLE_RE = re.compile(
    r"^Watch\s+(.+?)\s+\(((?:18|19|20|21)\d{2})\)\b",
    re.IGNORECASE,
)
_MEDIA_SCHEMA_TYPES = {"movie", "tvseries", "tvshow"}


async def resolve_plex_metadata(
    user_message: str,
    settings: Settings,
) -> dict[str, Any] | None:
    """Resolve a public Plex share/watch URL to title and release year.

    Only public ``l.plex.tv`` and ``watch.plex.tv`` URLs are fetched. Redirects
    are followed manually so a Plex short link cannot turn this resolver into a
    general-purpose URL fetcher.
    """

    plex_url = extract_plex_url(user_message)
    if plex_url is None:
        return None

    current_url = plex_url
    headers = {
        "Accept": "text/html,application/xhtml+xml",
        "User-Agent": "MPilot/0.1 (Plex share metadata resolver)",
    }
    try:
        async with http_client(
            timeout=settings.request_timeout_seconds,
            follow_redirects=False,
            headers=headers,
        ) as client:
            for redirect_count in range(_MAX_REDIRECTS + 1):
                with upstream_call("metadata", "plex", "share_page"):
                    response = await client.get(current_url)
                    if response.status_code not in _REDIRECT_STATUSES:
                        response.raise_for_status()
                if response.status_code in _REDIRECT_STATUSES:
                    location = response.headers.get("location")
                    if not location or redirect_count >= _MAX_REDIRECTS:
                        raise UpstreamServiceError("Plex metadata redirect could not be resolved")
                    next_url = urljoin(current_url, location)
                    if not _is_allowed_plex_url(next_url):
                        raise UpstreamServiceError("Plex metadata redirect was rejected")
                    current_url = next_url
                    continue

                if len(response.content) > _MAX_HTML_BYTES:
                    raise UpstreamServiceError("Plex metadata response is too large")
                return _parse_plex_html(response.text, resolved_url=current_url, source_url=plex_url)
    except UpstreamServiceError:
        raise
    except httpx.HTTPStatusError as exc:
        logger.warning("Plex metadata request failed with HTTP %s", exc.response.status_code)
        raise UpstreamServiceError(
            f"Plex metadata request failed with HTTP {exc.response.status_code}"
        ) from exc
    except httpx.RequestError as exc:
        logger.warning("Plex metadata request failed: %s", exc.__class__.__name__)
        raise UpstreamServiceError("Plex metadata page is unreachable") from exc

    raise UpstreamServiceError("Plex metadata redirect could not be resolved")


def extract_plex_url(user_message: str) -> str | None:
    match = _PLEX_URL_RE.search(user_message.strip().replace("\u200b", ""))
    if match is None:
        return None
    candidate = match.group(0).rstrip(".,;!)]}")
    return candidate if _is_allowed_plex_url(candidate) else None


class _PlexHtmlParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title_parts: list[str] = []
        self.json_ld_blocks: list[str] = []
        self._in_title = False
        self._in_json_ld = False
        self._json_ld_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {
            key.casefold(): value.strip()
            for key, value in attrs
            if isinstance(value, str) and value.strip()
        }
        normalized_tag = tag.casefold()
        if normalized_tag == "meta":
            key = (attributes.get("property") or attributes.get("name") or "").casefold()
            content = attributes.get("content")
            if key and content:
                self.meta.setdefault(key, content)
        elif normalized_tag == "title":
            self._in_title = True
        elif normalized_tag == "script" and attributes.get("type", "").casefold() == "application/ld+json":
            self._in_json_ld = True
            self._json_ld_parts = []

    def handle_endtag(self, tag: str) -> None:
        normalized_tag = tag.casefold()
        if normalized_tag == "title":
            self._in_title = False
        elif normalized_tag == "script" and self._in_json_ld:
            block = "".join(self._json_ld_parts).strip()
            if block:
                self.json_ld_blocks.append(block)
            self._in_json_ld = False
            self._json_ld_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if self._in_json_ld:
            self._json_ld_parts.append(data)


def _parse_plex_html(html: str, *, resolved_url: str, source_url: str) -> dict[str, Any]:
    parser = _PlexHtmlParser()
    parser.feed(html)

    media_type = _media_type_from_url(resolved_url)
    schema_items = _json_ld_items(parser.json_ld_blocks)
    media_schema = next(
        (item for item in schema_items if _schema_media_type(item.get("@type")) is not None),
        None,
    )

    title = _clean_title(parser.meta.get("og:title"))
    if title is None and media_schema is not None:
        title = _clean_title(media_schema.get("name"))

    document_title = " ".join("".join(parser.title_parts).split())
    document_match = _DOCUMENT_TITLE_RE.search(document_title)
    if title is None and document_match:
        title = _clean_title(document_match.group(1))

    if media_type is None and media_schema is not None:
        media_type = _schema_media_type(media_schema.get("@type"))

    year = _year_from_value(media_schema.get("datePublished")) if media_schema else None
    if year is None and title:
        for item in schema_items:
            if _clean_title(item.get("name")) == title:
                year = _year_from_value(item.get("datePublished"))
                if year is not None:
                    break
    if year is None:
        year = _year_from_value(parser.meta.get("description"))
    if year is None and document_match:
        year = int(document_match.group(2))

    slug_title, slug_year = _metadata_from_watch_slug(resolved_url)
    if title is None:
        title = slug_title
    if year is None:
        year = slug_year

    return {
        "source": "plex",
        "source_url": source_url,
        "resolved_url": resolved_url,
        "title": title,
        "year": year,
        "media_type": media_type,
    }


def _json_ld_items(blocks: list[str]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for block in blocks:
        try:
            payload = json.loads(block)
        except (TypeError, ValueError):
            continue
        items.extend(_walk_json_dicts(payload))
    return items


def _walk_json_dicts(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        items = [value]
        for child in value.values():
            items.extend(_walk_json_dicts(child))
        return items
    if isinstance(value, list):
        items: list[dict[str, Any]] = []
        for child in value:
            items.extend(_walk_json_dicts(child))
        return items
    return []


def _schema_media_type(value: Any) -> str | None:
    values = value if isinstance(value, list) else [value]
    normalized = {item.casefold() for item in values if isinstance(item, str)}
    if "movie" in normalized:
        return "movie"
    if normalized & {"tvseries", "tvshow"}:
        return "tv"
    return None


def _media_type_from_url(url: str) -> str | None:
    segments = [segment.casefold() for segment in unquote(urlparse(url).path).split("/") if segment]
    if "movie" in segments:
        return "movie"
    if "show" in segments:
        return "tv"
    return None


def _metadata_from_watch_slug(url: str) -> tuple[str | None, int | None]:
    segments = [unquote(segment) for segment in urlparse(url).path.split("/") if segment]
    for marker in ("movie", "show"):
        try:
            slug = segments[segments.index(marker) + 1]
        except (ValueError, IndexError):
            continue
        year_match = re.search(r"-((?:18|19|20|21)\d{2})$", slug)
        year = int(year_match.group(1)) if year_match else None
        if year_match:
            slug = slug[: year_match.start()]
        title = _clean_title(slug.replace("-", " "))
        return title, year
    return None, None


def _year_from_value(value: Any) -> int | None:
    if not isinstance(value, (str, int)):
        return None
    match = _YEAR_RE.search(str(value))
    return int(match.group(1)) if match else None


def _clean_title(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    title = " ".join(value.split()).strip()
    if not title or len(title) > 300 or title.casefold() == "plex":
        return None
    return title


def _is_allowed_plex_url(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname.casefold() if parsed.hostname else ""
    return parsed.scheme.casefold() == "https" and host in _PLEX_HOSTS
