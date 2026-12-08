import asyncio
import json

import httpx
import pytest

from mpilot.acquisition.client import AcquisitionApiClient
from mpilot.acquisition.domain.quality import extract_imdb_id
from mpilot.mcp import tv_subscription as tv


OWNER = "telegram:123"
IMESSAGE_OWNER = "imessage:" + "a" * 32
OTHER_IMESSAGE = "imessage:" + "b" * 32
IMDB = "tt14688458"
FEED_FINGERPRINT = "a" * 64
IDENTITY = {"media_type": "tv", "imdb_id": IMDB}
RESOLVED = {**IDENTITY, "action": "confirm_tv", "media_title": "Silo", "query_id": "query-silo"}


class Fixture:
    def __init__(self):
        self.calls = []
        self.saved = False
        self.activated = False
        self.phase_error = None
        self.responses = {}
        self.snapshot_owner = OWNER
        self.requester_id = None

    def _bound_requester_id(self, requester_id):
        return requester_id

    async def handle(self, *, user_message, user_id, mode):
        assert user_id == OWNER and mode == "manual"
        self.calls.append(("handle", user_message))
        return self.responses.get(user_message, RESOLVED)

    async def get_query_snapshot(self, query_id):
        assert query_id == "query-silo"
        return {"request": {**IDENTITY, "canonical_title": "Silo", "requester_id": self.snapshot_owner}}

    async def inspect(self, imdb_id):
        assert imdb_id == IMDB
        self.calls.append("inspect")
        return {"status": "subscribed" if self.saved else "found", "release_title": "Silo",
                "show_id": "15919", "feed_fingerprint": FEED_FINGERPRINT}

    async def subscribe(self, imdb_id, show_id, *, feed_fingerprint):
        assert (imdb_id, show_id) == (IMDB, "15919")
        assert feed_fingerprint == FEED_FINGERPRINT
        self.calls.append("save")
        self.saved = True
        return {"status": "subscribed", "release_title": "Silo", "show_id": "15919",
                "feed_fingerprint": FEED_FINGERPRINT}

    async def ensure_tv_subscription_rss(self, *, imdb_id, release_title, requester_id, phase, feed_fingerprint):
        assert (imdb_id, release_title, requester_id) == (IMDB, "Silo", OWNER)
        assert feed_fingerprint == FEED_FINGERPRINT
        self.calls.append(phase)
        if self.phase_error == phase:
            return {"status": "backlog", "message_params": {"matching_count": 2}}
        if phase == "activate":
            assert self.saved
            self.activated = True
        return {"status": "active" if self.activated else "ready"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def flow(monkeypatch, tmp_path):
    sim = Fixture()
    store = tv.SubscriptionStore(tmp_path / "tv-subscriptions.json")
    monkeypatch.setenv("MPILOT_TV_RSS_OWNER_REQUESTER_ID", OWNER)
    monkeypatch.delenv("MPILOT_TV_RSS_IMESSAGE_OWNER_REQUESTER_ID", raising=False)
    monkeypatch.setattr(tv.EpisodeFeedSubscription, "from_env", lambda: sim)
    monkeypatch.setattr(tv, "get_acquisition_client", lambda: sim)
    monkeypatch.setattr(tv, "_store", lambda: store)
    return sim, store


@pytest.mark.anyio
async def test_named_subscription_is_verified_and_idempotent(flow):
    sim, store = flow
    result = await tv.qbot_tv_subscription("请帮我订阅《Silo》", OWNER)
    assert result["status"] == "active"
    assert sim.calls == [("handle", "Silo"), "inspect", "preflight", "save", "activate"]
    # A new store instance simulates persistence across MCP restarts.
    assert tv.SubscriptionStore(store.path).already_active(OWNER, IMDB)
    result = await tv.qbot_tv_subscription("Subscribe to Silo", OWNER)
    assert result["status"] == "active"
    assert sim.calls.count("save") == 1


@pytest.mark.anyio
async def test_preflight_failure_and_partial_failure_can_retry(flow):
    sim, _ = flow
    sim.phase_error = "preflight"
    blocked = await tv.qbot_tv_subscription("订阅Silo", OWNER)
    assert blocked["status"] == "rss_backlog" and blocked["episodefeed_saved"] is False
    assert "save" not in sim.calls
    sim.phase_error = "activate"
    partial = await tv.qbot_tv_subscription("订阅Silo", OWNER)
    assert partial["status"] == "rss_backlog" and partial["episodefeed_saved"] is True
    assert partial["message_params"]["matching_count"] == 2
    sim.phase_error = None
    assert (await tv.qbot_tv_subscription("订阅Silo", OWNER))["status"] == "active"
    assert sim.calls.count("save") == 1


@pytest.mark.anyio
async def test_normal_lookup_offer_requires_explicit_same_owner_reply(flow, monkeypatch):
    sim, _ = flow

    async def ongoing(imdb):
        return imdb == IMDB

    monkeypatch.setattr(tv, "_ongoing", ongoing)
    response = {"action": "qbot_tv_ongoing", "season": 2}
    offered = await tv.add_offer(response, RESOLVED, OWNER)
    assert offered["action"] == response["action"]
    query = offered["tv_subscription_offer"]["query_id"]
    assert sim.calls == []
    assert (await tv.qbot_tv_subscription("好", OWNER, query))["status"] == "consent_required"
    assert (await tv.qbot_tv_subscription("订阅", "telegram:456", query))["status"] == "not_authorized"
    sim.snapshot_owner = "telegram:456"
    assert (await tv.qbot_tv_subscription("订阅这部剧", OWNER, query))["status"] == "offer_expired"
    assert sim.calls == []
    sim.snapshot_owner = OWNER
    assert (await tv.qbot_tv_subscription("订阅这部剧", OWNER, query))["status"] == "active"
    assert await tv.add_offer(response, RESOLVED, OWNER) == response


@pytest.mark.anyio
async def test_imessage_offer_is_only_for_configured_requester_and_its_snapshot(flow, monkeypatch):
    sim, store = flow

    async def ongoing(imdb):
        return imdb == IMDB

    query = RESOLVED["query_id"]
    monkeypatch.setattr(tv, "_ongoing", ongoing)
    assert await tv.add_offer({}, RESOLVED, IMESSAGE_OWNER) == {}
    monkeypatch.setenv("MPILOT_TV_RSS_IMESSAGE_OWNER_REQUESTER_ID", IMESSAGE_OWNER)
    assert await tv.add_offer({}, RESOLVED, OTHER_IMESSAGE) == {}
    telegram_query = "telegram-query-silo"
    assert (await tv.add_offer({}, {**RESOLVED, "query_id": telegram_query}, OWNER))["tv_subscription_offer"]
    assert (await tv.add_offer({}, RESOLVED, IMESSAGE_OWNER))["tv_subscription_offer"]["query_id"] == query
    assert (await tv.qbot_tv_subscription("我想订阅这部剧", IMESSAGE_OWNER, telegram_query))["status"] == "offer_expired"
    assert (await tv.qbot_tv_subscription("我想订阅这部剧", OWNER, query))["status"] == "offer_expired"
    assert (await tv.qbot_tv_subscription("我想订阅这部剧", OTHER_IMESSAGE, query))["status"] == "not_authorized"
    assert (await tv.qbot_tv_subscription("好", IMESSAGE_OWNER, query))["status"] == "consent_required"
    assert (await tv.qbot_tv_subscription("我想订阅这部剧", IMESSAGE_OWNER, query))["status"] == "offer_expired"
    assert sim.calls == []

    sim.snapshot_owner = IMESSAGE_OWNER
    assert (await tv.qbot_tv_subscription("我想订阅这部剧", IMESSAGE_OWNER, query))["status"] == "active"
    assert tv.SubscriptionStore(store.path).already_active(OWNER, IMDB)
    assert await tv.add_offer({}, RESOLVED, OWNER) == {}
    assert await tv.add_offer({}, RESOLVED, IMESSAGE_OWNER) == {}
    assert (await tv.qbot_tv_subscription("订阅Silo", OWNER))["status"] == "active"
    assert sim.calls.count("save") == 1


@pytest.mark.anyio
async def test_bound_imessage_resolves_as_requester_and_sends_only_nas_calls_as_owner(flow, monkeypatch):
    sim, _ = flow
    calls = []

    def responder(request):
        body = json.loads(request.content)
        calls.append((request.url.path, body))
        if request.url.path == "/handle":
            return httpx.Response(200, json=RESOLVED)
        assert request.url.path == "/tv-subscriptions/rss"
        return httpx.Response(200, json={"status": "active" if body["phase"] == "activate" else "ready"})

    client = AcquisitionApiClient(
        "http://acquisition.test", requester_id=IMESSAGE_OWNER, transport=httpx.MockTransport(responder)
    )
    monkeypatch.setenv("MPILOT_TV_RSS_IMESSAGE_OWNER_REQUESTER_ID", IMESSAGE_OWNER)
    monkeypatch.setattr(tv, "get_acquisition_client", lambda: client)
    assert (await tv.qbot_tv_subscription("订阅Silo", OWNER))["status"] == "not_authorized"
    assert (await tv.qbot_tv_subscription("我要订阅Silo", IMESSAGE_OWNER))["status"] == "active"
    assert calls == [
        ("/handle", {"user_message": "Silo", "user_id": IMESSAGE_OWNER, "save_path": None, "mode": "manual"}),
        *[("/tv-subscriptions/rss", {"imdb_id": IMDB, "release_title": "Silo", "requester_id": OWNER,
                                    "phase": phase, "feed_fingerprint": FEED_FINGERPRINT})
          for phase in ("preflight", "activate")],
    ]
    assert client.requester_id == IMESSAGE_OWNER
    assert sim.calls == ["inspect", "save"]


@pytest.mark.anyio
async def test_existing_telegram_active_state_suppresses_imessage_offer(flow, monkeypatch):
    sim, store = flow
    assert (await tv.qbot_tv_subscription("订阅Silo", OWNER))["status"] == "active"
    saved = store.path.read_bytes()
    monkeypatch.setenv("MPILOT_TV_RSS_IMESSAGE_OWNER_REQUESTER_ID", IMESSAGE_OWNER)

    async def unexpected(_imdb):
        pytest.fail("No ongoing check is needed for an active subscription")

    monkeypatch.setattr(tv, "_ongoing", unexpected)
    assert await tv.add_offer({}, RESOLVED, IMESSAGE_OWNER) == {}
    assert store.path.read_bytes() == saved
    assert sim.calls.count("save") == 1


@pytest.mark.anyio
async def test_ended_unverified_and_movies_have_no_offer(flow, monkeypatch):
    for show, status in ((IMDB, "Ended"), (IMDB, None), ("tt9999999", "Running")):
        def responder(request):
            assert request.url.params["imdb"] == IMDB
            return httpx.Response(200, json={"externals": {"imdb": show}, "status": status})

        with monkeypatch.context() as patch:
            client_type = httpx.AsyncClient
            patch.setattr(tv.httpx, "AsyncClient", lambda **kwargs: client_type(
                **kwargs, transport=httpx.MockTransport(responder)))
            assert await tv.add_offer({}, RESOLVED, OWNER) == {}
    assert await tv.add_offer({}, {**RESOLVED, "media_type": "movie"}, OWNER) == {}


@pytest.mark.anyio
async def test_multiple_candidates_never_provision_automatically(flow):
    sim, _ = flow
    sim.responses["Silo"] = {
        "action": "choose_title",
        "candidates": [
            {**IDENTITY, "title": "Silo", "year": 2023},
            {**IDENTITY, "imdb_id": "tt1111111", "title": "Silo", "year": 2000},
            {"media_type": "movie", "imdb_id": "tt0000000", "title": "Silo"},
        ],
    }
    response = await tv.qbot_tv_subscription("订阅Silo", OWNER)
    assert response["status"] == "choose_title"
    assert [row["year"] for row in response["candidates"]] == [2023, 2000]
    assert sim.calls == [("handle", "Silo")]


@pytest.mark.anyio
@pytest.mark.parametrize("message", [
    "订阅 tt14688458？先别订，我只想知道更新频率",
    "Subscribe to tt14688458 only if it is free",
    "订阅 https://www.imdb.com/title/tt14688458/ 或 tt1111111",
    "订阅 https://not-imdb.example/title/tt14688458/",
    "订阅 https://www.imdb.com/title/tt14688458/?ref_=abc？先别订，我只想知道更新频率",
    "订阅 https://www.imdb.com/title/tt14688458/?",
    "订阅 https://www.imdb.com/title/tt14688458/?ref_=abc%21only-if-free",
    "订阅 Silo？",
    "我想订阅这部剧？",
    "我想订阅这部剧，可以吗",
    "我想订阅这部剧，如果免费",
    "我想订阅这部剧，免费的话",
    "如果免费，我想订阅这部剧",
    "Subscribe to Silo only if it is free",
])
async def test_partial_links_and_questions_do_not_authorize(flow, message):
    sim, _ = flow
    if IMDB in message:
        assert extract_imdb_id(message) == IMDB
    assert (await tv.qbot_tv_subscription(message, OWNER))["status"] == "consent_required"
    assert sim.calls == []


@pytest.mark.anyio
async def test_complete_imdb_link_resolves_only_the_path_identity(flow):
    sim, _ = flow
    request = "订阅 https://www.imdb.com/title/tt14688458/?ref_=tt1111111"
    assert (await tv.qbot_tv_subscription(request, OWNER))["status"] == "active"
    assert sim.calls[0] == ("handle", IMDB)


@pytest.mark.anyio
async def test_lease_prevents_second_submission_during_inflight_save(flow, monkeypatch):
    sim, store = flow
    entered, finish = asyncio.Event(), asyncio.Event()
    save = sim.subscribe

    async def delayed(*args, **kwargs):
        entered.set()
        await finish.wait()
        return await save(*args, **kwargs)

    monkeypatch.setattr(sim, "subscribe", delayed)
    monkeypatch.setenv("MPILOT_TV_RSS_IMESSAGE_OWNER_REQUESTER_ID", IMESSAGE_OWNER)
    first = asyncio.create_task(tv.qbot_tv_subscription("订阅Silo", OWNER))
    await entered.wait()
    try:
        # A distinct platform offer for the same feed must use the existing claim.
        assert store.offer(IMESSAGE_OWNER, IMDB, "Silo", RESOLVED["query_id"], owner=OWNER)
        sim.snapshot_owner = IMESSAGE_OWNER
        second = await tv.qbot_tv_subscription("我想订阅这部剧", IMESSAGE_OWNER, RESOLVED["query_id"])
        assert second["status"] == "in_progress"
    finally:
        finish.set()
    assert (await first)["status"] == "active"
    assert sim.calls.count("save") == 1


@pytest.mark.anyio
async def test_timed_out_save_holds_lease_until_write_can_settle(flow, monkeypatch):
    sim, _ = flow

    async def uncertain(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(sim, "subscribe", uncertain)
    monkeypatch.setattr(tv, "_OPERATION_TIMEOUT", 0.01)
    result = await tv.qbot_tv_subscription("订阅Silo", OWNER)
    assert result["status"] == "verification_incomplete"
    assert result["stage"] == "episodefeed" and result["episodefeed_saved"] is False
    assert (await tv.qbot_tv_subscription("订阅Silo", OWNER))["status"] == "in_progress"


@pytest.mark.anyio
async def test_timed_out_rss_activation_keeps_confirmed_provider_state(flow, monkeypatch):
    sim, store = flow
    call = sim.ensure_tv_subscription_rss

    async def delayed(*args, **kwargs):
        if kwargs["phase"] == "activate":
            await asyncio.sleep(30)
        return await call(*args, **kwargs)

    monkeypatch.setattr(sim, "ensure_tv_subscription_rss", delayed)
    monkeypatch.setattr(tv, "_OPERATION_TIMEOUT", 0.01)
    result = await tv.qbot_tv_subscription("订阅Silo", OWNER)
    assert result["status"] == "verification_incomplete"
    assert result["stage"] == "rss" and result["episodefeed_saved"] is True
    assert store._read()["watches"][0]["episodefeed_saved"] is True
    assert (await tv.qbot_tv_subscription("订阅Silo", OWNER))["status"] == "in_progress"
