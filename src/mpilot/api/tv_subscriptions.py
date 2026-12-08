from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from mpilot.acquisition.config import get_settings
from mpilot.acquisition.exceptions import ConfigurationError
from mpilot.acquisition.services.tv_subscription_rss import RssPhase, ensure_tv_subscription_rss
from mpilot.api.auth import bind_requester

router = APIRouter()


class TvSubscriptionRssRequest(BaseModel):
    imdb_id: str = Field(pattern=r"^tt[0-9]{7,12}$")
    release_title: str = Field(min_length=1, max_length=256)
    requester_id: str = Field(min_length=1, max_length=256)
    phase: RssPhase
    feed_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/tv-subscriptions/rss", include_in_schema=False)
async def tv_subscription_rss(http_request: Request) -> dict[str, Any]:
    if not getattr(http_request.state, "auth_has_api_key", False):
        raise HTTPException(403, "TV subscription RSS requires API key authentication")
    try:
        request = TvSubscriptionRssRequest.model_validate_json(await http_request.body())
    except ValidationError:
        # FastAPI's default validation response may echo the confidential request body.
        raise HTTPException(422, "Invalid TV subscription RSS request") from None
    requester = bind_requester(http_request, request.requester_id)
    owner = os.environ.get("MPILOT_TV_RSS_OWNER_REQUESTER_ID", "").strip()
    if not owner:
        return {
            "status": "blocked",
            "message_key": "tv_subscription.rss_blocked",
            "message_params": {"reason": "owner_not_configured"},
        }
    if requester != owner:
        raise HTTPException(403, "TV subscription RSS is restricted to the configured owner")
    try:
        settings = get_settings()
    except ConfigurationError:
        return {
            "status": "unavailable",
            "message_key": "tv_subscription.rss_unavailable",
            "message_params": {"reason": "acquisition_configuration_unavailable"},
        }
    return await ensure_tv_subscription_rss(
        settings,
        imdb_id=request.imdb_id,
        release_title=request.release_title,
        phase=request.phase,
        feed_fingerprint=request.feed_fingerprint,
    )
