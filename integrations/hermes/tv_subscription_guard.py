"""Trusted chat input and result projection for the Hermes Qbot profile guard."""

from collections import OrderedDict
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic
from typing import Any


TOOL_NAMES = frozenset({
    "mcp__mpilot__qbot_tv_subscription",
    "mcp_mpilot_qbot_tv_subscription",
})
OFFER_KEY = "tv_subscription_offer"
OFFER_TTL_SECONDS = 300
_MAX_SESSIONS = 128


@dataclass
class _Turn:
    turn_id: str
    previous_offer: tuple[dict[str, Any], float] | None = None
    offers: dict[str, tuple[dict[str, Any], float]] = field(default_factory=dict)

    def previous_query_id(self) -> str | None:
        if self.previous_offer and not self.offers:
            offer, offered_at = self.previous_offer
            if monotonic() - offered_at <= OFFER_TTL_SECONDS:
                return offer["query_id"]
        return None


class SubscriptionOffers:
    """Track the subscription offered in the immediately preceding private turn."""

    def __init__(self) -> None:
        self._turns: OrderedDict[tuple[str, str], _Turn] = OrderedDict()
        self._lock = Lock()

    def begin_turn(self, session_id: str, requester_id: str, turn_id: str) -> None:
        if not session_id or not requester_id or not turn_id:
            return
        scope = session_id, requester_id
        with self._lock:
            previous = self._turns.get(scope)
            if previous is not None and previous.turn_id == turn_id:
                return
            offer = None
            if previous is not None and len(previous.offers) == 1:
                offer = next(iter(previous.offers.values()))
            self._turns[scope] = _Turn(turn_id, offer)
            self._turns.move_to_end(scope)
            if len(self._turns) > _MAX_SESSIONS:
                self._turns.popitem(last=False)

    def record_result(
        self,
        session_id: str,
        requester_id: str,
        turn_id: str,
        result: dict[str, Any],
    ) -> None:
        offer = _subscription_offer(result)
        if offer is None:
            return
        with self._lock:
            turn = self._turns.get((session_id, requester_id))
            if turn is not None and turn.turn_id == turn_id:
                turn.offers[offer["imdb_id"]] = (dict(offer), monotonic())

    def current_offer(self, session_id: str, requester_id: str, turn_id: str) -> dict[str, Any] | None:
        with self._lock:
            turn = self._turns.get((session_id, requester_id))
            if turn is not None and turn.turn_id == turn_id and len(turn.offers) == 1:
                offer, offered_at = next(iter(turn.offers.values()))
                if monotonic() - offered_at <= OFFER_TTL_SECONDS:
                    return dict(offer)
        return None

    def previous_query_id(self, session_id: str, requester_id: str, turn_id: str) -> str | None:
        with self._lock:
            turn = self._turns.get((session_id, requester_id))
            if turn is not None and turn.turn_id == turn_id:
                return turn.previous_query_id()
        return None

    def guard_tool_call(
        self,
        tool_name: str,
        args: dict[str, Any] | None,
        *,
        event: Any,
        platform: str,
        actor_id: str,
        user_id: str,
        session_id: str,
        requester_id: str | None,
        turn_id: str,
    ) -> dict[str, Any] | None:
        if tool_name not in TOOL_NAMES:
            return None
        denied = {"action": "block", "message": "QBOT needs a direct text request from this private chat."}
        if not requester_id:
            return denied
        if platform == "telegram" and requester_id != f"telegram:{user_id}":
            return denied
        if platform == "bluebubbles" and not requester_id.startswith("imessage:"):
            return denied
        text = trusted_turn_text(event, platform=platform, actor_id=actor_id, user_id=user_id)
        if text is None:
            return denied

        with self._lock:
            turn = self._turns.get((session_id, requester_id))
            if turn is None or turn.turn_id != turn_id:
                return denied
            query_id = turn.previous_query_id() if args and args.get("query_id") is not None else None

        # Hermes merges these fields into the model call. Setting query_id to
        # None clears any untrusted field when there is no usable offer.
        return {
            "action": "modify",
            "args": {"user_message": text, "requester_id": requester_id, "query_id": query_id},
        }


def trusted_turn_text(
    event: Any,
    *,
    platform: str,
    actor_id: str,
    user_id: str,
) -> str | None:
    """Read the current authenticated gateway event, before prompt enrichment."""
    source = getattr(event, "source", None)
    source_platform = getattr(source, "platform", None)
    message_type = getattr(event, "message_type", None)
    if (
        platform not in {"telegram", "bluebubbles"}
        or getattr(source_platform, "value", source_platform) != platform
        or getattr(source, "chat_type", None) != "dm"
        or not actor_id
        or actor_id != user_id
        or getattr(source, "user_id", None) != actor_id
        or getattr(event, "user_id", None) not in {None, actor_id}
        or not getattr(event, "message_id", None)
        or getattr(event, "internal", False)
        or getattr(event, "inherit_channel_pin", False)
        or getattr(source, "is_bot", False)
        or getattr(source, "delivered_via_upstream_relay", False)
        or getattr(message_type, "value", message_type) != "text"
    ):
        return None

    text = getattr(event, "text", None)
    if not isinstance(text, str) or not text.strip():
        return None
    if platform == "telegram":
        message = getattr(event, "raw_message", None)
        if (
            getattr(message, "text", None) != text
            or getattr(message, "forward_origin", None)
            or getattr(message, "is_automatic_forward", False)
        ):
            return None
    return text


def preserve_offer(
    result: dict[str, Any],
    projected: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Keep the independent subscription offer alongside an existing host projection."""
    offer = _subscription_offer(result)
    if projected is None or offer is None:
        return projected
    return {**projected, OFFER_KEY: offer}


def _subscription_offer(result: dict[str, Any]) -> dict[str, Any] | None:
    offer = result.get(OFFER_KEY)
    if isinstance(offer, dict) and all(
        isinstance(offer.get(key), str) and offer[key].strip()
        for key in ("query_id", "imdb_id", "title", "question_key")
    ):
        return offer
    return None
