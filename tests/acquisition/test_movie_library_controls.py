import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from mpilot.acquisition.services import movie_library_controls as controls
from mpilot.acquisition.exceptions import UpstreamServiceError


@pytest.fixture
def setup(tmp_path, monkeypatch):
    settings = SimpleNamespace(query_snapshot_dir=str(tmp_path / "queries"),
        lgbt_movie_path="/media/LGBT", movie_review_path="/media/Review",
        qbitlarr_save_path_movie="/media/Movies", qbitlarr_save_path_movie_4k="/media/4K",
        qbitlarr_save_path_tv="/media/TV", qbitlarr_extra_save_paths=["/media/LGBT", "/media/Review"],
        qbit_url="http://qbit.invalid", qbit_username="user", qbit_password="unused")
    monkeypatch.delenv("MPILOT_LIBRARY_ADMIN_REQUESTERS", raising=False)
    status = SimpleNamespace(hash="a" * 40, save_path="/media/LGBT")
    controls.record_library_download(settings, requester_id="alice", imdb_id="tt1234567", status=status,
        library_route={"library_id": "lgbt", "requested_path": "/media/LGBT"})
    client = MagicMock()
    client.__enter__.return_value = client
    monkeypatch.setattr(controls.qbittorrentapi, "Client", lambda **kwargs: client)
    torrent = SimpleNamespace(save_path="/media/LGBT", tags="requester.alice")
    monkeypatch.setattr(controls, "_get_torrent", lambda *args, **kwargs: torrent)
    return settings, status, client, torrent


def option(settings, *, requester="alice", label="Review"):
    buttons = controls.library_options(settings, info_hash="a" * 40, requester_id=requester)["buttons"]
    return next(b["callback_data"].split(":")[1] for b in buttons if label in b["text"])


def test_options_are_owned_and_publication_is_admin_only(setup, monkeypatch):
    settings, _, _, _ = setup
    with pytest.raises(LookupError):
        option(settings, requester="bob")
    buttons = controls.library_options(settings, info_hash="a" * 40, requester_id="alice")["buttons"]
    assert len(buttons) == 2
    assert all("Movies" not in b["text"] for b in buttons)
    monkeypatch.setenv("MPILOT_LIBRARY_ADMIN_REQUESTERS", "alice")
    assert option(settings, label="Movies")


def test_token_owner_expiry_and_configuration_checked_before_mutation(setup, monkeypatch):
    settings, _, client, _ = setup
    token = option(settings)
    with pytest.raises(LookupError):
        asyncio.run(controls.move_library(settings, token=token, requester_id="bob"))
    monkeypatch.setattr(controls.time, "time", lambda: 10**12)
    with pytest.raises(ValueError, match="expired"):
        asyncio.run(controls.move_library(settings, token=token, requester_id="alice"))
    client.torrents_set_location.assert_not_called()


def test_shared_torrent_move_rejected(setup):
    settings, _, client, torrent = setup
    torrent.tags = "requester.alice, requester.bob"
    with pytest.raises(PermissionError, match="Shared"):
        asyncio.run(controls.move_library(settings, token=option(settings), requester_id="alice"))
    client.torrents_set_location.assert_not_called()


def test_move_is_submitted_once_and_override_only_after_readback(setup):
    settings, _, client, torrent = setup
    token = option(settings)
    result = asyncio.run(controls.move_library(settings, token=token, requester_id="alice"))
    assert result["status"] == "submitted"
    assert controls.resolve_library_override(settings, "alice", "tt1234567") is None
    asyncio.run(controls.move_library(settings, token=token, requester_id="alice"))
    client.torrents_set_location.assert_called_once_with(location="/media/Review", torrent_hashes="a" * 40)
    torrent.save_path = "/media/Review"
    assert asyncio.run(controls.move_library(settings, token=token, requester_id="alice"))["status"] == "complete"
    assert controls.resolve_library_override(settings, "alice", "tt1234567") == "review"
    assert controls.resolve_library_override(settings, "bob", "tt1234567") is None


def test_ambiguous_failure_is_reconciled_without_repeating_move(setup):
    settings, _, client, _ = setup
    token = option(settings)
    client.torrents_set_location.side_effect = TimeoutError()
    with pytest.raises(UpstreamServiceError, match="unknown"):
        asyncio.run(controls.move_library(settings, token=token, requester_id="alice"))
    asyncio.run(controls.move_library(settings, token=token, requester_id="alice"))
    assert client.torrents_set_location.call_count == 1


def test_existing_download_does_not_claim_new_location(setup):
    settings, status, _, _ = setup
    route = controls.record_library_download(settings, requester_id="alice", imdb_id="tt1234567", status=status,
        library_route={"library_id": "review", "requested_path": "/media/Review"})
    assert route["status"] == "existing_elsewhere"
    assert route["actual_path"] == "/media/LGBT"


def test_status_refresh_keeps_only_registered_requesters_library_button(setup, monkeypatch):
    from mpilot.api import downloads_list
    from mpilot.acquisition.models import TorrentStatus
    from unittest.mock import AsyncMock
    settings, _, _, _ = setup
    request = SimpleNamespace(state=SimpleNamespace(auth_is_admin=True))
    monkeypatch.setattr(downloads_list, "get_settings", lambda: settings)
    status = TorrentStatus(name="Film", hash="a" * 40, state="pausedDL", progress=0, size=1, seeds=0)
    monkeypatch.setattr(downloads_list, "get_download_status_from_qbittorrent", AsyncMock(return_value=status))
    for requester, expected in [("alice", True), ("bob", False)]:
        result = asyncio.run(downloads_list.render_download_status_message("a" * 40, request, requester))
        assert any(b.callback_data.endswith(":library") for b in result.buttons) is expected


@pytest.mark.parametrize("library,label,path", [("french", "FR", "/media/FR"), ("movie_4k", "4K", "/media/4K"), ("movie", "Movies", "/media/Movies")])
def test_new_destinations_require_admin_and_overrides_keep_exact_directory(setup, monkeypatch, library, label, path):
    settings, _, client, torrent = setup
    settings.french_movie_path = "/media/FR"
    monkeypatch.setenv("MPILOT_LIBRARY_ADMIN_REQUESTERS", "alice")
    token = option(settings, label=label)
    # Permissions are rechecked when clicking an already offered option.
    monkeypatch.delenv("MPILOT_LIBRARY_ADMIN_REQUESTERS")
    with pytest.raises(PermissionError):
        asyncio.run(controls.move_library(settings, token=token, requester_id="alice"))
    client.torrents_set_location.assert_not_called()
    monkeypatch.setenv("MPILOT_LIBRARY_ADMIN_REQUESTERS", "alice")
    asyncio.run(controls.move_library(settings, token=token, requester_id="alice"))
    torrent.save_path = path
    asyncio.run(controls.move_library(settings, token=token, requester_id="alice"))
    assert controls.resolve_library_override(settings, "alice", "tt1234567") == library
    from mpilot.acquisition.services.movie_library import route_movie
    routed, result = route_movie(settings, requester_id="alice", imdb_id="tt1234567", title="Film.2160p")
    assert routed == path
    assert result.library_id == library
    monkeypatch.delenv("MPILOT_LIBRARY_ADMIN_REQUESTERS")
    assert controls.resolve_library_override(settings, "alice", "tt1234567") is None


def test_admin_sees_all_configured_movie_folders_and_removed_override_is_ignored(setup, monkeypatch):
    settings, _, _, torrent = setup
    settings.french_movie_path = "/media/FR"
    monkeypatch.setenv("MPILOT_LIBRARY_ADMIN_REQUESTERS", "alice")
    buttons = controls.library_options(settings, info_hash="a" * 40, requester_id="alice")["buttons"]
    assert len(buttons) == 5
    assert not any("TV" in b["text"] for b in buttons)
    token = option(settings, label="FR")
    torrent.save_path = "/media/FR"
    asyncio.run(controls.move_library(settings, token=token, requester_id="alice"))
    settings.french_movie_path = None
    assert controls.resolve_library_override(settings, "alice", "tt1234567") is None
