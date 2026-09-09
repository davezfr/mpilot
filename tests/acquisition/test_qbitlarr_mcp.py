import asyncio
import json

import httpx
import pytest

from mpilot.acquisition.client import AcquisitionApiClient, AcquisitionApiError, get_acquisition_client
from mpilot.mcp.acquisition_helpers import (
    _prepare_agent_handle_payload,
    _prepare_agent_localized_payload,
    _snapshot_result_download_link,
)


def test_agent_handle_payload_for_release_choices_uses_clarify_safe_fields():
    payload = {
        "status": "success",
        "action": "show_results",
            "snapshot_version": 1,
        "search_strategy": "imdb",
        "results_verified_by_imdb_id": True,
        "message": "Here are the top results, please reply with the number:",
        "message_key": "release_choices",
        "choices_table": "1.  WEBRip  H.265  🧲 3635  💾 1.8GB",
        "choice_display": "Here are the top results\n\n```text\n1.  WEBRip  H.265  🧲 3635  💾 1.8GB\n```",
        "choice_buttons": [{"index": 1, "text": "1", "value": "1"}],
        "choice_rich_message": {"format": "telegram-html", "html": "<table></table>"},
        "query_id": "query-123",
        "results": [
            {
                "index": 1,
                "title": "Example.2026.1080p.WEBRip.H.265-GRP",
                "quality": "1080p WEBRip H.265",
                "label": "WEBRip H.265",
                "seeders": 3635,
                "size": 1_800_000_000,
                "download_link": "https://example.test/1.torrent",
            },
            {
                "index": 2,
                "title": "Example.2026.1080p.WEBRip.H.265-GRP",
                "quality": "1080p WEBRip",
                "label": "WEBRip",
                "seeders": 1100,
                "size": 2_300_000_000,
                "download_link": "https://example.test/2.torrent",
            },
        ],
    }

    agent_payload = _prepare_agent_handle_payload(payload)

    assert "choices_table" not in agent_payload
    assert "choice_display" not in agent_payload
    assert "choice_buttons" not in agent_payload
    assert "choice_rich_message" not in agent_payload
    assert "message" not in agent_payload
    assert all("download_link" not in result for result in agent_payload["results"])
    assert agent_payload["agent_clarify"] == {
        "question_key": "release_choice_required",
        "question_icon": "❓",
        "display_table": (
            "1.  WEBRip  H.265  🧲 3635  💾 1.8GB\n"
            "2.  WEBRip  H.265  🧲 1100  💾 2.3GB"
        ),
        "legend": [
            {"symbol": "🧲", "metric": "seed_activity", "guidance": "higher_is_usually_faster"},
            {"symbol": "💾", "metric": "file_size", "guidance": "smaller_is_usually_faster"},
        ],
        "choices": ["1", "2", "🔎"],
        "response_mapping": [
            {"choice": "1", "response": "1", "index": 1, "query_id": "query-123", "snapshot_version": 1},
            {"choice": "2", "response": "2", "index": 2, "query_id": "query-123", "snapshot_version": 1},
            {
                "choice": "🔎",
                "response": "🔎",
                "action": "complementary_search",
                "query_id": "query-123",
            },
        ],
    }


def test_snapshot_result_download_link_resolves_latest_results_by_one_based_index():
    snapshot = {
        "snapshots": [
            {"results": [{"download_link": "https://example.test/old.torrent"}]},
            {
                "results": [
                    {"download_link": "magnet:?xt=urn:btih:first"},
                    {"download_link": "magnet:?xt=urn:btih:second"},
                ]
            },
        ]
    }

    snapshot["snapshots"][-1]["version"] = 2
    assert _snapshot_result_download_link(snapshot, 2, 2) == "magnet:?xt=urn:btih:second"


@pytest.mark.parametrize("result_index", [0, -1, True])
def test_snapshot_result_download_link_rejects_invalid_indexes(result_index):
    with pytest.raises(ValueError, match="positive integer"):
        _snapshot_result_download_link({"snapshots": []}, result_index)


def test_agent_handle_payload_returns_five_releases_plus_complementary_action():
    payload = {
        "status": "success",
        "action": "show_results",
            "snapshot_version": 1,
        "search_strategy": "imdb",
        "results_verified_by_imdb_id": True,
        "query_id": "query-456",
        "message": "Here are the top results, please reply with the number:",
        "results": [
            {
                "index": index,
                "title": f"Example.2026.1080p.BluRay.H.264-GRP{index}",
                "quality": "1080p BluRay H.264",
                "label": "BluRay H.264",
                "seeders": index,
                "size": index * 1_000_000_000,
                "download_link": f"https://example.test/{index}.torrent",
            }
            for index in range(1, 6)
        ],
    }

    agent_payload = _prepare_agent_handle_payload(payload)

    display_table = agent_payload["agent_clarify"]["display_table"]
    assert "4." in display_table
    assert "5." in display_table
    assert agent_payload["agent_clarify"]["choices"] == ["1", "2", "3", "4", "5", "🔎"]
    assert agent_payload["agent_clarify"]["response_mapping"] == [
        {"choice": "1", "response": "1", "index": 1, "query_id": "query-456", "snapshot_version": 1},
        {"choice": "2", "response": "2", "index": 2, "query_id": "query-456", "snapshot_version": 1},
        {"choice": "3", "response": "3", "index": 3, "query_id": "query-456", "snapshot_version": 1},
        {"choice": "4", "response": "4", "index": 4, "query_id": "query-456", "snapshot_version": 1},
        {"choice": "5", "response": "5", "index": 5, "query_id": "query-456", "snapshot_version": 1},
        {
            "choice": "🔎",
            "response": "🔎",
            "action": "complementary_search",
            "query_id": "query-456",
        },
    ]


def test_agent_handle_payload_for_unverified_results_keeps_title_and_indexer():
    payload = {
        "status": "success",
        "action": "show_results",
            "snapshot_version": 1,
        "search_strategy": "complementary",
        "results_verified_by_imdb_id": False,
        "query_id": "query-complementary",
        "message": "These results are not IMDb-verified.",
        "choice_buttons": [
            {"index": 1, "text": "1", "value": "1"},
            {"index": 2, "text": "2", "value": "2"},
        ],
        "results": [
            {
                "index": 1,
                "title": "Sarajevo.Safari.2022.1080p.HDTV.x264",
                "quality": "1080p HDTV H.264",
                "seeders": 1,
                "size": 3_100_000_000,
                "download_link": "https://example.test/1.torrent",
                "indexer": "RuTracker",
            },
            {
                "index": 2,
                "title": "Sarajevo.Safari.2022.SLO.1080p.HDTV.x264",
                "quality": "1080p HDTV H.264",
                "seeders": 1,
                "size": 2_100_000_000,
                "download_link": "https://example.test/2.torrent",
                "indexer": "52BT",
            },
        ],
    }

    agent_payload = _prepare_agent_handle_payload(payload)

    assert agent_payload["agent_clarify"]["display_table"] == (
        "1. Sarajevo.Safari.2022.1080p.HDTV.x264\n"
        "   HDTV · H.264 · 🧲 1 · 💾 3.1GB · RuTracker\n\n"
        "2. Sarajevo.Safari.2022.SLO.1080p.HDTV.x264\n"
        "   HDTV · H.264 · 🧲 1 · 💾 2.1GB · 52BT"
    )
    assert agent_payload["agent_clarify"]["choices"] == ["1", "2"]
    assert agent_payload["agent_clarify"]["response_mapping"] == [
        {"choice": "1", "response": "1", "index": 1, "query_id": "query-complementary", "snapshot_version": 1},
        {"choice": "2", "response": "2", "index": 2, "query_id": "query-complementary", "snapshot_version": 1},
    ]


def test_agent_handle_payload_for_title_choices_uses_label_only_choices():
    payload = {
        "status": "success",
        "action": "choose_title",
        "message": "I found a few possible matches. Reply with the number of the title you mean:",
        "message_key": "title_choice_required",
        "choices_table": "1. 🎬 Parasite (2019)\n2. 📺 Parasite (1982)",
        "choice_display": "I found a few possible matches.\n\n```text\n1. 🎬 Parasite (2019)\n```",
        "choice_buttons": [{"index": 1, "text": "1", "value": "1"}],
        "choice_rich_message": {"format": "telegram-html", "html": "<table></table>"},
        "candidates": [
            {
                "index": 1,
                "title": "Parasite",
                "year": 2019,
                "imdb_id": "tt6751668",
                "media_type": "movie",
                "label": "🎬 Parasite (2019)",
            },
            {
                "index": 2,
                "title": "Parasite",
                "year": 1982,
                "imdb_id": "tt0084472",
                "media_type": "tv",
                "label": "📺 Parasite (1982)",
            },
        ],
    }

    agent_payload = _prepare_agent_handle_payload(payload)

    assert "choices_table" not in agent_payload
    assert "choice_display" not in agent_payload
    assert "choice_buttons" not in agent_payload
    assert "choice_rich_message" not in agent_payload
    assert "message" not in agent_payload
    assert agent_payload["agent_clarify"] == {
        "question_key": "title_choice_required",
        "question_icon": "❓",
        "display_table": "1. 🎬 Parasite (2019)\n2. 📺 Parasite (1982)",
        "choices": ["1", "2"],
        "response_mapping": [
            {"choice": "1", "response": "1", "index": 1},
            {"choice": "2", "response": "2", "index": 2},
        ],
    }


def test_agent_handle_payload_for_single_title_uses_confirm_choice():
    agent_payload = _prepare_agent_handle_payload(
        {
            "status": "success",
            "action": "choose_title",
            "message_key": "title_choice_required",
            "candidates": [
                {
                    "index": 1,
                    "title": "Disclosure Day",
                    "year": 2026,
                    "imdb_id": "tt0000001",
                    "media_type": "movie",
                    "label": "🎬 Disclosure Day (2026)",
                }
            ],
        }
    )

    assert agent_payload["agent_clarify"]["display_table"] == "🎬 Disclosure Day (2026)"
    assert agent_payload["agent_clarify"]["choices"] == ["✅"]
    assert agent_payload["agent_clarify"]["response_mapping"] == [
        {"choice": "✅", "response": "✅", "index": 1}
    ]


def test_agent_handle_payload_for_single_release_uses_confirm_choice_and_complementary_action():
    agent_payload = _prepare_agent_handle_payload(
        {
            "status": "success",
            "action": "show_results",
            "snapshot_version": 1,
            "search_strategy": "imdb",
            "results_verified_by_imdb_id": True,
            "query_id": "query-single",
            "media_type": "movie",
            "media_title": "Disclosure Day",
            "media_year": 2026,
            "results": [
                {
                    "index": 1,
                    "title": "Disclosure.Day.2026.1080p.WEB-DL.H.264",
                    "quality": "1080p WEB-DL H.264",
                    "seeders": 25,
                    "size": 2_000_000_000,
                    "download_link": "https://example.test/disclosure-day.torrent",
                }
            ],
        }
    )

    assert agent_payload["agent_clarify"]["question_icon"] == "❓"
    assert agent_payload["agent_clarify"]["media_heading"] == "🎬 Disclosure Day (2026)"
    assert not agent_payload["agent_clarify"]["display_table"].startswith("1.")
    assert agent_payload["agent_clarify"]["choices"] == ["✅", "🔎"]
    assert agent_payload["agent_clarify"]["response_mapping"] == [
        {"choice": "✅", "response": "✅", "index": 1, "query_id": "query-single", "snapshot_version": 1},
        {
            "choice": "🔎",
            "response": "🔎",
            "action": "complementary_search",
            "query_id": "query-single",
        },
    ]


def test_agent_payload_removes_fixed_language_fallback_when_semantic_key_exists():
    agent_payload = _prepare_agent_handle_payload(
        {
            "status": "not_found",
            "action": "needs_imdb",
            "message": "Please send an IMDb ID.",
            "message_key": "title_unresolved_needs_imdb",
            "message_params": {},
        }
    )

    assert "message" not in agent_payload
    assert agent_payload["message_key"] == "title_unresolved_needs_imdb"


def test_agent_handle_payload_for_tv_season_returns_structured_continuation():
    agent_payload = _prepare_agent_handle_payload(
        {
            "status": "success",
            "action": "choose_season",
            "message": "Which season?",
            "message_key": "tv_season_required",
            "query_id": "query-tv",
            "media_type": "tv",
            "media_title": "Example Show",
            "media_year": 2012,
            "content_scope": "series",
            "imdb_seasons": [1, 2, 3],
            "season_count": 3,
            "season_metadata_source": "imdb",
            "latest_season_may_be_ongoing_or_upcoming": True,
            "results": [],
        }
    )

    assert "message" not in agent_payload
    assert agent_payload["agent_clarify"] == {
        "question_key": "tv_season_or_episode_required",
        "question_icon": "❓",
        "media_heading": "📺 Example Show (2012)",
        "input": {
            "type": "tv_selection",
            "season_format": "Sxx",
            "episode_format": "SxxEyy",
            "episode_example": "S01E03",
        },
        "choices": ["S01", "S02", "S03"],
        "response_mapping": [
            {
                "choice": "S01",
                "response": "S01",
                "action": "search_tv_selection",
                "query_id": "query-tv",
                "season": 1,
                "episode": None,
            },
            {
                "choice": "S02",
                "response": "S02",
                "action": "search_tv_selection",
                "query_id": "query-tv",
                "season": 2,
                "episode": None,
            },
            {
                "choice": "S03",
                "response": "S03",
                "action": "search_tv_selection",
                "query_id": "query-tv",
                "season": 3,
                "episode": None,
            },
        ],
        "imdb_seasons": [1, 2, 3],
        "season_count": 3,
        "latest_season": 3,
        "latest_season_may_be_ongoing_or_upcoming": True,
        "continuation": {
            "tool": "acquisition_search_tv_season",
            "query_id": "query-tv",
            "arguments": {"season": "required", "episode": "optional"},
        },
    }


def test_agent_handle_payload_for_direct_tv_episode_uses_episode_question_key():
    agent_payload = _prepare_agent_handle_payload(
        {
            "status": "success",
            "action": "show_results",
            "snapshot_version": 1,
            "message": "Choose one.",
            "message_key": "tv_episode_choices",
            "query_id": "query-tv",
            "media_type": "tv",
            "media_title": "Example Show",
            "media_year": 2012,
            "content_scope": "episode",
            "season": 1,
            "episodes": [3],
            "results_verified_by_imdb_id": True,
            "results": [
                {
                    "index": 1,
                    "title": "Example.Show.S01E03.1080p.WEB-DL.H.264",
                    "quality": "1080p WEB-DL H.264",
                    "seeders": 10,
                    "size": 1_000_000_000,
                    "download_link": "https://example.test/e3.torrent",
                    "content_scope": "episode",
                    "season": 1,
                    "episodes": [3],
                }
            ],
        }
    )

    clarify = agent_payload["agent_clarify"]
    assert clarify["question_key"] == "tv_episode_choice_required"
    assert "Example.Show.S01E03" in clarify["display_table"]


def test_agent_handle_payload_for_tv_identity_requires_exact_confirmation_first():
    agent_payload = _prepare_agent_handle_payload(
        {
            "status": "success",
            "action": "confirm_tv",
            "message": "Please confirm this series.",
            "message_key": "tv_identity_confirmation_required",
            "query_id": "query-tv",
            "media_type": "tv",
            "media_title": "Example Show",
            "media_year": 2012,
            "content_scope": "series",
            "results": [],
        }
    )

    assert "message" not in agent_payload
    assert agent_payload["agent_clarify"] == {
        "question_key": "tv_identity_confirmation_required",
        "question_icon": "❓",
        "display_table": "📺 Example Show (2012)",
        "choices": ["✅"],
        "response_mapping": [
            {
                "choice": "✅",
                "response": "✅",
                "action": "confirm_tv",
                "query_id": "query-tv",
            }
        ],
        "continuation": {"tool": "acquisition_confirm_tv", "query_id": "query-tv"},
    }


def test_agent_handle_payload_for_episode_bundle_uses_icon_confirmation():
    agent_payload = _prepare_agent_handle_payload(
        {
            "status": "success",
            "action": "confirm_episode_bundle",
            "snapshot_version": 1,
            "message": "Download together?",
            "message_key": "tv_episode_bundle_confirmation",
            "query_id": "query-tv",
            "content_scope": "episode_bundle",
            "results_verified_by_imdb_id": True,
            "results": [
                {
                    "index": 1,
                    "title": "Pluribus.S01E01.1080p.WEB-DL.H.264",
                    "quality": "1080p WEB-DL H.264",
                    "seeders": 10,
                    "size": 2_000_000_000,
                    "download_link": "https://example.test/e1.torrent",
                    "content_scope": "episode",
                    "season": 1,
                    "episodes": [1],
                }
            ],
        }
    )

    clarify = agent_payload["agent_clarify"]
    assert "Pluribus.S01E01" in clarify["display_table"]
    assert clarify["choices"] == ["✅", "❌"]
    assert clarify["response_mapping"][0] == {
        "choice": "✅",
        "response": "✅",
        "action": "download_episode_bundle",
        "query_id": "query-tv",
        "result_indexes": [1],
        "snapshot_version": 1,
    }


def test_agent_status_payload_preserves_neutral_card_but_removes_timeout_fallback():
    agent_payload = _prepare_agent_localized_payload(
        {
            "message": "⬇️ Example\n🟩⬜ 10%\n⚡ 2 MB/s",
            "message_key": "download_status_list",
            "watch_policy": {
                "timeout_message": "Still downloading.",
                "timeout_message_key": "download_tracking_expired",
            },
        }
    )

    assert agent_payload["message"].startswith("⬇️ Example")
    assert "timeout_message" not in agent_payload["watch_policy"]
    assert agent_payload["watch_policy"]["timeout_message_key"] == "download_tracking_expired"


def test_qbitlarr_api_client_search_posts_expected_payload():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json=[
                {
                    "title": "Ubuntu ISO",
                    "download_link": "https://example.test/ubuntu.torrent",
                    "size": 123,
                    "seeders": 10,
                    "leechers": 1,
                    "indexer": "Indexer A",
                }
            ],
        )

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        api_key="secret-key",
        transport=httpx.MockTransport(handler),
    )

    results = asyncio.run(
        client.search(
            identifier="imdb:tt0045877",
            query="ubuntu",
            categories=[2000],
            indexer_ids=[10, 11],
        )
    )

    assert results[0]["title"] == "Ubuntu ISO"
    assert requests[0].method == "POST"
    assert requests[0].url == "http://qbitlarr.test/search"
    assert requests[0].headers["X-API-Key"] == "secret-key"
    assert json.loads(requests[0].content) == {
        "identifier": "imdb:tt0045877",
        "query": "ubuntu",
        "categories": [2000],
        "indexer_ids": [10, 11],
    }


def test_qbitlarr_api_client_download_posts_expected_payload():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"status": "success", "message": "Download queued"})

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test/",
        transport=httpx.MockTransport(handler),
    )

    response = asyncio.run(client.download("magnet:?xt=urn:btih:abcdef", save_path="/media/Kids"))

    assert response == {"status": "success", "message": "Download queued"}
    assert requests[0].method == "POST"
    assert requests[0].url == "http://qbitlarr.test/download"
    assert json.loads(requests[0].content) == {
        "download_link": "magnet:?xt=urn:btih:abcdef",
        "save_path": "/media/Kids",
        "query_id": None,
        "user_id": None,
    }


def test_qbitlarr_api_client_binds_configured_requester_id():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=[])

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test/",
        requester_id="telegram:123",
        transport=httpx.MockTransport(handler),
    )

    asyncio.run(client.list_downloads())

    assert requests[0].url.params["user_id"] == "telegram:123"


def test_qbitlarr_api_client_rejects_requester_override():
    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test/",
        requester_id="telegram:123",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[])),
    )

    with pytest.raises(AcquisitionApiError, match="does not match"):
        asyncio.run(client.list_downloads(user_id="telegram:456"))


def test_qbitlarr_api_client_handle_posts_expected_payload():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "status": "success",
                "action": "auto_download",
                "title": "The Hitch-Hiker (1953)",
                "quality": "1080p WEB-DL H.264",
                "message": "The Hitch-Hiker (1953) is now downloading with 9 seeders. You can ask for a status update any time.",
            },
        )

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test/",
        transport=httpx.MockTransport(handler),
    )

    response = asyncio.run(client.handle("tt0045877", user_id="friend-a", save_path="/media/Kids"))

    assert response["action"] == "auto_download"
    assert requests[0].method == "POST"
    assert requests[0].url == "http://qbitlarr.test/handle"
    assert json.loads(requests[0].content) == {
        "user_message": "tt0045877",
        "user_id": "friend-a",
        "save_path": "/media/Kids",
        "mode": None,
    }


def test_get_acquisition_client_default_timeout_allows_slow_verified_imdb_flow(monkeypatch):
    monkeypatch.delenv("QBITLARR_API_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("QBITLARR_API_URL", raising=False)

    client = get_acquisition_client()

    assert client.timeout == 90.0


def test_get_acquisition_client_prefers_mpilot_acquisition_env(monkeypatch):
    monkeypatch.setenv("MPILOT_ACQUISITION_API_URL", "http://mpilot-api:8000")
    monkeypatch.setenv("MPILOT_ACQUISITION_API_KEY", "mpilot-key")
    monkeypatch.setenv("MPILOT_ACQUISITION_API_TIMEOUT_SECONDS", "12")
    monkeypatch.setenv("QBITLARR_API_URL", "http://legacy-api:8000")

    client = get_acquisition_client()

    assert client.api_url == "http://mpilot-api:8000"
    assert client.api_key == "mpilot-key"
    assert client.timeout == 12.0


def test_qbitlarr_api_client_health_gets_health_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url == "http://qbitlarr.test/health"
        return httpx.Response(200, json={"status": "ok", "service": "MPilot acquisition API"})

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        transport=httpx.MockTransport(handler),
    )

    response = asyncio.run(client.health())

    assert response == {"status": "ok", "service": "MPilot acquisition API"}


def test_qbitlarr_api_client_deep_health_adds_query_parameter():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url == "http://qbitlarr.test/health?deep=true"
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "service": "MPilot acquisition API",
                "dependencies": {
                    "prowlarr": {"status": "ok"},
                    "qbittorrent": {"status": "ok"},
                },
            },
        )

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        transport=httpx.MockTransport(handler),
    )

    response = asyncio.run(client.health(deep=True))

    assert response["dependencies"]["prowlarr"]["status"] == "ok"


def test_qbitlarr_api_client_list_downloads_gets_downloads_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url == "http://qbitlarr.test/downloads"
        return httpx.Response(
            200,
            json=[
                {
                    "name": "Ubuntu 24.04",
                    "state": "downloading",
                    "progress": 0.42,
                    "size": 1234567,
                    "seeds": 10,
                    "hash": "abcdef1234567890",
                }
            ],
        )

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        transport=httpx.MockTransport(handler),
    )

    results = asyncio.run(client.list_downloads())

    assert results[0]["name"] == "Ubuntu 24.04"
    assert results[0]["state"] == "downloading"
    assert results[0]["progress"] == 0.42


def test_qbitlarr_api_client_list_downloads_can_filter_by_user_id():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url == "http://qbitlarr.test/downloads?user_id=telegram%3A123456789"
        return httpx.Response(
            200,
            json=[
                {
                    "name": "Ubuntu 24.04",
                    "state": "downloading",
                    "progress": 0.42,
                    "size": 1234567,
                    "seeds": 10,
                    "hash": "abcdef1234567890",
                }
            ],
        )

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        transport=httpx.MockTransport(handler),
    )

    results = asyncio.run(client.list_downloads(user_id="telegram:123456789"))

    assert results[0]["hash"] == "abcdef1234567890"


def test_qbitlarr_api_client_get_download_status_gets_targeted_download_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url == "http://qbitlarr.test/downloads/abcdef1234567890"
        return httpx.Response(
            200,
            json={
                "name": "Ubuntu 24.04",
                "state": "downloading",
                "progress": 0.42,
                "size": 1234567,
                "seeds": 10,
                "hash": "abcdef1234567890",
            },
        )

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(client.get_download_status("abcdef1234567890"))

    assert result["hash"] == "abcdef1234567890"
    assert result["state"] == "downloading"


def test_qbitlarr_api_client_get_download_status_can_filter_by_user_id():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url == "http://qbitlarr.test/downloads/abcdef1234567890?user_id=telegram%3A123456789"
        return httpx.Response(
            200,
            json={
                "name": "Ubuntu 24.04",
                "state": "downloading",
                "progress": 0.42,
                "size": 1234567,
                "seeds": 10,
                "hash": "abcdef1234567890",
            },
        )

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(client.get_download_status("abcdef1234567890", user_id="telegram:123456789"))

    assert result["hash"] == "abcdef1234567890"


def test_qbitlarr_api_client_render_downloads_status_gets_status_message_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url == "http://qbitlarr.test/downloads/status-message?user_id=telegram%3A123456789"
        return httpx.Response(
            200,
            json={
                "message": "⬇️ Ubuntu 24.04\n🟩🟩🟩🟩🟩⬜⬜⬜⬜⬜ 50%",
                "watch_policy": {
                    "mode": "bounded_edit_loop",
                    "max_duration_seconds": 900,
                    "update_interval_seconds": 30,
                    "min_progress_delta": 0.03,
                    "completion_notifications_are_separate": True,
                    "timeout_message": "Still downloading. Ask for status again to refresh.",
                },
                "downloads": [],
            },
        )

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(client.render_downloads_status(user_id="telegram:123456789"))

    assert result["watch_policy"]["max_duration_seconds"] == 900
    assert result["message"].startswith("⬇️ Ubuntu")


def test_qbitlarr_api_client_render_download_status_gets_single_status_message_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url == "http://qbitlarr.test/downloads/abcdef1234567890/status-message?user_id=telegram%3A123456789"
        return httpx.Response(
            200,
            json={
                "message": "⬇️ Ubuntu 24.04\n🟩🟩🟩🟩⬜⬜⬜⬜⬜⬜ 40%",
                "watch_policy": {
                    "mode": "bounded_edit_loop",
                    "max_duration_seconds": 900,
                    "update_interval_seconds": 30,
                    "min_progress_delta": 0.03,
                    "completion_notifications_are_separate": True,
                    "timeout_message": "Still downloading. Ask for status again to refresh.",
                },
                "download": {
                    "name": "Ubuntu 24.04",
                    "state": "downloading",
                    "progress": 0.4,
                    "size": 2_030_000_000,
                    "seeds": 10,
                    "hash": "abcdef1234567890",
                },
            },
        )

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(client.render_download_status("abcdef1234567890", user_id="telegram:123456789"))

    assert result["download"]["hash"] == "abcdef1234567890"
    assert "40%" in result["message"]


def test_qbitlarr_api_client_pause_download_posts_control_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url == "http://qbitlarr.test/downloads/abcdef1234567890/pause?user_id=telegram%3A123456789"
        return httpx.Response(
            200,
            json={
                "status": "success",
                "action": "pause",
                "download": {
                    "name": "Ubuntu 24.04",
                    "state": "stoppedDL",
                    "progress": 0.4,
                    "size": 2_030_000_000,
                    "seeds": 10,
                    "hash": "abcdef1234567890",
                },
            },
        )

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(client.pause_download("abcdef1234567890", user_id="telegram:123456789"))

    assert result["action"] == "pause"
    assert result["download"]["state"] == "stoppedDL"


def test_qbitlarr_api_client_resume_download_posts_control_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url == "http://qbitlarr.test/downloads/abcdef1234567890/resume?user_id=telegram%3A123456789"
        return httpx.Response(
            200,
            json={
                "status": "success",
                "action": "resume",
                "download": {
                    "name": "Ubuntu 24.04",
                    "state": "downloading",
                    "progress": 0.4,
                    "size": 2_030_000_000,
                    "seeds": 10,
                    "hash": "abcdef1234567890",
                },
            },
        )

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(client.resume_download("abcdef1234567890", user_id="telegram:123456789"))

    assert result["action"] == "resume"
    assert result["download"]["state"] == "downloading"


def test_qbitlarr_api_client_delete_download_posts_control_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url == "http://qbitlarr.test/downloads/abcdef1234567890/delete?user_id=telegram%3A123456789"
        return httpx.Response(
            200,
            json={
                "status": "success",
                "action": "delete",
                "download": {
                    "name": "Ubuntu 24.04",
                    "state": "stoppedDL",
                    "progress": 0.4,
                    "size": 2_030_000_000,
                    "seeds": 10,
                    "hash": "abcdef1234567890",
                },
            },
        )

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(client.delete_download("abcdef1234567890", user_id="telegram:123456789"))

    assert result["action"] == "delete"
    assert result["download"]["hash"] == "abcdef1234567890"


def test_qbitlarr_api_client_list_prowlarr_indexers_gets_indexer_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url == "http://qbitlarr.test/prowlarr/indexers"
        return httpx.Response(
            200,
            json=[
                {
                    "id": 10,
                    "name": "Trusted Indexer",
                    "enabled": True,
                    "protocol": "torrent",
                }
            ],
        )

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        transport=httpx.MockTransport(handler),
    )

    results = asyncio.run(client.list_prowlarr_indexers())

    assert results == [
        {
            "id": 10,
            "name": "Trusted Indexer",
            "enabled": True,
            "protocol": "torrent",
        }
    ]


def test_qbitlarr_api_client_get_query_snapshot_gets_query_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url == "http://qbitlarr.test/queries/query-123"
        return httpx.Response(
            200,
            json={
                "query_id": "query-123",
                "status": "complementary_ready",
                "created_at": "2026-05-27T12:00:00Z",
                "updated_at": "2026-05-27T12:00:40Z",
                "request": {"input": "Rare Movie"},
                "snapshots": [
                    {
                        "version": 1,
                        "reason": "imdb_no_results",
                        "created_at": "2026-05-27T12:00:30Z",
                        "results": [],
                    },
                    {
                        "version": 2,
                        "reason": "complementary_results_ready",
                        "created_at": "2026-05-27T12:00:40Z",
                        "results": [
                            {
                                "title": "Rare.Movie.1080p.WEB-DL.H.264-GRP",
                                "download_link": "https://example.test/rare.torrent",
                                "seeders": 12,
                                "indexer": "Complementary Indexer",
                            }
                        ],
                    },
                ],
            },
        )

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        transport=httpx.MockTransport(handler),
    )

    snapshot = asyncio.run(client.get_query_snapshot("query-123"))

    assert snapshot["status"] == "complementary_ready"
    assert snapshot["snapshots"][-1]["results"][0]["indexer"] == "Complementary Indexer"


def test_qbitlarr_api_client_raises_clean_error_for_qbitlarr_failures():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"detail": "Prowlarr is unreachable"})

    client = AcquisitionApiClient(
        api_url="http://qbitlarr.test",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(AcquisitionApiError) as exc_info:
        asyncio.run(client.search(query="ubuntu"))

    assert exc_info.value.status_code == 502
    assert str(exc_info.value) == "Prowlarr is unreachable"
