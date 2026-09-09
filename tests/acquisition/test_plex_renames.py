from __future__ import annotations

import asyncio
from types import SimpleNamespace

from mpilot.acquisition.domain.plex_naming import PlexNamingContext
from mpilot.acquisition.services.plex_renames import (
    plex_rename_store,
    process_pending_plex_renames,
    register_plex_rename,
)


class FakeQbittorrentClient:
    files: list[SimpleNamespace] = []
    file_renames: list[dict] = []
    folder_renames: list[dict] = []
    torrent_renames: list[dict] = []
    torrent = SimpleNamespace(
        hash="abc123",
        name="Kill.Bill.2003-GRP",
        state="downloading",
        progress=0.5,
        size=8_000,
        num_seeds=10,
        dlspeed=100,
        eta=60,
        content_path=None,
        save_path="/media/Movies",
    )

    def __init__(self, *, host, username, password):
        self.host = host
        self.username = username
        self.password = password

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return None

    def auth_log_in(self):
        return None

    def torrents_info(self, torrent_hashes=None, **kwargs):
        if torrent_hashes == self.torrent.hash:
            return [self.torrent]
        return []

    def torrents_files(self, torrent_hash=None, **kwargs):
        assert torrent_hash == self.torrent.hash
        return list(self.files)

    def torrents_rename_file(self, **kwargs):
        self.file_renames.append(kwargs)

    def torrents_rename_folder(self, **kwargs):
        self.folder_renames.append(kwargs)

    def torrents_rename(self, **kwargs):
        self.torrent_renames.append(kwargs)
        self.torrent.name = kwargs["new_torrent_name"]


def _settings(tmp_path):
    return SimpleNamespace(
        qbit_url="http://qbit.test",
        qbit_username="user",
        qbit_password="pass",
        query_snapshot_dir=str(tmp_path / "query-snapshots"),
        plex_rename_store_path=str(tmp_path / "plex-renames.json"),
        plex_naming_enabled=True,
    )


def _reset_fake():
    FakeQbittorrentClient.files = []
    FakeQbittorrentClient.file_renames = []
    FakeQbittorrentClient.folder_renames = []
    FakeQbittorrentClient.torrent_renames = []
    FakeQbittorrentClient.torrent.name = "Kill.Bill.2003-GRP"


def test_process_pending_rename_uses_qbittorrent_apis_and_completes_intent(monkeypatch, tmp_path):
    _reset_fake()
    FakeQbittorrentClient.files = [
        SimpleNamespace(
            name=(
                "[Site]Kill.Bill.Vol.1.2003-GRP/"
                "[www.example]Kill.Bill.Vol.1.2003.1080p.BluRay.x264-GRP.mkv"
            ),
            size=8_000,
        ),
        SimpleNamespace(name="[Site]Kill.Bill.Vol.1.2003-GRP/Sample.mkv", size=100),
    ]
    monkeypatch.setattr(
        "mpilot.acquisition.services.plex_renames.qbittorrentapi.Client",
        FakeQbittorrentClient,
    )
    settings = _settings(tmp_path)
    register_plex_rename(
        settings,
        info_hash="ABC123",
        context=PlexNamingContext(
            title="Kill Bill: Vol. 1",
            year=2003,
            media_type="movie",
        ),
    )

    summary = asyncio.run(process_pending_plex_renames(settings))

    assert summary == {"status": "success", "processed_count": 1, "renamed_count": 1}
    assert FakeQbittorrentClient.file_renames == [
        {
            "torrent_hash": "abc123",
            "old_path": (
                "[Site]Kill.Bill.Vol.1.2003-GRP/"
                "[www.example]Kill.Bill.Vol.1.2003.1080p.BluRay.x264-GRP.mkv"
            ),
            "new_path": (
                "[Site]Kill.Bill.Vol.1.2003-GRP/"
                "Kill.Bill.Vol.1.2003.1080p.BluRay.x264-GRP.mkv"
            ),
        }
    ]
    assert FakeQbittorrentClient.folder_renames == [
        {
            "torrent_hash": "abc123",
            "old_path": "[Site]Kill.Bill.Vol.1.2003-GRP",
            "new_path": "Kill Bill - Vol. 1 (2003)",
        }
    ]
    assert FakeQbittorrentClient.torrent_renames == [
        {
            "torrent_hash": "abc123",
            "new_torrent_name": "Kill Bill - Vol. 1 (2003)",
        }
    ]
    assert plex_rename_store(settings).pending() == []


def test_process_keeps_magnet_intent_pending_until_file_metadata_arrives(monkeypatch, tmp_path):
    _reset_fake()
    monkeypatch.setattr(
        "mpilot.acquisition.services.plex_renames.qbittorrentapi.Client",
        FakeQbittorrentClient,
    )
    settings = _settings(tmp_path)
    register_plex_rename(
        settings,
        info_hash="abc123",
        context=PlexNamingContext(title="Example", year=2026, media_type="movie"),
    )

    summary = asyncio.run(process_pending_plex_renames(settings))

    assert summary == {"status": "success", "processed_count": 0, "renamed_count": 0}
    assert len(plex_rename_store(settings).pending()) == 1


def test_register_is_disabled_by_configuration(tmp_path):
    settings = _settings(tmp_path)
    settings.plex_naming_enabled = False

    result = register_plex_rename(
        settings,
        info_hash="abc123",
        context=PlexNamingContext(title="Example", year=2026, media_type="movie"),
    )

    assert result is None
    assert not (tmp_path / "plex-renames.json").exists()
