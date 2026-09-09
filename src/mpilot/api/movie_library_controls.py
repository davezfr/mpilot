from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from mpilot.api.auth import bind_requester
from mpilot.acquisition.config import get_settings
from mpilot.acquisition.exceptions import UpstreamServiceError
from mpilot.acquisition.services.movie_library_controls import library_options, move_library

router = APIRouter()


def _requester(request, requester_id):
    value = bind_requester(request, requester_id)
    if not value:
        raise HTTPException(403, "Requester identity is required")
    return value


@router.get("/movie-library/downloads/{info_hash}/options", tags=["acquisition"], operation_id="acquisition_movie_library_options")
async def movie_library_options(info_hash: str, request: Request, requester_id: str):
    try:
        return library_options(get_settings(), info_hash=info_hash,
                               requester_id=_requester(request, requester_id))
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/movie-library/moves/{token}", tags=["acquisition"], operation_id="acquisition_movie_library_move")
async def movie_library_move(token: str, request: Request, requester_id: str):
    try:
        return await move_library(get_settings(), token=token,
                                  requester_id=_requester(request, requester_id))
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except UpstreamServiceError as exc:
        raise HTTPException(502, str(exc)) from exc
