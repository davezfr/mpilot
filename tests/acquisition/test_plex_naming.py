from mpilot.acquisition.domain.plex_naming import (
    PlexNamingContext,
    PlexRenameOperation,
    TorrentContentFile,
    build_plex_rename_plan,
    format_media_heading,
    sanitize_plex_name,
)


def test_movie_plan_keeps_good_release_filename_and_normalizes_release_folder():
    context = PlexNamingContext(
        title="Kill Bill: Vol. 1",
        year=2003,
        media_type="movie",
    )

    plan = build_plex_rename_plan(
        [
            TorrentContentFile(
                "[Site]Kill.Bill.Vol.1.2003-GRP/"
                "Kill.Bill.Vol.1.2003.1080p.BluRay.x264-GRP.mkv",
                size=8_000,
            ),
            TorrentContentFile(
                "[Site]Kill.Bill.Vol.1.2003-GRP/"
                "Kill.Bill.Vol.1.2003.1080p.BluRay.x264-GRP.srt",
                size=20,
            ),
            TorrentContentFile("[Site]Kill.Bill.Vol.1.2003-GRP/Sample.mkv", size=100),
        ],
        context,
    )

    assert plan == [
        PlexRenameOperation(
            kind="folder",
            old_path="[Site]Kill.Bill.Vol.1.2003-GRP",
            new_path="Kill Bill - Vol. 1 (2003)",
        ),
    ]


def test_movie_plan_strips_only_ad_prefix_and_preserves_release_suffix():
    plan = build_plex_rename_plan(
        [
            TorrentContentFile(
                "[Site]Kill.Bill.Vol.1.2003-GRP/"
                "[www.example]Kill.Bill.Vol.1.2003.2160p.WEB-DL.DV.H265-GRP.mkv",
                size=8_000,
            ),
            TorrentContentFile(
                "[Site]Kill.Bill.Vol.1.2003-GRP/"
                "[www.example]Kill.Bill.Vol.1.2003.2160p.WEB-DL.DV.H265-GRP.srt",
                size=20,
            ),
        ],
        PlexNamingContext(title="Kill Bill: Vol. 1", year=2003, media_type="movie"),
    )

    assert plan == [
        PlexRenameOperation(
            kind="file",
            old_path=(
                "[Site]Kill.Bill.Vol.1.2003-GRP/"
                "[www.example]Kill.Bill.Vol.1.2003.2160p.WEB-DL.DV.H265-GRP.mkv"
            ),
            new_path=(
                "[Site]Kill.Bill.Vol.1.2003-GRP/"
                "Kill.Bill.Vol.1.2003.2160p.WEB-DL.DV.H265-GRP.mkv"
            ),
        ),
        PlexRenameOperation(
            kind="file",
            old_path=(
                "[Site]Kill.Bill.Vol.1.2003-GRP/"
                "[www.example]Kill.Bill.Vol.1.2003.2160p.WEB-DL.DV.H265-GRP.srt"
            ),
            new_path=(
                "[Site]Kill.Bill.Vol.1.2003-GRP/"
                "Kill.Bill.Vol.1.2003.2160p.WEB-DL.DV.H265-GRP.srt"
            ),
        ),
        PlexRenameOperation(
            kind="folder",
            old_path="[Site]Kill.Bill.Vol.1.2003-GRP",
            new_path="Kill Bill - Vol. 1 (2003)",
        ),
    ]


def test_single_file_movie_plan_adds_identity_without_discarding_original_name():
    plan = build_plex_rename_plan(
        [TorrentContentFile("strange_release_name.mkv", size=8_000)],
        PlexNamingContext(title="The General", year=1926, media_type="movie"),
    )

    assert plan == [
        PlexRenameOperation(
            kind="file",
            old_path="strange_release_name.mkv",
            new_path="The General (1926) - strange_release_name.mkv",
        )
    ]


def test_tv_plan_keeps_good_episode_names_and_normalizes_season_folder():
    context = PlexNamingContext(
        title="Example Show",
        year=2012,
        media_type="tv",
        season=1,
    )
    assert context.root_folder_name == "Season 01"
    assert context.torrent_name == "Example Show (2012) - Season 01"

    plan = build_plex_rename_plan(
        [
            TorrentContentFile("Example.Show.S01-GRP/Example.Show.S01E01.1080p.mkv", size=2_000),
            TorrentContentFile("Example.Show.S01-GRP/Sample.S01E01.mkv", size=20),
            TorrentContentFile("Example.Show.S01-GRP/Example.Show.S01E02.1080p.mkv", size=2_100),
        ],
        context,
    )

    assert plan == [
        PlexRenameOperation(
            kind="folder",
            old_path="Example.Show.S01-GRP",
            new_path="Season 01",
        ),
    ]


def test_tv_single_episode_uses_snapshot_episode_when_release_filename_is_messy():
    plan = build_plex_rename_plan(
        [TorrentContentFile("totally_messy_name.mp4", size=1_000)],
        PlexNamingContext(
            title="Example Show",
            year=2012,
            media_type="tv",
            season=2,
            episodes=(3,),
        ),
    )

    assert plan[0].new_path == "Example Show (2012) - S02E03 - totally_messy_name.mp4"


def test_tv_plan_strips_ad_prefix_and_preserves_episode_release_suffix():
    plan = build_plex_rename_plan(
        [
            TorrentContentFile(
                "Example.Show.S01-GRP/[Site]Example.Show.S01E01.1080p.WEB-DL.H264-GRP.mkv",
                size=2_000,
            ),
        ],
        PlexNamingContext(
            title="Example Show",
            year=2012,
            media_type="tv",
            season=1,
        ),
    )

    assert plan[0] == PlexRenameOperation(
        kind="file",
        old_path=(
            "Example.Show.S01-GRP/[Site]Example.Show.S01E01.1080p.WEB-DL.H264-GRP.mkv"
        ),
        new_path="Example.Show.S01-GRP/Example.Show.S01E01.1080p.WEB-DL.H264-GRP.mkv",
    )


def test_naming_ignores_unsafe_torrent_paths_and_non_video_payloads():
    context = PlexNamingContext(title="Example", year=2026, media_type="movie")

    assert build_plex_rename_plan(
        [
            TorrentContentFile("../outside.mkv", size=1_000),
            TorrentContentFile("Example/readme.txt", size=10),
        ],
        context,
    ) == []


def test_media_heading_uses_requested_card_icon_and_year():
    assert format_media_heading(title="Kill Bill: Vol. 1", year=2003, media_type="movie") == (
        "🎬 Kill Bill: Vol. 1 (2003)"
    )
    assert format_media_heading(title="Example Show", year=2012, media_type="tv") == (
        "📺 Example Show (2012)"
    )
    assert sanitize_plex_name("Kill Bill: Vol. 1") == "Kill Bill - Vol. 1"
