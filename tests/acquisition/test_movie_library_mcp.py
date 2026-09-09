import asyncio
from unittest.mock import AsyncMock

import pytest

from mpilot.mcp.movie_library import prepare_library_classification, attach_library_control


def test_internal_classification_preserves_download_continuation():
    client = AsyncMock()
    client.prepare_movie_library.return_value = {"evidence_token": "opaque", "evidence": {"plots": ["plot"]}}
    original = {"action": "classify_movie", "query_id": "q", "continuation": {"result_index": 2, "snapshot_version": 3}}
    result = asyncio.run(prepare_library_classification(client, original, "alice"))
    assert result["continuation"] == original["continuation"]
    assert result["agent_next_step"]["tool"] == "acquisition_classify_movie"
    assert "agent_clarify" not in result
    client.prepare_movie_library.assert_awaited_once_with("q", "alice")


def test_no_identity_no_classification_request():
    client = AsyncMock()
    with pytest.raises(ValueError):
        asyncio.run(prepare_library_classification(client, {"action": "classify_movie", "query_id": "q"}, None))
    client.prepare_movie_library.assert_not_called()


def test_disabled_and_tv_payloads_do_not_change():
    client = AsyncMock()
    payload = {"action": "show_results", "media_type": "tv"}
    assert asyncio.run(prepare_library_classification(client, payload, "alice")) is payload
    client.prepare_movie_library.assert_not_called()


def test_change_library_button_is_optional_and_retains_controls():
    payload = {"library_route": {"can_change": True, "status": "matched"},
        "download_status": {"hash": "a" * 40, "name": "Film", "state": "downloading", "progress": 0, "size": 1}}
    result = attach_library_control(payload)
    assert result["rendered_status_buttons"][-1] == {"text": "↪️ 📁", "callback_data": "dl:" + "a" * 40 + ":library"}
    assert len(result["rendered_status_buttons"]) > 1
    assert "agent_clarify" not in result


def test_subtitle_intent_survives_internal_classification(monkeypatch):
    from mpilot.mcp import server
    from unittest.mock import Mock

    client = AsyncMock()
    client.handle.return_value = {"action": "classify_movie", "query_id": "q",
                                  "continuation": {"result_index": 1, "snapshot_version": 2}}
    client.prepare_movie_library.return_value = {"evidence_token": "opaque"}
    monkeypatch.setattr(server, "get_acquisition_client", lambda: client)
    monkeypatch.setattr(server, "_maybe_register_completion_watch", AsyncMock())
    response = asyncio.run(server.media_request("film", requester_id="alice", subtitle_target_language="fr"))
    assert response["continuation"]["subtitle_target_language"] == "fr"
    assert "mode" not in response["continuation"]
    assert response["subtitle_intent"]["continue_with"]["tool"] == "acquisition_download"

    registered = {}
    class MCP:
        def tool(self):
            def register(fn):
                registered[fn.__name__] = fn
                return fn
            return register
    server._register_acquisition_tools(MCP(), Mock())
    client.download.return_value = {"action": "download_queued", "download_status": {"hash": "a" * 40, "progress": 0}}
    record = Mock(return_value={"workflow_id": "workflow"})
    monkeypatch.setattr(server.runtime_tools, "record_acquisition_download_with_subtitle_intent", record)
    result = asyncio.run(registered["acquisition_download"](download_link="magnet:example", requester_id="alice", subtitle_target_language="fr"))
    assert result["subtitle_intent"]["status"] == "registered"
    assert record.call_args.kwargs["requester_id"] == "alice"
    assert record.call_args.kwargs["target_language"] == "fr"
    assert client.handle.await_count == 1
