from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from mpilot.api.auth import require_snapshot_owner
from mpilot.api.response_helpers import CHOOSE_TV_SEASON_MESSAGE
from mpilot.acquisition.config import get_settings
from mpilot.acquisition.exceptions import ConfigurationError, UpstreamServiceError
from mpilot.acquisition.models import HandleResponse
from mpilot.acquisition.services.imdb_episodes import resolve_imdb_seasons
from mpilot.acquisition.services.query_snapshots import QuerySnapshotStore
from mpilot.acquisition.services.telemetry import search_phase, track_search_request


logger = logging.getLogger("mpilot.acquisition.api.tv-confirmation")
router = APIRouter()


@router.post(
    "/queries/{query_id}/tv-confirmation",
    response_model=HandleResponse,
    operation_id="acquisition_confirm_tv",
    summary="Confirm a resolved TV identity before season selection",
    description=(
        "Continue an ownership-bound TV query after the user confirms the canonical series identity. "
        "This operation performs no release search; it unlocks the season-selection step."
    ),
    tags=["acquisition"],
)
@track_search_request("tv_confirmation")
async def confirm_tv(query_id: str, request: Request) -> HandleResponse:
    try:
        settings = get_settings()
        store = QuerySnapshotStore(settings.query_snapshot_dir)
        snapshot = store.read(query_id)
        context = snapshot.request if isinstance(snapshot.request, dict) else {}
        owner_id = context.get("requester_id")
        require_snapshot_owner(request, owner_id if isinstance(owner_id, str) else None)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Query snapshot not found") from exc
    except ConfigurationError as exc:
        logger.error("Configuration error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    imdb_id = _optional_string(context.get("imdb_id")) or _optional_string(context.get("query"))
    canonical_title = _optional_string(context.get("canonical_title"))
    canonical_year = _optional_year(context.get("canonical_year"))
    if context.get("media_type") != "tv" or not imdb_id or not canonical_title:
        raise HTTPException(status_code=400, detail="Query is not a resolved TV identity workflow")

    imdb_seasons = _stored_imdb_seasons(snapshot)
    if not imdb_seasons:
        try:
            with search_phase("metadata"):
                imdb_seasons = await resolve_imdb_seasons(imdb_id, settings)
        except UpstreamServiceError as exc:
            logger.warning(
                "IMDb season metadata unavailable for imdb_id=%s: %s",
                imdb_id,
                exc,
            )
            imdb_seasons = []

    if snapshot.status == "tv_identity_confirmation_required":
        store.append(
            query_id=query_id,
            status="tv_season_required",
            reason="tv_identity_confirmed",
            results=[],
            metadata={
                "search_strategy": "tv_season",
                "content_scope": "series",
                "canonical_title": canonical_title,
                "imdb_seasons": imdb_seasons,
                "season_count": len(imdb_seasons),
                "season_metadata_source": "imdb" if imdb_seasons else None,
            },
        )
    elif snapshot.status != "tv_season_required":
        raise HTTPException(status_code=409, detail="TV identity is not awaiting confirmation")

    return HandleResponse(
        status="success",
        action="choose_season",
        message=CHOOSE_TV_SEASON_MESSAGE,
        message_key="tv_season_or_episode_required",
        message_params={
            "title": canonical_title,
            **({"season_count": str(len(imdb_seasons))} if imdb_seasons else {}),
            **({"latest_season": str(imdb_seasons[-1])} if imdb_seasons else {}),
            "episode_example": "S01E03",
        },
        query_id=query_id,
        snapshot_status="tv_season_required",
        imdb_id=imdb_id,
        media_type="tv",
        media_title=canonical_title,
        media_year=canonical_year,
        search_strategy="tv_season",
        content_scope="series",
        imdb_seasons=imdb_seasons or None,
        season_count=len(imdb_seasons) if imdb_seasons else None,
        season_metadata_source="imdb" if imdb_seasons else None,
        latest_season_may_be_ongoing_or_upcoming=True if imdb_seasons else None,
        results=[],
    )


def _stored_imdb_seasons(snapshot: Any) -> list[int]:
    for entry in reversed(getattr(snapshot, "snapshots", []) or []):
        metadata = getattr(entry, "metadata", None)
        raw_seasons = metadata.get("imdb_seasons") if isinstance(metadata, dict) else None
        if not isinstance(raw_seasons, list):
            continue
        seasons = sorted(
            {
                int(value)
                for value in raw_seasons
                if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 99
            }
        )
        if seasons:
            return seasons
    return []


def _optional_string(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _optional_year(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None
