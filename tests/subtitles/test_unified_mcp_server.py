from __future__ import annotations

import asyncio
import inspect
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from mpilot.mcp import server as unified
from mpilot.runtime import RuntimeStoreError


class FakeFastMCP:
    def __init__(self, name, instructions=None, lifespan=None):
        self.name = name
        self.instructions = instructions
        self.lifespan = lifespan
        self.tool_names = []
        self.tool_docs = {}
        self.tool_functions = {}

    def tool(self):
        def decorator(func):
            self.tool_names.append(func.__name__)
            self.tool_docs[func.__name__] = func.__doc__ or ""
            self.tool_functions[func.__name__] = func
            return func

        return decorator


class FakeNotifier:
    class Store:
        def pending_watches(self):
            return []

    def __init__(self):
        self.store = self.Store()
        self.start_count = 0
        self.register_calls = []

    async def register_watch(self, **kwargs):
        self.register_calls.append(kwargs)
        return {"info_hash": kwargs["info_hash"], "notification_target": kwargs["notification_target"]}

    def start(self):
        self.start_count += 1
        return None


class FakeAcquisitionClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    async def handle(self, **kwargs):
        self.calls.append(kwargs)
        return dict(self.payload)

    async def complementary_search(self, query_id):
        self.calls.append({"query_id": query_id})
        return dict(self.payload)

    async def confirm_tv(self, query_id):
        self.calls.append({"query_id": query_id})
        return dict(self.payload)

    async def search_tv_season(self, query_id, season, episode=None):
        self.calls.append({"query_id": query_id, "season": season, "episode": episode})
        return dict(self.payload)


class UnifiedMcpServerTests(unittest.TestCase):
    def test_create_mcp_server_registers_full_tool_union_when_configured(self):
        server = _create_server_with_env(
            {
                "QBITLARR_API_URL": "http://127.0.0.1:1",
                "PLEX_BASE_URL": "http://plex.test:32400",
                "PLEX_TOKEN": "token",
                "MPILOT_ENABLE_RUNTIME_OPERATOR_TOOLS": "true",
                "MPILOT_ENABLE_ACQUISITION_CONTROL_TOOLS": "true",
            }
        )

        self.assertEqual(server.name, "mpilot")
        self.assertTrue(
            {
                "acquisition_handle",
                "acquisition_complementary_search",
                "acquisition_confirm_tv",
                "acquisition_search_tv_season",
                "acquisition_download",
                "job_create",
                "job_start",
                "plex_search",
                "subtitle_plan",
                "record_acquisition_download_with_subtitle_intent",
                "claim_ready_subtitle_job_create_video_actions",
                "record_subtitle_job_created",
                "record_subtitle_job_status",
                "queue_status",
                "media_request",
            }.issubset(set(server.tool_names))
        )
        self.assertNotIn("claim_ready_babelarr_job_create_video_actions", server.tool_names)
        self.assertNotIn("record_babelarr_job_created", server.tool_names)
        self.assertNotIn("record_babelarr_job_status", server.tool_names)
        self.assertNotIn("qbitlarr_handle", server.tool_names)
        self.assertNotIn("qbitlarr_download", server.tool_names)
        self.assertNotIn("record_qbitlarr_download_with_subtitle_intent", server.tool_names)
        self.assertIn("agent_clarify.display_table", server.tool_docs["acquisition_handle"])
        self.assertIn("current conversation", server.instructions)
        self.assertIn("question_key", server.tool_docs["acquisition_handle"])
        self.assertIn("question_icon", server.tool_docs["acquisition_handle"])
        self.assertIn("media_heading", server.tool_docs["acquisition_handle"])
        self.assertIn("structured metrics", server.tool_docs["acquisition_handle"])
        self.assertIn("acquisition_download", server.tool_docs["acquisition_handle"])
        self.assertIn("qbot protocol", server.tool_docs["acquisition_complementary_search"])
        self.assertIn("confirms the exact series", server.tool_docs["acquisition_confirm_tv"])
        self.assertIn("complete-season", server.tool_docs["acquisition_search_tv_season"])
        self.assertIn("补充搜索", server.tool_docs["acquisition_complementary_search"])
        self.assertIn("there is no active query_id", server.tool_docs["acquisition_complementary_search"])
        self.assertIn("Never", server.tool_docs["acquisition_complementary_search"])
        self.assertIn("rendered_status", server.tool_docs["acquisition_download"])
        self.assertIn("requester_id is required", server.tool_docs["acquisition_delete_download"])

    def test_create_mcp_server_can_mount_download_tools_without_subtitle_tools(self):
        server = _create_server_with_env({"QBITLARR_API_URL": "http://127.0.0.1:1"})

        self.assertIn("acquisition_handle", server.tool_names)
        self.assertIn("acquisition_complementary_search", server.tool_names)
        self.assertIn("acquisition_confirm_tv", server.tool_names)
        self.assertIn("acquisition_search_tv_season", server.tool_names)
        self.assertIn("media_request", server.tool_names)
        self.assertNotIn("queue_status", server.tool_names)
        self.assertNotIn("workflow_show", server.tool_names)
        self.assertNotIn("acquisition_delete_download", server.tool_names)
        self.assertNotIn("job_create", server.tool_names)
        self.assertNotIn("plex_search", server.tool_names)

    def test_create_mcp_server_can_mount_subtitle_tools_without_download_tools(self):
        server = _create_server_with_env({"PLEX_BASE_URL": "http://plex.test:32400", "PLEX_TOKEN": "token"})

        self.assertIn("job_create", server.tool_names)
        self.assertIn("subtitle_plan", server.tool_names)
        self.assertNotIn("queue_status", server.tool_names)
        self.assertNotIn("media_request", server.tool_names)
        self.assertNotIn("acquisition_handle", server.tool_names)

    def test_complementary_search_tool_prepares_numeric_clarify_choices(self):
        client = FakeAcquisitionClient(
            {
                "status": "success",
                "action": "show_results",
                "query_id": "query-123",
                "snapshot_version": 2,
                "results_verified_by_imdb_id": False,
                "message": "Not IMDb-verified.",
                "message_key": "complementary_results_user_requested",
                "choice_buttons": [{"index": 1, "text": "1", "value": "1"}],
                "results": [
                    {
                        "index": 1,
                        "title": "Sarajevo.Safari.2022.1080p.HDTV.x264",
                        "quality": "1080p HDTV H.264",
                        "seeders": 1,
                        "size": 3_100_000_000,
                        "download_link": "https://example.test/1.torrent",
                        "indexer": "RuTracker",
                    }
                ],
            }
        )
        server = FakeFastMCP("mpilot")

        with patch.object(unified, "get_acquisition_client", return_value=client):
            unified._register_acquisition_tools(server, FakeNotifier())
            payload = asyncio.run(server.tool_functions["acquisition_complementary_search"]("query-123"))

        self.assertEqual(client.calls, [{"query_id": "query-123"}])
        self.assertEqual(payload["agent_clarify"]["choices"], ["✅"])
        self.assertEqual(
            payload["agent_clarify"]["response_mapping"],
            [{"choice": "✅", "response": "✅", "index": 1, "query_id": "query-123", "snapshot_version": 2}],
        )
        self.assertFalse(payload["agent_clarify"]["display_table"].startswith("1."))
        self.assertIn("Sarajevo.Safari.2022.1080p.HDTV.x264", payload["agent_clarify"]["display_table"])
        self.assertIn("RuTracker", payload["agent_clarify"]["display_table"])
        self.assertNotIn("choice_buttons", payload)
        self.assertNotIn("message", payload)

    def test_tv_season_tool_prepares_title_visible_pack_choices(self):
        client = FakeAcquisitionClient(
            {
                "status": "success",
                "action": "show_results",
                "content_scope": "season_pack",
                "results_verified_by_imdb_id": True,
                "message": "Choose a pack.",
                "message_key": "tv_season_pack_choices",
                "query_id": "query-tv",
                "media_type": "tv",
                "media_title": "Pluribus",
                "media_year": 2025,
                "results": [
                    {
                        "index": 1,
                        "title": "Pluribus.S01.Complete.1080p.WEB-DL.H.264",
                        "quality": "1080p WEB-DL H.264",
                        "seeders": 25,
                        "size": 10_000_000_000,
                        "download_link": "https://example.test/pack.torrent",
                        "indexer": "TV Indexer",
                        "content_scope": "season_pack",
                        "season": 1,
                    }
                ],
            }
        )
        server = FakeFastMCP("mpilot")

        with patch.object(unified, "get_acquisition_client", return_value=client):
            unified._register_acquisition_tools(server, FakeNotifier())
            payload = asyncio.run(server.tool_functions["acquisition_search_tv_season"]("query-tv", 1))

        self.assertEqual(client.calls, [{"query_id": "query-tv", "season": 1, "episode": None}])
        self.assertIn("Pluribus.S01.Complete", payload["agent_clarify"]["display_table"])
        self.assertEqual(payload["agent_clarify"]["question_key"], "tv_season_pack_choice_required")
        self.assertEqual(payload["agent_clarify"]["question_icon"], "❓")
        self.assertEqual(payload["agent_clarify"]["media_heading"], "📺 Pluribus (2025)")
        self.assertNotIn("message", payload)

    def test_tv_confirmation_tool_returns_imdb_seasons_and_episode_input_prompt(self):
        client = FakeAcquisitionClient(
            {
                "status": "success",
                "action": "choose_season",
                "message": "Which season?",
                "message_key": "tv_season_or_episode_required",
                "query_id": "query-tv",
                "media_type": "tv",
                "media_title": "Pluribus",
                "media_year": 2025,
                "content_scope": "series",
                "imdb_seasons": [1, 2],
                "season_count": 2,
                "season_metadata_source": "imdb",
                "latest_season_may_be_ongoing_or_upcoming": True,
                "results": [],
            }
        )
        server = FakeFastMCP("mpilot")

        with patch.object(unified, "get_acquisition_client", return_value=client):
            unified._register_acquisition_tools(server, FakeNotifier())
            payload = asyncio.run(server.tool_functions["acquisition_confirm_tv"]("query-tv"))

        self.assertEqual(client.calls, [{"query_id": "query-tv"}])
        self.assertEqual(payload["action"], "choose_season")
        self.assertEqual(payload["agent_clarify"]["input"]["type"], "tv_selection")
        self.assertEqual(payload["agent_clarify"]["input"]["episode_example"], "S01E03")
        self.assertEqual(payload["agent_clarify"]["choices"], ["S01", "S02"])
        self.assertTrue(payload["agent_clarify"]["latest_season_may_be_ongoing_or_upcoming"])
        self.assertEqual(
            payload["agent_clarify"]["continuation"],
            {
                "tool": "acquisition_search_tv_season",
                "query_id": "query-tv",
                "arguments": {"season": "required", "episode": "optional"},
            },
        )

    def test_operator_and_destructive_tools_require_explicit_opt_in(self):
        server = _create_server_with_env(
            {
                "QBITLARR_API_URL": "http://127.0.0.1:1",
                "MPILOT_ENABLE_RUNTIME_OPERATOR_TOOLS": "true",
                "MPILOT_ENABLE_ACQUISITION_CONTROL_TOOLS": "true",
            }
        )

        self.assertIn("queue_status", server.tool_names)
        self.assertIn("workflow_show", server.tool_names)
        self.assertIn("list_workflows", server.tool_names)
        self.assertIn("acquisition_pause_download", server.tool_names)
        self.assertIn("acquisition_resume_download", server.tool_names)
        self.assertIn("acquisition_delete_download", server.tool_names)

    def test_media_request_without_subtitles_is_qbitlarr_handle_passthrough(self):
        client = FakeAcquisitionClient(
            {
                "status": "success",
                "action": "auto_download",
                "title": "Example Movie",
                "download_status": {"hash": "abc123", "name": "Example.Movie.mkv", "progress": 0.25},
            }
        )

        with patch.object(unified, "get_acquisition_client", return_value=client):
            payload = asyncio.run(unified.media_request("Example Movie", requester_id="user-123", mode="auto"))

        self.assertEqual(payload["action"], "auto_download")
        self.assertNotIn("subtitle_intent", payload)
        self.assertEqual(client.calls[0]["user_message"], "Example Movie")
        self.assertEqual(client.calls[0]["user_id"], "user-123")
        self.assertEqual(client.calls[0]["mode"], "auto")

    def test_media_request_records_download_and_subtitle_intent(self):
        client = FakeAcquisitionClient(
            {
                "status": "success",
                "action": "auto_download",
                "title": "Example Movie",
                "imdb_id": "tt1234567",
                "media_type": "movie",
                "download_status": {
                    "hash": "abc123",
                    "name": "Example.Movie.mkv",
                    "progress": 0.25,
                    "content_path": None,
                },
            }
        )
        calls = []

        def fake_record(**kwargs):
            calls.append(kwargs)
            return {"workflow_id": "workflow_123", "tasks": [{"task_type": "download_media"}]}

        with patch.object(unified, "get_acquisition_client", return_value=client), patch.object(
            unified.runtime_tools,
            "record_qbitlarr_download_with_subtitle_intent",
            side_effect=fake_record,
        ):
            payload = asyncio.run(
                unified.media_request(
                    "Example Movie",
                    requester_id="user-123",
                    subtitle_target_language="zh",
                    subtitle_source_language="en",
                    output_mode="bilingual-ass",
                    notification_language="fr",
                    completion_followup_message="Téléchargement terminé, traitement des sous-titres en cours.",
                    mode="auto",
                )
            )

        self.assertEqual(payload["subtitle_intent"]["status"], "registered")
        self.assertEqual(payload["subtitle_intent"]["workflow_id"], "workflow_123")
        self.assertEqual(calls[0]["requester_id"], "user-123")
        self.assertEqual(calls[0]["info_hash"], "abc123")
        self.assertEqual(calls[0]["target_language"], "zh")
        self.assertEqual(calls[0]["notification_language"], "fr")
        self.assertEqual(calls[0]["output_mode"], "bilingual-ass")
        self.assertEqual(calls[0]["imdb_id"], "tt1234567")
        self.assertNotIn("runtime_store_dir", calls[0])

    def test_media_request_composes_with_real_runtime_tool_contract(self):
        client = FakeAcquisitionClient(
            {
                "status": "success",
                "action": "auto_download",
                "title": "Example Movie",
                "download_status": {"hash": "abc123", "name": "Example.Movie.mkv", "progress": 0.25},
            }
        )

        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {"MPILOT_RUNTIME_STORE_DIR": tmp},
            clear=False,
        ), patch.object(unified, "get_acquisition_client", return_value=client):
            payload = asyncio.run(
                unified.media_request(
                    "Example Movie",
                    requester_id="user-123",
                    subtitle_target_language="zh",
                    mode="auto",
                )
            )
            workflow_files = list(Path(tmp).glob("workflow_*.json"))

        self.assertEqual(payload["subtitle_intent"]["status"], "registered")
        self.assertEqual(len(workflow_files), 1)
        self.assertNotIn("runtime_store_dir", inspect.signature(unified.media_request).parameters)

    def test_media_request_carries_subtitle_intent_through_clarify_payload(self):
        client = FakeAcquisitionClient(
            {
                "status": "success",
                "action": "show_results",
                "message": "Choose one",
                "results": [
                    {
                        "index": 1,
                        "title": "Example.2026.1080p.WEB-DL.H.264-GRP",
                        "quality": "1080p WEB-DL H.264",
                        "label": "WEB-DL H.264",
                        "seeders": 50,
                        "size": 1_000_000_000,
                        "download_link": "https://example.test/1.torrent",
                    }
                ],
            }
        )

        with patch.object(unified, "get_acquisition_client", return_value=client):
            payload = asyncio.run(
                unified.media_request(
                    "Example Movie",
                    requester_id="user-123",
                    subtitle_target_language="zh",
                    notification_language="zh-CN",
                    completion_followup_message="下载完成后开始处理字幕。",
                )
            )

        self.assertEqual(payload["action"], "show_results")
        self.assertIn("agent_clarify", payload)
        self.assertEqual(payload["subtitle_intent"]["status"], "pending_user_selection")
        self.assertEqual(payload["subtitle_intent"]["continue_with"]["tool"], "media_request")
        self.assertEqual(
            payload["subtitle_intent"]["continue_with"]["arguments"]["subtitle_target_language"],
            "zh",
        )
        self.assertEqual(
            payload["subtitle_intent"]["continue_with"]["arguments"]["notification_language"],
            "zh-CN",
        )
        self.assertEqual(
            payload["subtitle_intent"]["continue_with"]["arguments"]["completion_followup_message"],
            "下载完成后开始处理字幕。",
        )
        self.assertNotIn("runtime_store_dir", payload["subtitle_intent"]["continue_with"]["arguments"])

    def test_media_request_keeps_download_payload_when_runtime_registration_fails(self):
        client = FakeAcquisitionClient(
            {
                "status": "success",
                "action": "auto_download",
                "title": "Example Movie",
                "download_status": {"hash": "abc123", "progress": 0.25},
            }
        )

        def fake_record(**_kwargs):
            raise RuntimeStoreError("store is unavailable")

        with patch.object(unified, "get_acquisition_client", return_value=client), patch.object(
            unified.runtime_tools,
            "record_qbitlarr_download_with_subtitle_intent",
            side_effect=fake_record,
        ):
            payload = asyncio.run(
                unified.media_request(
                    "Example Movie",
                    requester_id="user-123",
                    subtitle_target_language="zh",
                    mode="auto",
                )
            )

        self.assertEqual(payload["action"], "auto_download")
        self.assertEqual(payload["subtitle_intent"]["status"], "registration_failed")
        self.assertEqual(payload["subtitle_intent"]["error"]["type"], "RuntimeStoreError")

    def test_media_request_reuses_single_download_completion_notifier(self):
        client = FakeAcquisitionClient(
            {
                "status": "success",
                "action": "auto_download",
                "title": "Example Movie",
                "download_status": {"hash": "abc123", "name": "Example.Movie.mkv", "progress": 0.25},
            }
        )
        notifier = FakeNotifier()

        with patch.object(unified, "_download_completion_notifier_cache", None), patch.object(
            unified,
            "get_acquisition_client",
            return_value=client,
        ), patch.object(
            unified.DownloadCompletionNotifier,
            "from_env",
            return_value=notifier,
        ) as from_env:
            asyncio.run(unified.media_request("Example Movie", requester_id="user-123"))
            asyncio.run(unified.media_request("Example Movie", notification_target="telegram:123"))
            asyncio.run(unified.media_request("Example Movie", notification_target="telegram:123"))

        from_env.assert_called_once()
        self.assertEqual(len(notifier.register_calls), 2)


def _create_server_with_env(env):
    fake_fastmcp_module = types.ModuleType("mcp.server.fastmcp")
    fake_fastmcp_module.FastMCP = FakeFastMCP

    with patch.dict(os.environ, env, clear=True), patch.dict(
        sys.modules,
        {
            "mcp": types.ModuleType("mcp"),
            "mcp.server": types.ModuleType("mcp.server"),
            "mcp.server.fastmcp": fake_fastmcp_module,
        },
    ), patch.object(unified, "_download_completion_notifier_cache", None), patch.object(
        unified.DownloadCompletionNotifier,
        "from_env",
        return_value=FakeNotifier(),
    ):
        return unified.create_mcp_server()


if __name__ == "__main__":
    unittest.main()


def test_movie_monitor_offer_and_tools(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from mpilot.acquisition.client import AcquisitionApiClient

    monkeypatch.setenv("MPILOT_RESOURCE_WATCH_STORE_PATH", str(tmp_path / "watches.json"))
    client = AcquisitionApiClient("http://unused", requester_id="telegram:123")
    client.complementary_search = AsyncMock(return_value={
        "action": "show_results", "status": "not_found", "snapshot_status": "complementary_empty",
        "imdb_id": "tt1234567", "media_type": "movie", "query_id": "query-empty", "results": [],
    })
    client.get_query_snapshot = AsyncMock(return_value={
        "status": "complementary_empty", "snapshots": [{"results": []}],
        "request": {"requester_id": "telegram:123", "imdb_id": "tt1234567",
                    "canonical_title": "Example", "media_type": "movie"},
    })
    monkeypatch.setattr(unified, "get_acquisition_client", lambda: client)
    server = FakeFastMCP("mpilot")
    unified._register_acquisition_tools(server, FakeNotifier())
    async def exercise():
        tools = server.tool_functions
        offer = await tools["acquisition_complementary_search"]("query-empty")
        assert offer["resource_watch_offer"]["requires_user_confirmation"] is True
        assert (await tools["acquisition_list_movie_monitors"]("telegram:123"))["watches"] == []
        registered = await tools["acquisition_monitor_movie"]("query-empty", "telegram:123", confirmed=True)
        assert registered["status"] == "success"
        assert len((await tools["acquisition_list_movie_monitors"]("telegram:123"))["watches"]) == 1
        assert (await tools["acquisition_cancel_movie_monitor"]("tt1234567", "telegram:123"))["status"] == "cancelled"
        assert (await tools["acquisition_list_movie_monitors"]("telegram:123"))["watches"] == []
    asyncio.run(exercise())


def test_no_monitor_offer_when_primary_search_had_results(monkeypatch):
    from unittest.mock import AsyncMock

    client = FakeAcquisitionClient({
        "action": "show_results", "status": "not_found", "snapshot_status": "complementary_empty",
        "imdb_id": "tt1234567", "media_type": "movie", "query_id": "query-empty", "results": [],
    })
    client.get_query_snapshot = AsyncMock(return_value={
        "status": "complementary_empty", "snapshots": [{"results": [{"title": "available"}]}, {"results": []}],
        "request": {"requester_id": "telegram:123", "imdb_id": "tt1234567",
                    "canonical_title": "Example", "media_type": "movie"},
    })
    monkeypatch.setattr(unified, "get_acquisition_client", lambda: client)
    server = FakeFastMCP("mpilot")
    unified._register_acquisition_tools(server, FakeNotifier())
    result = asyncio.run(server.tool_functions["acquisition_complementary_search"]("query-empty"))
    assert "resource_watch_offer" not in result
