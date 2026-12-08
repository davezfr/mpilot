import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


PATH = Path(__file__).resolve().parents[2] / "integrations/hermes/tv_subscription_guard.py"
SPEC = importlib.util.spec_from_file_location("hermes_tv_subscription_guard", PATH)
guard = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = guard
SPEC.loader.exec_module(guard)

TOOL = "mcp__mpilot__qbot_tv_subscription"
OWNER = "telegram:123"
OFFER = {
    "tv_subscription_offer": {
        "query_id": "offered-query",
        "imdb_id": "tt1234567",
        "title": "TV Example",
        "question_key": "offer_tv_subscription",
    },
}


def event(text, *, platform="telegram", chat_type="dm", actor="123"):
    return SimpleNamespace(
        text=text,
        message_type=SimpleNamespace(value="text"),
        message_id="current-message",
        source=SimpleNamespace(platform=SimpleNamespace(value=platform), chat_type=chat_type, user_id=actor),
        raw_message=SimpleNamespace(text=text),
    )


def invoke(offers, incoming, *, args=None, tool=TOOL, session="private-chat", requester=OWNER,
           turn="reply", actor="123", user_id="123", platform="telegram"):
    return offers.guard_tool_call(
        tool, args, event=incoming, session_id=session, turn_id=turn,
        platform=platform, actor_id=actor, user_id=user_id, requester_id=requester,
    )


@pytest.fixture
def offers():
    store = guard.SubscriptionOffers()
    store.begin_turn("private-chat", OWNER, "search")
    store.record_result("private-chat", OWNER, "search", OFFER)
    store.begin_turn("private-chat", OWNER, "reply")
    return store


def test_fresh_followup_replaces_model_query_and_identity(offers):
    args = {"query_id": "unrelated", "requester_id": "telegram:456", "user_message": "订阅其他剧"}
    for tool in guard.TOOL_NAMES:
        assert invoke(offers, event("订阅这部剧"), args=args, tool=tool) == {
            "action": "modify",
            "args": {"query_id": "offered-query", "requester_id": OWNER, "user_message": "订阅这部剧"},
        }


def test_current_offer_and_previous_query_are_scoped_to_their_turn():
    offers = guard.SubscriptionOffers()
    offers.begin_turn("private-chat", OWNER, "search")
    offers.record_result("private-chat", OWNER, "search", OFFER)
    assert offers.current_offer("private-chat", OWNER, "search") == OFFER["tv_subscription_offer"]
    assert offers.previous_query_id("private-chat", OWNER, "search") is None
    offers.begin_turn("private-chat", OWNER, "reply")
    assert offers.current_offer("private-chat", OWNER, "search") is None
    assert offers.current_offer("private-chat", OWNER, "reply") is None
    assert offers.previous_query_id("private-chat", OWNER, "reply") == "offered-query"


def test_raw_refusal_reaches_backend_and_cannot_be_substituted(offers):
    assert invoke(offers, event("不要订阅"), args={"user_message": "订阅这部剧"})["args"] == {
        "query_id": None, "requester_id": OWNER, "user_message": "不要订阅",
    }


def test_direct_imessage_request_is_bound_to_runtime_requester():
    offers = guard.SubscriptionOffers()
    requester = "imessage:scoped-owner"
    offers.begin_turn("private-chat", requester, "reply")
    incoming = event("订阅 TV Example", platform="bluebubbles")
    assert invoke(offers, incoming, requester=requester, platform="bluebubbles")["args"] == {
        "query_id": None, "requester_id": requester, "user_message": "订阅 TV Example",
    }


@pytest.mark.parametrize("change", ["forward", "merged", "synthetic", "relay", "bot", "attachment"])
def test_non_native_text_cannot_authorize(offers, change):
    incoming = event("订阅这部剧")
    if change == "forward":
        incoming.raw_message.forward_origin = object()
    elif change == "merged":
        incoming.text += "\n不用了"
    elif change == "synthetic":
        incoming.internal = True
    elif change == "relay":
        incoming.source.delivered_via_upstream_relay = True
    elif change == "bot":
        incoming.source.is_bot = True
    else:
        incoming.message_type.value = "photo"
    assert invoke(offers, incoming)["action"] == "block"


def test_group_actor_mismatch_and_missing_event_are_blocked(offers):
    assert invoke(offers, event("订阅", chat_type="group"))["action"] == "block"
    assert invoke(offers, event("订阅", actor="456"), actor="456")["action"] == "block"
    assert invoke(offers, event("订阅", actor="456"), actor="456", user_id="456")["action"] == "block"
    assert invoke(offers, None)["action"] == "block"
    assert invoke(offers, event("订阅"), turn="old-turn")["action"] == "block"
    assert invoke(offers, None, tool="mcp__mpilot__acquisition_handle") is None


def test_offer_cannot_follow_owner_into_another_session_or_pass_to_another_owner(offers):
    offers.begin_turn("other-chat", OWNER, "reply")
    other_owner = "telegram:456"
    offers.begin_turn("private-chat", other_owner, "reply")
    assert invoke(offers, event("订阅"), args={"query_id": "offered-query"}, session="other-chat")["args"][
        "query_id"
    ] is None
    assert invoke(
        offers, event("订阅", actor="456"), args={"query_id": "offered-query"},
        requester=other_owner, user_id="456", actor="456",
    )["args"]["query_id"] is None


def test_offer_expires_even_on_immediate_reply(monkeypatch):
    monkeypatch.setattr(guard, "monotonic", lambda: 10.0)
    offers = guard.SubscriptionOffers()
    offers.begin_turn("private-chat", OWNER, "search")
    offers.record_result("private-chat", OWNER, "search", OFFER)
    offers.begin_turn("private-chat", OWNER, "reply")
    monkeypatch.setattr(guard, "monotonic", lambda: 10 + guard.OFFER_TTL_SECONDS + 1)
    assert invoke(offers, event("subscribe"), args={"query_id": "offered-query"})["args"]["query_id"] is None


def test_intervening_turn_expires_offer_and_late_result_cannot_restore_it(offers):
    offers.record_result("private-chat", OWNER, "search", OFFER)
    offers.begin_turn("private-chat", OWNER, "unrelated-request")
    offers.begin_turn("private-chat", OWNER, "final-reply")
    assert invoke(
        offers, event("abonne-moi"), args={"query_id": "offered-query"}, turn="final-reply",
    )["args"]["query_id"] is None


def test_multiple_shows_are_ambiguous():
    offers = guard.SubscriptionOffers()
    offers.begin_turn("private-chat", OWNER, "search")
    offers.record_result("private-chat", OWNER, "search", OFFER)
    offers.record_result("private-chat", OWNER, "search", {
        "tv_subscription_offer": {**OFFER["tv_subscription_offer"], "imdb_id": "tt1234568"},
    })
    offers.begin_turn("private-chat", OWNER, "reply")
    assert invoke(offers, event("订阅"), args={"query_id": "offered-query"})["args"]["query_id"] is None


def test_projection_preserves_the_offer_without_changing_the_other_action():
    projected = {"action": "no_eligible_version", "message_key": "no_verified_1080p_release"}
    result = {"action": "show_results", **OFFER}
    assert guard.preserve_offer(result, projected) == {**projected, **OFFER}
    assert "tv_subscription_offer" not in projected
    assert guard.preserve_offer(result, None) is None
    assert guard.preserve_offer({"tv_subscription_offer": {}}, projected) is projected
