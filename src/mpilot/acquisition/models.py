from __future__ import annotations

from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator


SUPPORTED_DOWNLOAD_SCHEMES = {"http", "https", "magnet", "bc"}


def normalize_download_link(download_link: str) -> str:
    link = download_link.strip()
    if not link:
        raise ValueError("download_link must not be empty")

    scheme = urlparse(link).scheme.lower()
    if scheme not in SUPPORTED_DOWNLOAD_SCHEMES:
        raise ValueError("download_link must use http, https, magnet, or bc scheme")

    return link


def normalize_optional_save_path(save_path: str | None) -> str | None:
    if save_path is None:
        return None
    path = save_path.strip()
    return path or None


def normalize_optional_user_id(user_id: str | None) -> str | None:
    if user_id is None:
        return None
    normalized = user_id.strip()
    return normalized or None


def normalize_optional_query_id(query_id: str | None) -> str | None:
    if query_id is None:
        return None
    normalized = query_id.strip()
    return normalized or None


class SearchRequest(BaseModel):
    identifier: str | None = Field(default=None, description="Optional media ID")
    query: str | None = Field(default=None, description="Optional search keywords")
    categories: list[int] | None = Field(default=None, description="Optional Prowlarr category IDs")
    indexer_ids: list[int] | None = Field(default=None, description="Optional Prowlarr indexer IDs")
    media_type: Literal["movie", "tv"] | None = Field(
        default=None,
        description=(
            "Optional canonical media type. It selects the native Prowlarr search type "
            "and filters explicitly conflicting result categories locally."
        ),
    )
    season: int | None = Field(
        default=None,
        ge=1,
        le=99,
        description="Optional structured TV season number sent to native TV searches.",
    )
    episode: int | None = Field(
        default=None,
        ge=1,
        le=999,
        description="Optional structured TV episode number sent to native TV searches.",
    )
    result_resolution: str | None = Field(
        default=None,
        description=(
            "Optional resolution required from HD-category searches. "
            "This is applied locally and is not sent to Prowlarr."
        ),
    )


class SearchResult(BaseModel):
    title: str
    download_link: str
    size: int | None = None
    seeders: int | None = None
    leechers: int | None = None
    grabs: int | None = None
    indexer: str | None = None
    protocol: str | None = None
    publish_date: str | None = None
    info_hash: str | None = None
    indexer_id: int | None = Field(
        default=None,
        description="Prowlarr indexer ID retained as result provenance.",
    )
    source_imdb_id: str | None = Field(
        default=None,
        description="IMDb title ID reported on the individual Prowlarr result, when present.",
    )
    source_tmdb_id: int | None = Field(
        default=None,
        description="TMDB ID reported on the individual Prowlarr result, when present.",
    )
    source_tvdb_id: int | None = Field(
        default=None,
        description="TVDB ID reported on the individual Prowlarr result, when present.",
    )
    source_search_mode: Literal["native", "keyword"] | None = Field(
        default=None,
        description="How this indexer was queried during an IMDb search; this is not identity proof.",
    )
    verification_status: Literal["unverified", "imdb_verified", "title_year_validated"] = Field(
        default="unverified",
        description=(
            "Local result admission status. Only imdb_verified and title_year_validated "
            "snapshot results may be downloaded through a query_id selection."
        ),
    )
    verification_reason: str | None = Field(
        default=None,
        description="Machine-readable reason for the local result admission decision.",
    )
    content_scope: Literal["season_pack", "episode"] | None = Field(
        default=None,
        description="Validated TV release scope when the result belongs to a selected season.",
    )
    season: int | None = Field(default=None, description="Validated TV season number for this result.")
    episodes: list[int] | None = Field(
        default=None,
        description="Validated episode numbers covered by an episode result.",
    )


class DownloadRequest(BaseModel):
    snapshot_version: int | None = Field(default=None, ge=1, strict=True)
    result_index: int | None = Field(default=None, ge=1, strict=True)
    download_link: str | None = None
    save_path: str | None = Field(default=None, description="Optional qBittorrent save path override")
    query_id: str | None = Field(
        default=None,
        description="Optional saved query ID from qbitlarr_handle for context-aware manual downloads",
    )
    user_id: str | None = Field(
        default=None,
        description="Optional requester identifier used for multi-user torrent tagging",
    )

    @field_validator("download_link")
    @classmethod
    def validate_download_link(cls, value: str | None) -> str | None:
        return normalize_download_link(value) if value is not None else None

    @field_validator("save_path")
    @classmethod
    def validate_save_path(cls, value: str | None) -> str | None:
        return normalize_optional_save_path(value)

    @field_validator("query_id")
    @classmethod
    def validate_query_id(cls, value: str | None) -> str | None:
        return normalize_optional_query_id(value)

    @field_validator("user_id")
    @classmethod
    def validate_user_id(cls, value: str | None) -> str | None:
        return normalize_optional_user_id(value)


class TorrentStatus(BaseModel):
    name: str
    state: str
    progress: float
    size: int
    seeds: int
    hash: str
    download_speed: int | None = None
    eta: int | None = None
    content_path: str | None = None
    save_path: str | None = Field(default=None, exclude_if=lambda value: value is None)


class DynamicProgressWatchPolicy(BaseModel):
    mode: Literal["bounded_edit_loop"] = "bounded_edit_loop"
    max_duration_seconds: int
    update_interval_seconds: int
    min_progress_delta: float
    completion_notifications_are_separate: bool
    timeout_message: str
    timeout_message_key: str = Field(
        default="download_tracking_expired",
        description=(
            "Language-independent meaning of timeout_message. Agent hosts should render this key "
            "in the current conversation language; timeout_message is a compatibility fallback."
        ),
    )


class DownloadControlButton(BaseModel):
    text: str
    callback_data: str


class RenderedDownloadsStatusResponse(BaseModel):
    message: str
    message_key: str = Field(
        description=(
            "Language-independent meaning of message. Agent hosts should render prose in the current "
            "conversation language while preserving the supplied status-card data."
        ),
    )
    message_params: dict[str, str] = Field(default_factory=dict)
    watch_policy: DynamicProgressWatchPolicy
    downloads: list[TorrentStatus]


class RenderedDownloadStatusResponse(BaseModel):
    message: str
    message_key: str = Field(default="download_status", description="Language-independent status-card meaning")
    message_params: dict[str, str] = Field(default_factory=dict)
    watch_policy: DynamicProgressWatchPolicy
    download: TorrentStatus
    buttons: list[DownloadControlButton] = Field(default_factory=list)


class DownloadControlResponse(BaseModel):
    status: Literal["success"] = "success"
    action: Literal["pause", "resume", "delete"]
    download: TorrentStatus


class LibraryRoute(BaseModel):
    can_change: bool = False
    requested_path: str | None = None
    actual_path: str | None = None
    library_id: Literal["movie", "movie_4k", "french", "lgbt", "review"]
    status: Literal["classified", "review_required", "requested", "existing_unchanged", "matched", "existing_elsewhere"]
    reason: str


class MovieDownloadContinuation(BaseModel):
    result_index: int = Field(ge=1)
    snapshot_version: int = Field(ge=1)


class DownloadResponse(BaseModel):
    action: Literal["download_queued", "classify_movie"] = "download_queued"
    query_id: str | None = None
    continuation: MovieDownloadContinuation | None = None
    library_route: LibraryRoute | None = None
    status: Literal["success"] = "success"
    message: str = "Download queued"
    message_key: str = Field(default="download_queued", description="Language-independent queued-download meaning")
    message_params: dict[str, str] = Field(default_factory=dict)
    imdb_id: str | None = Field(default=None, description="Canonical IMDb ID when known from query context")
    media_type: Literal["movie", "tv"] | None = Field(default=None, description="Inferred media type when known")
    download_status: TorrentStatus | None = None
    rendered_status: str | None = Field(
        default=None,
        description=(
            "Pre-rendered chat-ready progress card for the queued torrent. Send "
            "this string verbatim as a separate status message; do not rebuild "
            "the bar from download_status fields. The 10-cell emoji bar updates "
            "via qbitlarr_render_download_status."
        ),
    )
    rendered_status_buttons: list[DownloadControlButton] = Field(
        default_factory=list,
        description=(
            "Optional Telegram inline button specs for rendered_status. When "
            "present, send them with the status message without modifying "
            "callback_data."
        ),
    )


HandleMode = Literal["auto", "manual", "confirm"]
IndexerImdbSearchMode = Literal["native", "keyword", "disabled", "unconfigured", "legacy_keyword"]


class HandleRequest(BaseModel):
    user_message: str = Field(
        description="Natural-language title, IMDb ID/URL, public Plex share/watch URL, or search phrase"
    )
    user_id: str | None = Field(default=None, description="Optional caller/user identifier")
    save_path: str | None = Field(default=None, description="Optional qBittorrent save path override")
    mode: HandleMode | None = Field(
        default=None,
        description=(
            "Output mode. 'auto' (default) downloads the best release when confident; "
            "'manual' always returns ranked results without downloading; "
            "'confirm' returns the top pick plus alternatives without downloading. "
            "When omitted, the server uses QBITLARR_DEFAULT_MODE."
        ),
    )

    @field_validator("user_message")
    @classmethod
    def validate_user_message(cls, value: str) -> str:
        message = value.strip()
        if not message:
            raise ValueError("user_message must not be empty")
        return message

    @field_validator("user_id")
    @classmethod
    def validate_user_id(cls, value: str | None) -> str | None:
        return normalize_optional_user_id(value)

    @field_validator("save_path")
    @classmethod
    def validate_save_path(cls, value: str | None) -> str | None:
        return normalize_optional_save_path(value)

    @field_validator("mode", mode="before")
    @classmethod
    def validate_mode(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().lower()
        if not normalized:
            return None
        if normalized not in ("auto", "manual", "confirm"):
            raise ValueError("mode must be 'auto', 'manual', or 'confirm'")
        return normalized


class ManualSearchResult(BaseModel):
    index: int
    title: str
    quality: str
    seeders: int | None = None
    size: int | None = None
    download_link: str
    indexer: str | None = Field(default=None, description="Source indexer retained as result provenance")
    label: str | None = Field(
        default=None,
        description=(
            "Chat-ready one-line display label. For IMDb-resolved searches this is a "
            "compact differentiator (e.g. 'WEB-DL · H.265') because every result is "
            "the same film; for keyword searches it keeps the full release title."
        ),
    )
    content_scope: Literal["season_pack", "episode"] | None = None
    season: int | None = None
    episodes: list[int] | None = None


class TvSeasonSearchRequest(BaseModel):
    season: int = Field(ge=1, le=99, description="One-based TV season number selected by the user.")
    episode: int | None = Field(
        default=None,
        ge=1,
        le=999,
        description="Optional one-based episode number for a direct SxxEyy search.",
    )


class MovieCandidate(BaseModel):
    index: int
    title: str
    year: int | None = None
    imdb_id: str
    media_type: Literal["movie", "tv"] = Field(
        description="Canonical candidate type used to render a language-neutral movie or TV icon"
    )
    label: str = Field(
        description=(
            "Chat-ready one-line label such as '🎬 The Hitch-Hiker (1953)'. Render each "
            "candidate as a pick option; when the user picks one, call qbitlarr_handle "
            "again with its imdb_id to get the release choices."
        ),
    )


class ChoiceButton(BaseModel):
    query_id: str | None = None
    snapshot_version: int | None = None
    index: int = Field(description="One-based choice index that maps to a result or candidate index")
    text: str = Field(description="Short button label for chat UIs, usually the numeric choice")
    value: str = Field(description="Opaque value to send back when this choice is selected")


class ChoiceUiHints(BaseModel):
    choice_style: Literal["hermes-default", "telegram-rich"] = Field(
        description="Display profile requested by qBitlarr configuration."
    )
    recommended_button_layout: Literal["vertical", "inline-row"] = Field(
        description="Suggested button layout for hosts that can control inline keyboards."
    )
    closed_choice: bool = Field(
        description="Whether callers should present only the supplied choices instead of a free-form picker."
    )


class ChoiceRichMessage(BaseModel):
    format: Literal["telegram-html"] = Field(
        description="Rich-message format. Pass html as InputRichMessage.html for Telegram sendRichMessage."
    )
    html: str = Field(description="Telegram rich message HTML for the formatted release choices.")
    skip_entity_detection: bool = Field(
        default=True,
        description="Pass through to InputRichMessage.skip_entity_detection to keep table text stable."
    )


class HandleResponse(BaseModel):
    continuation: MovieDownloadContinuation | None = None
    library_route: LibraryRoute | None = None
    snapshot_version: int | None = Field(default=None, ge=1)
    status: Literal["success", "not_found"]
    action: Literal[
        "classify_movie",
        "auto_download",
        "show_results",
        "confirm",
        "choose_title",
        "confirm_tv",
        "choose_season",
        "confirm_episode_bundle",
        "needs_imdb",
        "complementary_search",
    ]
    message: str
    message_key: str = Field(
        description=(
            "Language-independent semantic message identifier. Agent hosts should localize this key "
            "using message_params and the current conversation language; message is an English fallback."
        ),
    )
    message_params: dict[str, str] = Field(
        default_factory=dict,
        description="Interpolation values for message_key, such as query_used.",
    )
    search_strategy: Literal["imdb", "complementary", "tv_season"] | None = Field(
        default=None,
        description="Search identity strategy used for these release results.",
    )
    query_used: str | None = Field(
        default=None,
        description="System-generated title/year query used for complementary results.",
    )
    results_verified_by_imdb_id: bool | None = Field(
        default=None,
        description=(
            "True only when every displayed result passed MPilot's local IMDb identity gate. "
            "False for complementary title/year candidates."
        ),
    )
    content_scope: Literal["series", "season_pack", "episode", "episode_bundle"] | None = Field(
        default=None,
        description="TV workflow stage represented by the response.",
    )
    season: int | None = Field(default=None, description="Selected TV season when applicable.")
    episodes: list[int] | None = Field(
        default=None,
        description="Episode numbers represented by an episode-bundle fallback.",
    )
    imdb_seasons: list[int] | None = Field(
        default=None,
        description="Positive season numbers currently listed by IMDb for the confirmed series.",
    )
    season_count: int | None = Field(
        default=None,
        description="Count of positive season numbers currently listed by IMDb.",
    )
    season_metadata_source: Literal["imdb"] | None = Field(
        default=None,
        description="Metadata source for imdb_seasons and season_count.",
    )
    latest_season_may_be_ongoing_or_upcoming: bool | None = Field(
        default=None,
        description=(
            "True when callers must avoid presenting IMDb's highest listed season as completed; "
            "it may still be airing or may only be announced."
        ),
    )
    choices_table: str | None = Field(
        default=None,
        description=(
            "Pre-rendered monospace choice table for release choices or title "
            "candidates. Send verbatim inside a monospace block; do not re-format. "
            "Recommendation, if any, should be conveyed by the surrounding UI. "
            "Omitted for telegram-rich responses so adapters do not render the "
            "same numbered list twice."
        ),
    )
    choice_display: str | None = Field(
        default=None,
        description=(
            "Complete formatted choice message. Send this field alone as the text "
            "fallback; do not append choices_table, results, or labels to it. "
            "hermes-default uses a Markdown fenced table, while telegram-rich uses "
            "plain text without Markdown fences."
        ),
    )
    choice_buttons: list[ChoiceButton] | None = Field(
        default=None,
        description=(
            "Closed-choice button metadata. Values are numeric indexes, never download links "
            "or private IDs; map them back to the matching result or candidate."
        ),
    )
    ui_hints: ChoiceUiHints | None = Field(
        default=None,
        description="Rendering hints for adapters that can customize button layout."
    )
    choice_rich_message: ChoiceRichMessage | None = Field(
        default=None,
        description=(
            "Telegram-rich formatted choices. Hosts that support Telegram Bot API "
            "sendRichMessage can pass html as rich_message.html and render choice_buttons below it."
        ),
    )
    query_id: str | None = None
    snapshot_status: str | None = None
    imdb_id: str | None = Field(default=None, description="Canonical IMDb ID when the request resolved to one")
    media_type: Literal["movie", "tv"] | None = Field(default=None, description="Inferred media type when known")
    media_title: str | None = Field(
        default=None,
        description="Canonical movie or TV title for choice-card context.",
    )
    media_year: int | None = Field(
        default=None,
        description="Movie release year or TV premiere year for choice-card context.",
    )
    title: str | None = None
    quality: str | None = None
    download_status: TorrentStatus | None = None
    results: list[ManualSearchResult] | None = None
    candidates: list[MovieCandidate] | None = Field(
        default=None,
        description=(
            "Populated on the 'choose_title' action when a keyword matched several "
            "movies/shows. Ask the user which one they mean, then re-call "
            "qbitlarr_handle with the chosen candidate's imdb_id."
        ),
    )
    alternatives: list[ManualSearchResult] | None = Field(
        default=None,
        description=(
            "Ranked runner-up releases. Populated on auto_download and confirm actions "
            "so callers can offer alternatives without a second query lookup."
        ),
    )


class QuerySnapshotEntry(BaseModel):
    version: int
    reason: str
    created_at: str
    results: list[SearchResult]
    metadata: dict = Field(default_factory=dict)


class QuerySnapshot(BaseModel):
    query_id: str
    status: str
    created_at: str
    updated_at: str
    request: dict
    snapshots: list[QuerySnapshotEntry]


class ProwlarrIndexer(BaseModel):
    id: int
    name: str | None = None
    enabled: bool | None = None
    protocol: str | None = None
    supports_imdb_parameter: bool = False
    imdb_search_mode: IndexerImdbSearchMode = "unconfigured"
    complementary_search_enabled: bool = False
