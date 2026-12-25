"""Resolve a subtitle model once at creation, or when recovering a legacy job."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

DEFAULT_MODEL_ROUTE = "route:luna-latest"
RETIRED_CODEX_MODEL = "gpt-5.4-mini"


def configured_model() -> str:
    for key in ("MPILOT_SUBTITLE_MODEL", "BABELARR_MODEL", "SUBTRANS_MODEL"):
        value = os.getenv(key, "").strip()
        if value:
            return value
    return DEFAULT_MODEL_ROUTE


def resolve_model_route(model: Optional[str], backend: Optional[str]) -> str:
    if model is not None and not isinstance(model, str):
        raise ValueError("Invalid subtitle model")
    model = (model or "").strip() or configured_model()
    if backend == "codex-cli" and model.casefold() == RETIRED_CODEX_MODEL:
        model = DEFAULT_MODEL_ROUTE
    if backend == "fake" and model == DEFAULT_MODEL_ROUTE:
        return "fake"
    if not model.startswith("route:"):
        return model
    alias = model.removeprefix("route:")
    table = Path(os.environ.get(
        "MPILOT_SUBTITLE_MODEL_ROUTES_FILE",
        str(Path.home() / ".local/share/model-routing/routes.json"),
    )).expanduser()
    try:
        registry = json.loads(table.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("Subtitle model routing table is unavailable or invalid") from exc
    route = registry.get(alias) if isinstance(registry, dict) else None
    if not isinstance(route, dict):
        raise ValueError(f"Unknown subtitle model route: {alias}")
    target = route.get("model")
    if (route.get("provider") != backend or not isinstance(target, str)
            or not target.strip() or target != target.strip() or target.startswith("route:")
            or (backend == "codex-cli" and target.casefold() == RETIRED_CODEX_MODEL)):
        raise ValueError(f"Invalid subtitle model route for {backend}: {alias}")
    return target
