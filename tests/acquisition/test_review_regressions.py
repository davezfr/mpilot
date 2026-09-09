import asyncio
import importlib
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from mpilot.acquisition.domain.imdb_identity import validate_imdb_results
from mpilot.acquisition.domain.plex_naming import PlexNamingContext, TorrentContentFile, build_plex_rename_plan
from mpilot.acquisition.domain.tv_releases import classify_tv_release, validate_tv_season_pack_results
from mpilot.acquisition.models import SearchResult
from mpilot.acquisition.services.query_snapshots import QuerySnapshotStore
from mpilot.core.json_store import LockedJsonStore
from mpilot.mcp.acquisition_helpers import _snapshot_result_download_link
from mpilot.runtime import MediaWorkflowRuntime
from mpilot.acquisition.exceptions import UpstreamServiceError


def result(title, key='one'):
    return SearchResult(title=title, download_link=f'https://example.test/{key}.torrent', seeders=20)


def test_multiseason_range_is_not_one_complete_season():
    rows = validate_imdb_results([result('Example.Show.S01-03.Complete.1080p.WEB-DL')], imdb_id='tt1234567', canonical_title='Example Show', title_aliases=[], year=2020, media_type='tv').verified_results
    assert validate_tv_season_pack_results(rows, season=1) == []


def test_partial_episode_pack_is_not_complete_season():
    actual = classify_tv_release('Example.Show.S01E01-E03.Pack.1080p', season=1)
    assert actual.scope == 'episode' and actual.episodes == (1, 2, 3)


def test_adjacent_episode_tokens_do_not_invent_missing_episode():
    actual = classify_tv_release('Example.Show.S01E01E03.1080p', season=1)
    assert actual.episodes == (1, 3)


def test_language_subtitles_follow_video_rename():
    stem = '[Site]Example.Movie.2026.1080p'
    files = [TorrentContentFile(stem + '.mkv', 1000), TorrentContentFile(stem + '.en.srt', 10), TorrentContentFile(stem + '.zh.ass', 10)]
    plan = build_plex_rename_plan(files, PlexNamingContext(title='Example Movie', media_type='movie', year=2026))
    assert {op.old_path for op in plan} == {f.path for f in files}


def test_empty_latest_search_does_not_download_previous_season(tmp_path):
    store = QuerySnapshotStore(tmp_path)
    store.create(query_id='review', request={}, status='tv_season_pack_ready', reason='season1', results=[result('Example.Show.S01.Complete.1080p')])
    store.append(query_id='review', status='tv_season_empty', reason='season2_empty', results=[], metadata={'season': 2})
    with pytest.raises(ValueError):
        _snapshot_result_download_link(store.read('review').model_dump(), 1, 2)


def test_previous_selection_rejected_after_result_set_changes(tmp_path):
    store = QuerySnapshotStore(tmp_path)
    first = result('Example.Show.S01.Complete.1080p', 'season1')
    store.create(query_id='review', request={}, status='tv_season_pack_ready', reason='season1', results=[first])
    saved_choice = {'query_id': 'review', 'result_index': 1}
    store.append(query_id='review', status='tv_season_pack_ready', reason='season2', results=[result('Example.Show.S02.Complete.1080p', 'season2')])
    with pytest.raises(ValueError, match='stale'):
        _snapshot_result_download_link(store.read(saved_choice['query_id']).model_dump(), saved_choice['result_index'], 1)
    with pytest.raises(ValueError, match='snapshot_version is required'):
        _snapshot_result_download_link(store.read(saved_choice['query_id']).model_dump(), saved_choice['result_index'])


@pytest.mark.parametrize('kind', ['shared_json', 'runtime'])
def test_store_lock_excludes_other_thread(tmp_path, kind):
    store = LockedJsonStore(tmp_path / 'test.json') if kind == 'shared_json' else MediaWorkflowRuntime(tmp_path / 'runtime')
    entered_first, entered_second, release_first = threading.Event(), threading.Event(), threading.Event()
    def first():
        with store._store_lock():
            with store._store_lock():
                pass
            entered_first.set()
            assert release_first.wait(3)
    def second():
        assert entered_first.wait(3)
        with store._store_lock():
            entered_second.set()
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(first)
        assert entered_first.wait(3)
        b = pool.submit(second)
        try:
            overlapping = entered_second.wait(0.25)
        finally:
            release_first.set()
        a.result(timeout=3)
        b.result(timeout=3)
    assert not overlapping, 'Two different threads entered the protected transaction at the same time'


def test_episode_fallback_keeps_broad_results_when_refinement_fails(monkeypatch):
    module = importlib.import_module('mpilot.api.tv_season_search')
    async def failed(*args, **kwargs):
        raise UpstreamServiceError('temporary search outage')
    monkeypatch.setattr(module, '_search_tv_releases', failed)
    broad = [result(f'Example.Show.S01E{n:02d}.1080p.WEB-DL.H.264', str(n)) for n in (1, 2, 3)]
    output = asyncio.run(module._episode_fallback_results(SimpleNamespace(prefer_resolution='1080p', prefer_source='WEB-DL', prefer_codec='H.264', min_seeders=5), imdb_id='tt1234567', canonical_title='Example Show', season=1, categories=[5040], requested_resolution=None, prefer_premium=False, identity_context=dict(imdb_id='tt1234567', canonical_title='Example Show', title_aliases=[], year=2020, media_type='tv'), broad_results=broad))
    assert len(output) == 3


def test_complementary_display_order_matches_download_selection(monkeypatch, tmp_path):
    from starlette.requests import Request
    module = importlib.import_module('mpilot.api.complementary_search')
    store = QuerySnapshotStore(tmp_path)
    store.create(query_id='review-complementary', request={'query':'tt1234567','input':'tt1234567','canonical_title':'Example Movie','canonical_year':2026,'media_type':'movie'}, status='imdb_empty', reason='empty', results=[])
    settings = SimpleNamespace(query_snapshot_dir=str(tmp_path), prowlarr_complementary_indexer_ids=[1], prefer_resolution='1080p', prefer_source='WEB-DL', prefer_codec='H.264', min_seeders=5, manual_result_limit=4, choice_style='hermes-default')
    async def metadata(*args, **kwargs):
        return {'canonical_title':'Example Movie','year':2026,'media_type':'movie','title_aliases':[]}
    async def search(*args, **kwargs):
        return [result('Example.Movie.2026.1080p.WEB-DL.H.264-LOW', 'low').model_copy(update={'seeders':1}), result('Example.Movie.2026.1080p.WEB-DL.H.264-BEST', 'best').model_copy(update={'seeders':100})]
    monkeypatch.setattr(module, 'get_settings', lambda: settings)
    monkeypatch.setattr(module, 'resolve_imdb_metadata', metadata)
    monkeypatch.setattr(module, 'search_prowlarr', search)
    response = asyncio.run(module.complementary_search('review-complementary', Request({'type':'http','state':{'auth_is_admin':True}})))
    displayed = response.results[0]
    actual_link = _snapshot_result_download_link(store.read('review-complementary').model_dump(), displayed.index, response.snapshot_version)
    assert actual_link == displayed.download_link


@pytest.mark.parametrize('marker', ['S01-03', 'Season 1-3', 'Saison 1-3', 'Temporada 1-3', 'Staffel 1-3'])
def test_all_supported_season_range_languages_reject_multiseason(marker):
    assert classify_tv_release(f'Example.Show.{marker}.Complete', season=1) is None


def test_sidecar_suffix_preserved_without_matching_similar_release():
    stem = '[Site]Example.Movie.2026.1080p'
    files = [TorrentContentFile(stem + ext, 100) for ext in
             ['.mkv', '.en.srt', '.zh.ass', '.forced.srt', '.en.forced.srt', '.extended.en.srt', 'Other.en.srt']]
    plan = build_plex_rename_plan(files, PlexNamingContext(title='Example Movie', media_type='movie', year=2026))
    renamed = {op.old_path: op.new_path for op in plan}
    video_stem = renamed[stem + '.mkv'][:-4]
    for suffix in ['.en.srt', '.zh.ass', '.forced.srt', '.en.forced.srt']:
        assert renamed[stem + suffix] == video_stem + suffix
    assert stem + '.extended.en.srt' not in renamed
    assert stem + 'Other.en.srt' not in renamed


def test_fallback_only_searches_missing_episodes_and_keeps_existing_on_failure(monkeypatch):
    module = importlib.import_module('mpilot.api.tv_season_search')
    calls = []
    async def search(*args, **kwargs):
        calls.append(kwargs['episode'])
        raise UpstreamServiceError('temporary outage')
    monkeypatch.setattr(module, '_search_tv_releases', search)
    output = asyncio.run(module._episode_fallback_results(
        SimpleNamespace(prefer_resolution='1080p', prefer_source='WEB-DL', prefer_codec='H.264', min_seeders=5),
        imdb_id='tt1234567', canonical_title='Example Show', season=1, categories=[5040],
        requested_resolution=None, prefer_premium=False,
        identity_context=dict(imdb_id='tt1234567', canonical_title='Example Show', title_aliases=[], year=2020, media_type='tv'),
        broad_results=[result(f'Example.Show.S01E{n:02d}.1080p.WEB-DL.H.264', str(n)) for n in (1, 3)],
    ))
    assert calls == [2]
    assert {ep for row in output for ep in row.episodes} == {1, 3}


def test_snapshot_concurrent_append_retains_every_result_set(tmp_path):
    store = QuerySnapshotStore(tmp_path)
    store.create(query_id='parallel', request={}, status='ready', reason='initial', results=[])
    barrier = threading.Barrier(8)
    def append(index):
        barrier.wait(timeout=3)
        # Separate instances exercise the file lock as well as shared-instance use.
        target = store if index % 2 else QuerySnapshotStore(tmp_path)
        target.append(query_id='parallel', status='ready', reason=f'worker-{index}', results=[result(str(index), str(index))])
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(append, range(8)))
    entries = store.read('parallel').snapshots
    assert [entry.version for entry in entries] == list(range(1, 10))
    assert {entry.reason for entry in entries[1:]} == {f'worker-{index}' for index in range(8)}


@pytest.mark.parametrize('episode', [None, 3])
def test_native_tv_scope_reaches_actual_http_request(monkeypatch, episode):
    import httpx
    from mpilot.acquisition.models import SearchRequest
    module = importlib.import_module('mpilot.acquisition.services.prowlarr')
    captured = []
    def transport(request):
        captured.append(request)
        return httpx.Response(200, json=[])
    real_client = httpx.AsyncClient
    monkeypatch.setattr(module.httpx, 'AsyncClient', lambda **kwargs: real_client(transport=httpx.MockTransport(transport), **kwargs))
    settings = SimpleNamespace(prowlarr_url='https://prowlarr.test', prowlarr_api_key='test',
                               request_timeout_seconds=1, prowlarr_download_url=None)
    asyncio.run(module._search_prowlarr_request(
        SearchRequest(query='{ImdbId:tt1234567}', media_type='tv', season=2, episode=episode),
        settings, search_type='tvsearch',
    ))
    assert len(captured) == 1
    request = captured[0]
    assert request.url.path == '/api/v1/search'
    params = request.url.params
    expected = '{ImdbId:tt1234567} {Season:2}' + (' {Episode:3}' if episode else '')
    assert params['query'] == expected and params['type'] == 'tvsearch'
    assert 'season' not in params and 'episode' not in params


@pytest.mark.parametrize('query_id', ['missing', '../invalid'])
def test_api_numbered_download_unknown_query_is_client_error(monkeypatch, tmp_path, query_id):
    from fastapi.testclient import TestClient
    from mpilot.api.main import app
    monkeypatch.setenv('MPILOT_ALLOW_UNAUTHENTICATED_LOOPBACK', 'true')
    module = importlib.import_module('mpilot.api.download')
    monkeypatch.setattr(module, 'get_settings', lambda: SimpleNamespace(query_snapshot_dir=str(tmp_path)))
    response = TestClient(app).post('/download', json={'query_id': query_id, 'result_index': 1, 'snapshot_version': 1})
    assert response.status_code == 400
    assert 'query_id was not found' in response.text


@pytest.fixture
def download_harness(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from mpilot.api.main import app
    monkeypatch.setenv('MPILOT_ACQUISITION_API_KEY', '')
    monkeypatch.setenv('QBITLARR_API_KEY', '')
    monkeypatch.setenv('MPILOT_ACQUISITION_REQUESTER_API_KEYS', '{"alice":"test-alice","bob":"test-bob"}')
    module = importlib.import_module('mpilot.api.download')
    monkeypatch.setattr(module, 'get_settings', lambda: SimpleNamespace(query_snapshot_dir=str(tmp_path)))
    row = result('Example.Show.S01.Complete.1080p').model_copy(update={'verification_status': 'imdb_verified'})
    store = QuerySnapshotStore(tmp_path)
    store.create(query_id='bound', request={'requester_id': 'alice'}, status='ready', reason='first', results=[row])
    queued = []
    async def context(*args, **kwargs):
        return None, {}
    async def queue(link, *args, **kwargs):
        queued.append(link)
    monkeypatch.setattr(module, '_resolve_download_context', context)
    monkeypatch.setattr(module, 'add_download_to_qbittorrent', queue)
    return TestClient(app), store, queued, row


@pytest.mark.parametrize('version', [None, 1])
def test_api_stale_or_missing_binding_never_queues(download_harness, version):
    client, store, queued, _ = download_harness
    store.append(query_id='bound', status='empty', reason='second', results=[])
    body = {'query_id': 'bound', 'result_index': 1}
    if version is not None:
        body['snapshot_version'] = version
    response = client.post('/download', headers={'X-API-Key': 'test-alice'}, json=body)
    assert response.status_code == 400
    assert not queued


def test_api_rejects_link_resolved_before_result_set_changed(download_harness):
    client, store, queued, row = download_harness
    store.append(query_id='bound', status='ready', reason='second', results=[row])
    response = client.post('/download', headers={'X-API-Key': 'test-alice'},
                           json={'query_id': 'bound', 'download_link': row.download_link, 'snapshot_version': 1})
    assert response.status_code == 400
    assert 'stale' in response.text and not queued


def test_api_versioned_index_still_enforces_requester(download_harness):
    client, _, queued, _ = download_harness
    response = client.post('/download', headers={'X-API-Key': 'test-bob'},
                           json={'query_id': 'bound', 'result_index': 1, 'snapshot_version': 1})
    assert response.status_code == 400 and not queued


def test_cli_preserves_result_binding_to_http_request():
    import io
    import json
    import httpx
    from mpilot.acquisition.cli import main
    from mpilot.acquisition.client import AcquisitionApiClient
    requests = []
    def transport(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={'status': 'success'})
    client = AcquisitionApiClient('https://mpilot.test', transport=httpx.MockTransport(transport))
    code = main(['download', '--query-id', 'bound', '--result-index', '2', '--snapshot-version', '7'],
                client_factory=lambda args: client, stdout=io.StringIO(), stderr=io.StringIO())
    assert code == 0
    assert requests[0]['query_id'] == 'bound'
    assert requests[0]['result_index'] == 2
    assert requests[0]['snapshot_version'] == 7
    assert requests[0]['download_link'] is None


def test_plex_episode_identity_reuses_discrete_and_range_parser():
    from mpilot.acquisition.domain.plex_naming import _episode_identity, _identity_prefix
    context = PlexNamingContext(title='Example Show', media_type='tv', season=1)
    assert _episode_identity('Example.Show.S01E01E03.mkv', context) == (1, (1, 3))
    assert _episode_identity('Example.Show.S01E01-E03.mkv', context) == (1, (1, 2, 3))
    assert _episode_identity('Example.Show.1x01-03.mkv', context) == (1, (1, 2, 3))
    assert _episode_identity('Example.Show.1x01x03.mkv', context) == (1, (1, 3))
    generated = _identity_prefix(context, (1, (1, 3)))
    assert classify_tv_release(generated, season=1).episodes == (1, 3)


def test_api_versioned_index_resolves_exact_link(download_harness):
    client, _, queued, row = download_harness
    response = client.post('/download', headers={'X-API-Key': 'test-alice'},
                           json={'query_id': 'bound', 'result_index': 1, 'snapshot_version': 1})
    assert response.status_code == 200
    assert queued == [row.download_link]
