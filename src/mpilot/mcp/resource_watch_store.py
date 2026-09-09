from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from mpilot.core.json_store import LockedJsonStore
from mpilot.mcp.acquisition_notifications import default_watch_store_path


WEEK_SECONDS = 604800
_CLAIM_LEASE_SECONDS = 15 * 60
_RETRY_SECONDS = 60 * 60
_IMDB_ID_RE = re.compile(r"^tt\d{6,12}$", flags=re.IGNORECASE)
_FINISH_OUTCOMES = {"empty", "error", "notified", "send_error"}


def default_resource_watch_store_path() -> Path:
    configured = os.getenv("MPILOT_RESOURCE_WATCH_STORE_PATH", "").strip()
    if configured:
        return Path(configured).expanduser()
    return default_watch_store_path().with_name("resource-watches.json")


class ResourceWatchStore(LockedJsonStore):
    def add(
        self,
        *,
        imdb_id: str,
        title: str,
        requester_id: str,
        notification_target: str,
        notification_language: str = "en",
        now: float | None = None,
    ) -> dict[str, Any]:
        normalized_imdb_id = _normalize_imdb_id(imdb_id)
        normalized_requester_id = _required_one_line(requester_id, "requester_id")
        normalized_target = _required_one_line(
            notification_target, "notification_target"
        )
        normalized_title = str(title).strip() or normalized_imdb_id
        normalized_language = str(notification_language).strip() or "en"
        current_time = _now(now)

        with self._store_lock():
            payload = self._read()
            for watch in payload["watches"]:
                if (
                    watch.get("status") == "active"
                    and watch.get("imdb_id") == normalized_imdb_id
                    and watch.get("requester_id") == normalized_requester_id
                ):
                    watch.update(
                        {
                            "title": normalized_title,
                            "notification_target": normalized_target,
                            "notification_language": normalized_language,
                        }
                    )
                    self._write(payload)
                    return dict(watch)

            watch = {
                "watch_id": str(uuid.uuid4()),
                "imdb_id": normalized_imdb_id,
                "title": normalized_title,
                "requester_id": normalized_requester_id,
                "notification_target": normalized_target,
                "notification_language": normalized_language,
                "status": "active",
                "next_check_at": current_time + WEEK_SECONDS,
                "claim_token": None,
                "lease_until": None,
            }
            payload["watches"].append(watch)
            self._write(payload)
            return dict(watch)

    def list_for(self, requester_id: str) -> list[dict[str, Any]]:
        normalized_requester_id = _required_one_line(requester_id, "requester_id")
        with self._store_lock():
            return [
                dict(watch)
                for watch in self._read()["watches"]
                if watch.get("status") == "active"
                and watch.get("requester_id") == normalized_requester_id
            ]

    def cancel(self, *, imdb_id: str, requester_id: str) -> bool:
        normalized_imdb_id = _normalize_imdb_id(imdb_id)
        normalized_requester_id = _required_one_line(requester_id, "requester_id")
        with self._store_lock():
            payload = self._read()
            for watch in payload["watches"]:
                if (
                    watch.get("status") == "active"
                    and watch.get("imdb_id") == normalized_imdb_id
                    and watch.get("requester_id") == normalized_requester_id
                ):
                    watch.update(
                        {
                            "status": "cancelled",
                            "claim_token": None,
                            "lease_until": None,
                        }
                    )
                    self._write(payload)
                    return True
            return False

    def claim_due(
        self, *, now: float | None = None, limit: int = 1
    ) -> list[dict[str, Any]]:
        if limit < 1:
            return []
        current_time = _now(now)
        claimed: list[dict[str, Any]] = []
        with self._store_lock():
            payload = self._read()
            for watch in payload["watches"]:
                if watch.get("status") != "active":
                    continue
                if (
                    _number(watch.get("next_check_at"), default=float("inf"))
                    > current_time
                ):
                    continue
                lease_until = _number(watch.get("lease_until"), default=0.0)
                if watch.get("claim_token") and lease_until > current_time:
                    continue
                watch["claim_token"] = str(uuid.uuid4())
                watch["lease_until"] = current_time + _CLAIM_LEASE_SECONDS
                claimed.append(dict(watch))
                if len(claimed) >= limit:
                    break
            if claimed:
                self._write(payload)
        return claimed

    def finish(
        self,
        *,
        watch_id: str,
        claim_token: str,
        outcome: str,
        now: float | None = None,
    ) -> None:
        if outcome not in _FINISH_OUTCOMES:
            raise ValueError(f"unsupported resource watch outcome: {outcome}")
        normalized_watch_id = _required_one_line(watch_id, "watch_id")
        normalized_claim_token = _required_one_line(claim_token, "claim_token")
        current_time = _now(now)

        with self._store_lock():
            payload = self._read()
            for watch in payload["watches"]:
                if watch.get("watch_id") != normalized_watch_id:
                    continue
                if (
                    watch.get("status") != "active"
                    or watch.get("claim_token") != normalized_claim_token
                ):
                    return
                if _number(watch.get("lease_until"), default=0.0) <= current_time:
                    return
                watch["claim_token"] = None
                watch["lease_until"] = None
                if outcome == "notified":
                    watch["status"] = "notified"
                    watch["next_check_at"] = None
                elif outcome == "empty":
                    watch["next_check_at"] = current_time + WEEK_SECONDS
                else:
                    watch["next_check_at"] = current_time + _RETRY_SECONDS
                self._write(payload)
                return

    def is_claim_active(self, watch_id: str, claim_token: str) -> bool:
        if not str(watch_id).strip() or not str(claim_token).strip():
            return False
        current_time = time.time()
        with self._store_lock():
            return any(
                watch.get("watch_id") == watch_id
                and watch.get("status") == "active"
                and watch.get("claim_token") == claim_token
                and _number(watch.get("lease_until"), default=0.0) > current_time
                for watch in self._read()["watches"]
            )


def _normalize_imdb_id(value: str) -> str:
    normalized = str(value).strip().lower()
    if not _IMDB_ID_RE.fullmatch(normalized):
        raise ValueError("imdb_id must match tt followed by 6 to 12 digits")
    return normalized


def _required_one_line(value: str, field: str) -> str:
    if value is None:
        raise ValueError(f"{field} must not be empty")
    normalized = str(value).strip()
    if not normalized:
        raise ValueError(f"{field} must not be empty")
    if "\n" in normalized or "\r" in normalized:
        raise ValueError(f"{field} must be one line")
    return normalized


def _now(value: float | None) -> float:
    return time.time() if value is None else float(value)


def _number(value: Any, *, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default
