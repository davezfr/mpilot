"""Shared acquisition response and quality settings policies."""

from __future__ import annotations

from mpilot.acquisition.config import Settings
from mpilot.acquisition.domain.quality import DEFAULT_QUALITY_PREFERENCES, QualityPreferences


DEFAULT_MANUAL_RESULT_LIMIT = 4
MAX_MANUAL_RESULT_LIMIT = 10


def preferences(settings: Settings) -> QualityPreferences:
    prefs = getattr(settings, "quality_preferences", None)
    if prefs is not None:
        return prefs
    return QualityPreferences(
        resolution=getattr(settings, "prefer_resolution", DEFAULT_QUALITY_PREFERENCES.resolution),
        source=getattr(settings, "prefer_source", DEFAULT_QUALITY_PREFERENCES.source),
        codec=getattr(settings, "prefer_codec", DEFAULT_QUALITY_PREFERENCES.codec),
        min_seeders=getattr(settings, "min_seeders", DEFAULT_QUALITY_PREFERENCES.min_seeders),
    )


def manual_result_limit(settings: Settings) -> int:
    value = getattr(settings, "manual_result_limit", DEFAULT_MANUAL_RESULT_LIMIT)
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MANUAL_RESULT_LIMIT
    if limit < 1:
        return DEFAULT_MANUAL_RESULT_LIMIT
    return min(limit, MAX_MANUAL_RESULT_LIMIT)


__all__ = [
    "DEFAULT_MANUAL_RESULT_LIMIT",
    "MAX_MANUAL_RESULT_LIMIT",
    "manual_result_limit",
    "preferences",
]
