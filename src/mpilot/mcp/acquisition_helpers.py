from __future__ import annotations

from typing import Any

from mpilot.acquisition.domain.choice_table import (
    render_choice_table,
    render_title_choice_table,
    render_unverified_choice_table,
)
from mpilot.acquisition.domain.plex_naming import format_media_heading
from mpilot.acquisition.services.query_snapshots import snapshot_result
from mpilot.acquisition.models import ManualSearchResult, MovieCandidate
from mpilot.core.targets import resolve_notification_target
from mpilot.mcp.acquisition_notifications import DownloadCompletionNotifier


async def _maybe_register_completion_watch(
    notifier: DownloadCompletionNotifier,
    *,
    payload: dict[str, Any],
    notification_target: str | None,
    requester_id: str | None,
    completion_followup_message: str | None = None,
    notification_language: str | None = None,
) -> None:
    resolved_target = _resolve_notification_target(notification_target, requester_id)
    if not resolved_target:
        return

    download_status = payload.get("download_status")
    if not isinstance(download_status, dict):
        return

    info_hash = download_status.get("hash")
    if not isinstance(info_hash, str) or not info_hash.strip():
        return

    title = _string_value(payload.get("title")) or _string_value(download_status.get("name")) or info_hash
    watch = await notifier.register_watch(
        info_hash=info_hash,
        title=title,
        notification_target=resolved_target,
        metadata=_completion_metadata_from_payload(
            payload,
            completion_followup_message=completion_followup_message,
            notification_language=notification_language,
        ),
        requester_id=requester_id,
        track_progress=True,
        start=False,
    )
    notifier.start()
    _suppress_progress_watch_message(payload)
    payload["notification_watch"] = {"status": "watching", "watch": watch}
    payload["progress_watch"] = {"status": "tracking", "watch": watch}


def _string_value(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


_RAW_CHOICE_RENDER_FIELDS = {
    "choices_table",
    "choice_display",
    "choice_buttons",
    "choice_rich_message",
    "ui_hints",
}

_AGENT_CLARIFY_MAX_ROWS = 5
_CONFIRM_CHOICE = "✅"
_COMPLEMENTARY_CHOICE = "🔎"
_QUESTION_ICON = "❓"
_RELEASE_CLARIFY_LEGEND = [
    {"symbol": "🧲", "metric": "seed_activity", "guidance": "higher_is_usually_faster"},
    {"symbol": "💾", "metric": "file_size", "guidance": "smaller_is_usually_faster"},
]


def _prepare_agent_handle_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Remove fixed-language fallbacks and reduce picker data for agent hosts."""
    action = payload.get("action")
    agent_payload = _prepare_agent_localized_payload(payload)
    if action not in {"show_results", "choose_title", "confirm_tv", "choose_season", "confirm_episode_bundle"}:
        return agent_payload

    for field in _RAW_CHOICE_RENDER_FIELDS:
        agent_payload.pop(field, None)

    results = agent_payload.get("results")
    if isinstance(results, list):
        agent_payload["results"] = [
            {key: value for key, value in result.items() if key != "download_link"}
            if isinstance(result, dict)
            else result
            for result in results
        ]

    clarify_payload = _agent_clarify_payload(payload)
    if clarify_payload:
        agent_payload["agent_clarify"] = clarify_payload
    return agent_payload


def _snapshot_result_download_link(
    snapshot: dict[str, Any], result_index: int, snapshot_version: int | None = None,
) -> str:
    result = snapshot_result(snapshot, result_index, snapshot_version)
    link = _string_value(result.get("download_link"))
    if link is None:
        raise ValueError("selected result has no download link")
    return link


def _prepare_agent_localized_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Strip prose fallbacks when an agent has a semantic localization key."""
    agent_payload = dict(payload)
    message_key = _string_value(payload.get("message_key"))
    if message_key and message_key not in {"download_status", "download_status_list"}:
        agent_payload.pop("message", None)
    watch_policy = payload.get("watch_policy")
    if isinstance(watch_policy, dict):
        localized_policy = dict(watch_policy)
        if _string_value(localized_policy.get("timeout_message_key")):
            localized_policy.pop("timeout_message", None)
        agent_payload["watch_policy"] = localized_policy
    return agent_payload


def _agent_clarify_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    action = payload.get("action")
    if action == "show_results":
        display_table, response_mapping = _release_clarify_display(
            payload.get("results"),
            results_verified_by_imdb_id=payload.get("results_verified_by_imdb_id") is True,
            show_full_titles=payload.get("content_scope") in {"season_pack", "episode", "episode_bundle"},
        )
        content_scope = payload.get("content_scope")
        if content_scope == "season_pack":
            question_key = "tv_season_pack_choice_required"
        elif content_scope == "episode":
            question_key = "tv_episode_choice_required"
        else:
            question_key = "release_choice_required"
    elif action == "choose_title":
        display_table, response_mapping = _title_clarify_display(payload.get("candidates"))
        question_key = "title_choice_required"
    elif action == "confirm_tv":
        query_id = _string_value(payload.get("query_id"))
        display_table = _media_heading(payload)
        if query_id is None or display_table is None:
            return None
        return {
            "question_key": "tv_identity_confirmation_required",
            "question_icon": _QUESTION_ICON,
            "display_table": display_table,
            "choices": [_CONFIRM_CHOICE],
            "response_mapping": [
                {
                    "choice": _CONFIRM_CHOICE,
                    "response": _CONFIRM_CHOICE,
                    "action": "confirm_tv",
                    "query_id": query_id,
                }
            ],
            "continuation": {
                "tool": "acquisition_confirm_tv",
                "query_id": query_id,
            },
        }
    elif action == "choose_season":
        query_id = _string_value(payload.get("query_id"))
        if query_id is None:
            return None
        imdb_seasons = _positive_int_list(payload.get("imdb_seasons"), maximum=99)
        season_choices = _season_choices(imdb_seasons)
        clarify_payload = {
            "question_key": "tv_season_or_episode_required",
            "question_icon": _QUESTION_ICON,
            "input": {
                "type": "tv_selection",
                "season_format": "Sxx",
                "episode_format": "SxxEyy",
                "episode_example": "S01E03",
            },
            "continuation": {
                "tool": "acquisition_search_tv_season",
                "query_id": query_id,
                "arguments": {"season": "required", "episode": "optional"},
            },
        }
        if season_choices:
            clarify_payload["choices"] = season_choices
            clarify_payload["response_mapping"] = [
                {
                    "choice": choice,
                    "response": choice,
                    "action": "search_tv_selection",
                    "query_id": query_id,
                    "season": int(choice[1:]),
                    "episode": None,
                }
                for choice in season_choices
            ]
        if imdb_seasons:
            clarify_payload["imdb_seasons"] = imdb_seasons
            clarify_payload["season_count"] = len(imdb_seasons)
            clarify_payload["latest_season"] = imdb_seasons[-1]
            clarify_payload["latest_season_may_be_ongoing_or_upcoming"] = True
        media_heading = _media_heading(payload)
        if media_heading:
            clarify_payload["media_heading"] = media_heading
        return clarify_payload
    elif action == "confirm_episode_bundle":
        display_table, _response_mapping = _release_clarify_display(
            payload.get("results"),
            results_verified_by_imdb_id=True,
            show_full_titles=True,
        )
        query_id = _string_value(payload.get("query_id"))
        results = payload.get("results")
        indexes = [
            item["index"]
            for item in results
            if isinstance(item, dict) and isinstance(item.get("index"), int)
        ] if isinstance(results, list) else []
        if not display_table or query_id is None or not indexes:
            return None
        return {
            "question_key": "tv_episode_bundle_confirmation",
            "question_icon": _QUESTION_ICON,
            "display_table": display_table,
            **({"media_heading": heading} if (heading := _media_heading(payload)) else {}),
            "choices": ["✅", "❌"],
            "response_mapping": [
                {
                    "choice": "✅",
                    "response": "✅",
                    "action": "download_episode_bundle",
                    "query_id": query_id,
                    "result_indexes": indexes,
                    "snapshot_version": payload.get("snapshot_version"),
                },
                {"choice": "❌", "response": "❌", "action": "cancel"},
            ],
        }
    else:
        return None

    if not display_table or not response_mapping:
        return None
    if len(response_mapping) == 1:
        display_table = _single_confirmation_display(display_table)
        response_mapping[0] = {
            **response_mapping[0],
            "choice": _CONFIRM_CHOICE,
            "response": _CONFIRM_CHOICE,
        }
    clarify_payload = {
        "question_key": question_key,
        "question_icon": _QUESTION_ICON,
        "display_table": display_table,
        "choices": [str(item["choice"]) for item in response_mapping],
        "response_mapping": response_mapping,
    }
    if action == "show_results":
        for mapping in response_mapping:
            mapping.update(query_id=payload.get("query_id"), snapshot_version=payload.get("snapshot_version"))
        media_heading = _media_heading(payload)
        if media_heading:
            clarify_payload["media_heading"] = media_heading
        clarify_payload["legend"] = list(_RELEASE_CLARIFY_LEGEND)
        if _should_offer_complementary_choice(payload):
            clarify_payload["choices"].append(_COMPLEMENTARY_CHOICE)
            clarify_payload["response_mapping"].append(
                {
                    "choice": _COMPLEMENTARY_CHOICE,
                    "response": _COMPLEMENTARY_CHOICE,
                    "action": "complementary_search",
                    "query_id": payload.get("query_id"),
                }
            )
    return clarify_payload


def _positive_int_list(value: Any, *, maximum: int) -> list[int]:
    if not isinstance(value, list):
        return []
    return sorted(
        {
            item
            for item in value
            if isinstance(item, int) and not isinstance(item, bool) and 1 <= item <= maximum
        }
    )


def _season_choices(seasons: list[int]) -> list[str]:
    if len(seasons) <= 6:
        selected = seasons
    else:
        selected = [*seasons[:5], seasons[-1]]
    return [f"S{season:02d}" for season in selected]


def _media_heading(payload: dict[str, Any]) -> str | None:
    title = _string_value(payload.get("media_title"))
    media_type = payload.get("media_type")
    if title is None or media_type not in {"movie", "tv"}:
        return None
    year = payload.get("media_year")
    return format_media_heading(
        title=title,
        year=year if isinstance(year, int) else None,
        media_type=media_type,
    )


def _single_confirmation_display(display_table: str) -> str:
    """Render one confirmed object without presenting it as numbered option 1."""
    lines = display_table.splitlines()
    if lines and lines[0].startswith("1."):
        lines[0] = lines[0].removeprefix("1.").lstrip()
    return "\n".join(lines)


def _should_offer_complementary_choice(payload: dict[str, Any]) -> bool:
    return (
        payload.get("search_strategy") == "imdb"
        and payload.get("media_type") != "tv"
        and payload.get("results_verified_by_imdb_id") is True
        and _string_value(payload.get("query_id")) is not None
    )


def _release_clarify_display(
    results: Any,
    *,
    results_verified_by_imdb_id: bool,
    show_full_titles: bool = False,
) -> tuple[str | None, list[dict[str, Any]]]:
    manual_results: list[ManualSearchResult] = []
    response_mapping: list[dict[str, Any]] = []
    if not isinstance(results, list):
        return None, response_mapping

    for fallback_index, result in enumerate(results, start=1):
        if not isinstance(result, dict):
            continue
        index = result.get("index") if isinstance(result.get("index"), int) else fallback_index
        title = _string_value(result.get("title")) or _string_value(result.get("label"))
        if not title:
            continue
        manual_results.append(
            ManualSearchResult(
                index=index,
                title=title,
                quality=_string_value(result.get("quality")) or "",
                seeders=result.get("seeders") if isinstance(result.get("seeders"), int) else None,
                size=result.get("size") if isinstance(result.get("size"), int) else None,
                download_link=_string_value(result.get("download_link")) or "",
                indexer=_string_value(result.get("indexer")),
                label=_string_value(result.get("label")),
                content_scope=result.get("content_scope"),
                season=result.get("season") if isinstance(result.get("season"), int) else None,
                episodes=(
                    [value for value in result.get("episodes") if isinstance(value, int)]
                    if isinstance(result.get("episodes"), list)
                    else None
                ),
            )
        )
        response_mapping.append(_agent_clarify_mapping(index))
        if len(manual_results) >= _AGENT_CLARIFY_MAX_ROWS:
            break

    if not manual_results:
        return None, response_mapping
    display_table = (
        render_unverified_choice_table(manual_results)
        if show_full_titles or not results_verified_by_imdb_id
        else render_choice_table(manual_results)
    )
    return display_table, response_mapping


def _title_clarify_display(candidates: Any) -> tuple[str | None, list[dict[str, Any]]]:
    movie_candidates: list[MovieCandidate] = []
    response_mapping: list[dict[str, Any]] = []
    if not isinstance(candidates, list):
        return None, response_mapping

    for fallback_index, candidate in enumerate(candidates, start=1):
        if not isinstance(candidate, dict):
            continue
        index = candidate.get("index") if isinstance(candidate.get("index"), int) else fallback_index
        label = _string_value(candidate.get("label")) or _string_value(candidate.get("title"))
        title = _string_value(candidate.get("title")) or label
        if not label:
            continue
        movie_candidates.append(
            MovieCandidate(
                index=index,
                title=title or label,
                year=candidate.get("year") if isinstance(candidate.get("year"), int) else None,
                imdb_id=_string_value(candidate.get("imdb_id")) or "",
                media_type=candidate.get("media_type"),
                label=label,
            )
        )
        response_mapping.append(_agent_clarify_mapping(index))
        if len(movie_candidates) >= _AGENT_CLARIFY_MAX_ROWS:
            break

    if not movie_candidates:
        return None, response_mapping
    return render_title_choice_table(movie_candidates), response_mapping


def _agent_clarify_mapping(index: int) -> dict[str, Any]:
    response = str(index)
    return {"choice": response, "response": response, "index": index}


def _completion_metadata_from_payload(
    payload: dict[str, Any],
    *,
    completion_followup_message: str | None = None,
    notification_language: str | None = None,
) -> dict[str, str]:
    download_status = payload.get("download_status")
    if not isinstance(download_status, dict):
        download_status = {}
    content_path = _string_value(download_status.get("content_path")) if _download_status_complete(download_status) else None
    metadata = _completion_metadata(
        imdb_id=_string_value(payload.get("imdb_id")),
        media_type=_string_value(payload.get("media_type")),
        content_path=content_path,
        completion_followup_message=completion_followup_message,
        notification_language=notification_language,
    )
    library_route = payload.get("library_route")
    if (
        isinstance(library_route, dict)
        and library_route.get("can_change") is True
        and _valid_library_control_hash(download_status.get("hash"))
    ):
        metadata["library_controls"] = "enabled"
    return metadata


def _valid_library_control_hash(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value.strip()) <= 40
        and all(character in "0123456789abcdefABCDEF" for character in value.strip())
    )


def _completion_metadata(
    *,
    imdb_id: str | None = None,
    media_type: str | None = None,
    content_path: str | None = None,
    completion_followup_message: str | None = None,
    notification_language: str | None = None,
) -> dict[str, str]:
    metadata: dict[str, str] = {}
    if imdb_id:
        metadata["imdb_id"] = imdb_id
    if media_type:
        metadata["media_type"] = media_type
    if content_path:
        metadata["content_path"] = content_path
    followup_message = _string_value(completion_followup_message)
    if followup_message:
        metadata["completion_followup_message"] = followup_message
    language = _string_value(notification_language)
    if language:
        metadata["notification_language"] = language
    return metadata


def _download_status_complete(status: dict[str, Any]) -> bool:
    try:
        progress = float(status.get("progress", 0.0))
    except (TypeError, ValueError):
        progress = 0.0
    return progress >= 1.0 or str(status.get("state", "")) in {"uploading", "stalledUP", "pausedUP", "forcedUP", "queuedUP"}


def _start_notifier_if_pending(notifier: DownloadCompletionNotifier) -> None:
    if notifier.store.pending_watches():
        notifier.start()


def _suppress_progress_watch_message(payload: dict[str, Any]) -> None:
    if _string_value(payload.get("message")):
        payload["message"] = ""


def _resolve_notification_target(
    notification_target: str | None,
    requester_id: str | None,
) -> str | None:
    return resolve_notification_target(notification_target, requester_id)
