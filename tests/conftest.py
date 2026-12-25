"""Keep subtitle tests independent of the operator's personal routing table."""
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated_subtitle_routes(request, monkeypatch):
    if request.path.parent.name in {"mcp", "subtitles"}:
        monkeypatch.setenv("MPILOT_SUBTITLE_MODEL_ROUTES_FILE", str(Path(__file__).with_name("subtitle-routes.json")))
