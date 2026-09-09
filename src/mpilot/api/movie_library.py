from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from mpilot.api.auth import bind_requester
from mpilot.acquisition.config import get_settings
from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.services.movie_library import (
    MovieLibraryStore,
    owned_movie_snapshot,
    route_movie,
    routing_enabled,
)
from mpilot.acquisition.services.movie_theme_metadata import fetch_movie_theme_metadata

router = APIRouter()


class PrepareMovieLibraryRequest(BaseModel):
    query_id: str = Field(min_length=1, max_length=128)
    requester_id: str | None = None


class ClassifyMovieLibraryRequest(BaseModel):
    evidence_token: str = Field(min_length=1, max_length=128)
    requester_id: str | None = None
    outcome: Literal["primary", "non_primary", "unknown"]
    rationale: str = Field(min_length=1, max_length=4000)
    evidence_quotes: list[str] = Field(default_factory=list, max_length=20)


def _requester(http_request: Request, requester_id: str | None, settings) -> str:
    effective = bind_requester(http_request, requester_id)
    if not routing_enabled(settings):
        raise HTTPException(409, "Movie library routing is disabled")
    if not effective:
        raise HTTPException(400, "requester_id is required")
    return effective


@router.post(
    "/movie-library/prepare",
    operation_id="acquisition_prepare_movie_library",
    tags=["acquisition"],
)
async def prepare_movie_library(
    request: PrepareMovieLibraryRequest, http_request: Request
) -> dict:
    settings = get_settings()
    requester = _requester(http_request, request.requester_id, settings)
    try:
        snapshot = owned_movie_snapshot(settings, request.query_id, requester)
        imdb_id = snapshot.request["imdb_id"]
        try:
            evidence = await fetch_movie_theme_metadata(imdb_id, settings)
        except UpstreamServiceError:
            evidence = {
                "imdb_id": imdb_id,
                "media_type": "movie",
                "status": "upstream_error",
                "plots": [],
            }
        # Preserve failure versus absence; neither permits a public route.
        if evidence.get("status") == "available" and (
            evidence.get("imdb_id") != imdb_id or evidence.get("media_type") != "movie"
        ):
            evidence = {
                "imdb_id": imdb_id,
                "status": "identity_unverified",
                "plots": [],
            }
        return MovieLibraryStore(settings).prepare(
            query_id=request.query_id,
            requester_id=requester,
            imdb_id=imdb_id,
            evidence=evidence,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post(
    "/movie-library/classify",
    operation_id="acquisition_classify_movie_library",
    tags=["acquisition"],
)
async def classify_movie_library(
    request: ClassifyMovieLibraryRequest, http_request: Request
) -> dict:
    settings = get_settings()
    requester = _requester(http_request, request.requester_id, settings)
    try:
        record = MovieLibraryStore(settings).classify(
            settings,
            evidence_token=request.evidence_token,
            requester_id=requester,
            outcome=request.outcome,
            rationale=request.rationale,
            evidence_quotes=request.evidence_quotes,
        )
        _, route = route_movie(
            settings, requester_id=requester, imdb_id=record["imdb_id"], title=""
        )
        return {
            "imdb_id": record["imdb_id"],
            "outcome": record["outcome"],
            "library_route": route.model_dump(),
        }
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
