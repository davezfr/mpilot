"""Opt-in movie availability monitoring using the existing acquisition workflow."""
from __future__ import annotations

import asyncio
from typing import Any

from mpilot.acquisition.client import get_acquisition_client
from mpilot.core.targets import looks_like_hermes_target, resolve_notification_target
from mpilot.mcp.acquisition_notifications import send_hermes_message
from mpilot.mcp.resource_watch_store import ResourceWatchStore, default_resource_watch_store_path


def offer_resource_watch(payload: dict[str, Any]) -> dict[str, Any]:
    if (payload.get("snapshot_status") == "complementary_empty"
            and payload.get("media_type") == "movie"
            and payload.get("imdb_id") and not payload.get("results")):
        payload = dict(payload)
        payload["resource_watch_offer"] = {
            "question_key": "ask_to_monitor_movie_weekly",
            "query_id": payload["query_id"],
            "imdb_id": payload["imdb_id"],
            "interval_days": 7,
            "requires_user_confirmation": True,
            "tool": "acquisition_monitor_movie",
        }
        payload["agent_clarify"] = {
            "question_key": "ask_to_monitor_movie_weekly",
            "question_icon": "❓",
            "choices": ["✅", "❌"],
            "response_mapping": [
                {"choice": "✅", "response": "✅", "action": "monitor_movie",
                 "query_id": payload["query_id"], "confirmed": True},
                {"choice": "❌", "response": "❌", "action": "decline_movie_monitor"},
            ],
        }
    return payload


def _requester(client: Any, requester_id: str) -> str:
    requester = client._bound_requester_id(requester_id)
    if not requester:
        raise ValueError("requester_id is required")
    return requester


def monitorable_snapshot(snapshot: dict[str, Any]) -> bool:
    context = snapshot.get("request", {})
    entries = snapshot.get("snapshots") or []
    return bool(
        snapshot.get("status") == "complementary_empty"
        and context.get("media_type") == "movie"
        and context.get("canonical_title") and context.get("imdb_id")
        and context.get("requester_id")
        and entries and not any(entry.get("results") for entry in entries)
    )


async def register_movie_watch(
    client: Any, store: ResourceWatchStore, *, query_id: str,
    requester_id: str, confirmed: bool, notification_target: str | None = None,
    notification_language: str = "en",
) -> dict[str, Any]:
    if not confirmed:
        return {"status": "confirmation_required", "message_key": "ask_to_monitor_movie_weekly"}
    requester = _requester(client, requester_id)
    snapshot = await client.get_query_snapshot(query_id)
    context = snapshot.get("request", {})
    if context.get("requester_id") != requester:
        raise ValueError("Query does not belong to the requester")
    if not monitorable_snapshot(snapshot):
        raise ValueError("Monitoring requires a confirmed movie with an empty completed resource search")
    target = resolve_notification_target(notification_target, requester)
    if not looks_like_hermes_target(target):
        raise ValueError("A valid requester notification target is required")
    # Telegram subscriptions notify the original user privately, never another
    # conversation selected by a model (including a debug mirror or group).
    telegram_user = requester.removeprefix("telegram:")
    if telegram_user.isdigit() and target != f"telegram:{telegram_user}":
        raise ValueError("Notification target must be the original Telegram requester")
    watch = store.add(
        imdb_id=context.get("imdb_id", ""), title=context["canonical_title"],
        requester_id=requester, notification_target=target,
        notification_language=notification_language,
    )
    return {"status": "success", "message_key": "movie_monitoring_enabled",
            "watch": public_watch(watch), "interval_days": 7}


def public_watch(watch: dict[str, Any]) -> dict[str, Any]:
    return {key: watch[key] for key in
            ("imdb_id", "title", "status", "next_check_at") if key in watch}


class ResourceAvailabilityNotifier:
    def __init__(self, *, store: ResourceWatchStore, client: Any, send_message: Any) -> None:
        self.store, self.client, self.send_message = store, client, send_message

    @classmethod
    def from_env(cls) -> ResourceAvailabilityNotifier:
        return cls(store=ResourceWatchStore(default_resource_watch_store_path()),
                   client=get_acquisition_client(), send_message=send_hermes_message)

    async def poll_once(self) -> dict[str, int]:
        counts = {"checked": 0, "notified": 0, "errors": 0}
        for watch in self.store.claim_due():
            outcome = "error"
            try:
                # Bound the entire operation below the persistent claim lease.
                async with asyncio.timeout(120):
                    payload = await self.client.handle(
                        user_message=watch["imdb_id"], user_id=watch["requester_id"], mode="manual")
                    if payload.get("action") == "complementary_search":
                        payload = await self.client.complementary_search(payload["query_id"])
                    counts["checked"] += 1
                    if payload.get("imdb_id") != watch["imdb_id"]:
                        raise ValueError("Search did not resolve the monitored IMDb movie")
                    if payload.get("media_type") != "movie":
                        raise ValueError("Search did not resolve a movie")
                    results = payload.get("results")
                    if results and payload.get("snapshot_status") in {"imdb_ready", "complementary_ready"}:
                        if self.store.is_claim_active(watch["watch_id"], watch["claim_token"]):
                            outcome = "send_error"
                            await self.send_message(watch["notification_target"], _available_message(watch))
                            counts["notified"] += 1
                            outcome = "notified"
                    elif payload.get("snapshot_status") in {"imdb_ready", "complementary_empty"} and results == []:
                        outcome = "empty"
                    else:
                        raise ValueError("Resource search did not complete")
            except Exception:
                counts["errors"] += 1
            finally:
                self.store.finish(watch_id=watch["watch_id"], claim_token=watch["claim_token"], outcome=outcome)
        return counts


def _available_message(watch: dict[str, Any]) -> str:
    title = watch["title"]
    url = f"https://www.imdb.com/title/{watch['imdb_id']}/"
    language = watch.get("notification_language", "en").casefold()
    if language.startswith("zh") or language in {"chinese", "cn"}:
        return f"🎬 你监控的《{title}》搜到资源了！\n{url}\n回复此 IMDb 链接可查看最新资源并选择下载。本次监控已结束。"
    if language.startswith("fr") or language == "french":
        return f"🎬 Une ressource a été trouvée pour {title} !\n{url}\nRenvoyez ce lien IMDb pour consulter les ressources et choisir un téléchargement. La surveillance est terminée."
    return f"🎬 A release was found for {title}!\n{url}\nSend this IMDb link to see current releases and choose a download. Monitoring has ended."
