from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException

from mpilot.acquisition.config import get_settings
from mpilot.acquisition.exceptions import ConfigurationError, UpstreamServiceError
from mpilot.acquisition.models import ProwlarrIndexer
from mpilot.acquisition.services.prowlarr import list_prowlarr_indexers
from mpilot.acquisition.services.telemetry import search_phase, track_search_request


logger = logging.getLogger("mpilot.acquisition.api.prowlarr-indexers")
router = APIRouter()


@router.get(
    "/prowlarr/indexers",
    response_model=list[ProwlarrIndexer],
    operation_id="acquisition_list_indexers",
    summary="List configured Prowlarr indexers",
    tags=["acquisition"],
)
@track_search_request("prowlarr_indexers")
async def prowlarr_indexers() -> list[ProwlarrIndexer]:
    try:
        settings = get_settings()
        with search_phase("indexer"):
            return await list_prowlarr_indexers(settings)
    except ConfigurationError as exc:
        logger.error("Configuration error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except UpstreamServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
