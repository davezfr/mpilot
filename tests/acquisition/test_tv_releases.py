from mpilot.acquisition.domain.tv_releases import (
    actual_title_matches_tv_result,
    classify_tv_release,
    validate_tv_episode_results,
    validate_tv_season_pack_results,
)
from mpilot.acquisition.models import SearchResult


def _result(title: str) -> SearchResult:
    return SearchResult(
        title=title,
        download_link=f"https://example.test/{abs(hash(title))}.torrent",
        verification_status="imdb_verified",
        verification_reason="title",
    )


def test_classify_tv_release_distinguishes_pack_episode_and_wrong_season():
    pack = classify_tv_release("Pluribus.S01.Complete.1080p.ATVP.WEB-DL.x265", season=1)
    plain_pack = classify_tv_release("Pluribus (2025) S01 1080p ATVP WEB-DL x265", season=1)
    episode = classify_tv_release("Pluribus.S01E01-E02.1080p.WEB-DL.x264", season=1)

    assert pack is not None and pack.scope == "season_pack"
    assert plain_pack is not None and plain_pack.scope == "season_pack"
    assert episode is not None and episode.scope == "episode" and episode.episodes == (1, 2)
    assert classify_tv_release("Pluribus.S02.1080p.WEB-DL.x264", season=1) is None
    assert classify_tv_release("Pluribus.S01-S02.Complete.1080p.WEB-DL.x264", season=1) is None


def test_tv_scope_validators_tag_only_exact_selected_scope():
    results = [
        _result("Pluribus.S01.Complete.1080p.WEB-DL.x264"),
        _result("Pluribus.S01E03.1080p.WEB-DL.x264"),
        _result("Pluribus.S02.Complete.1080p.WEB-DL.x264"),
    ]

    packs = validate_tv_season_pack_results(results, season=1)
    episodes = validate_tv_episode_results(results, season=1, episode=3)

    assert [result.title for result in packs] == ["Pluribus.S01.Complete.1080p.WEB-DL.x264"]
    assert packs[0].content_scope == "season_pack"
    assert packs[0].season == 1
    assert [result.title for result in episodes] == ["Pluribus.S01E03.1080p.WEB-DL.x264"]
    assert episodes[0].content_scope == "episode"
    assert episodes[0].episodes == [3]


def test_download_payload_scope_validation_rejects_same_show_wrong_season():
    expected = validate_tv_season_pack_results(
        [_result("Pluribus.S01.Complete.1080p.WEB-DL.x264")],
        season=1,
    )[0]

    assert actual_title_matches_tv_result("Pluribus.S01.1080p.WEB-DL.x264", expected) is True
    assert actual_title_matches_tv_result("Pluribus.S02.1080p.WEB-DL.x264", expected) is False
