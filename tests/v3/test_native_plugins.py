"""Controller acceptance against MP 3.2.4's real SDK and transport factories.

Cloud replies and authentication principals are synthetic. No live service is used.
"""
import importlib
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

if os.environ.get("MP_V3_TEST_HOST") != "1":
    pytest.skip("Requires isolated MP V3 dependencies", allow_module_level=True)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def native_plugins(native_host_composition):
    import app.plugins
    app.plugins.__path__.append(str(ROOT / "plugins.v3"))
    return SimpleNamespace(
        sbb=importlib.import_module("app.plugins.symediabatchbridge"),
        douban=importlib.import_module("app.plugins.doubanrankplusoptimized"),
    )


def test_native_plugin_initialization_models_and_stop(native_plugins, monkeypatch):
    from app.sdk.plugin import _PluginBase
    for cls in (native_plugins.sbb.SymediaBatchBridge, native_plugins.douban.DoubanRankPlusOptimized):
        plugin = cls()
        assert isinstance(plugin, _PluginBase)
        monkeypatch.setattr(plugin, 'get_data', lambda *_args, **_kw: None)
        monkeypatch.setattr(plugin, 'update_config', lambda *_args, **_kw: True)
        plugin.init_plugin(None)
        assert plugin.get_state() is False
        assert plugin.get_form() and plugin.get_page() is not None
        assert plugin.get_api() and all(a.get('response_model') for a in plugin.get_api())
        plugin.stop_service()
        plugin.stop_service()
        assert plugin.get_state() is False


def test_enabled_sbb_constructs_real_host_adapters_without_network(native_plugins, monkeypatch, tmp_path):
    p = native_plugins.sbb.SymediaBatchBridge()
    monkeypatch.setattr(p, 'get_data_path', lambda: tmp_path/'plugin-data')
    local = tmp_path/'organized'
    local.mkdir()
    config = {'enabled': True, 'local_root': str(local), 'storage': 'u115',
              'staging': '/MP-staging', 'cd2_prefix': '/115', 'inbox': '/115/SA',
              'cd2_address': 'http://127.0.0.1:19798', 'cd2_token': 'synthetic-token', 'interval': 1}
    p.init_plugin(config)
    assert p.get_state(), p._message
    services = p.get_service()
    assert len(services) == 2 and len({s['id'] for s in services}) == 2
    first = p._runtime
    assert first.host.downloads.__class__.__module__.startswith('app.db.')
    p.init_plugin(config)
    assert first.stop.is_set() and p.get_state()
    p.stop_service()
    assert not p.get_state() and p.get_service() == []


@pytest.mark.parametrize('mode', ['disconnect', 'redirect', 'limited', 'success'])
def test_native_requests_wire_boundary(native_plugins, monkeypatch, tmp_path, mode):
    import requests
    from app.modules.filemanager.storages.u115 import U115Pan
    from app.plugins.symediabatchbridge.cloud_requests import NativeOperations
    from app.plugins.symediabatchbridge.cooldown import Cooldown, CloudRequestError, CloudCooldown
    from app.plugins.symediabatchbridge.store import Store

    provider = U115Pan()
    auth_calls, wire_calls = [], []
    original_request = type(provider)._request_api
    monkeypatch.setattr(provider, '_check_session', lambda: auth_calls.append(True))
    def send(_adapter, request, **kwargs):
        wire_calls.append(request)
        if mode == 'disconnect':
            raise requests.ConnectionError('synthetic disconnect')
        response = requests.Response()
        response.request = request
        response.status_code = {'redirect': 307, 'limited': 429}.get(mode, 200)
        response.headers = {'Location': 'https://proapi.115.com/redirect', 'Retry-After': '3600'}
        response._content = json.dumps({'state': True, 'code': 0, 'data': {'status': 2, 'file_id': '123'}}).encode()
        return response
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    store = Store(tmp_path)
    boundary = NativeOperations(provider, Cooldown(store), Event())
    boundary._validate_operation('get_folder')
    boundary._validate_operation('upload')
    if mode == 'success':
        assert boundary.request('POST', '/open/upload/init', data={'file_name': 'test.mkv'})['data']['status'] == 2
    else:
        error = CloudCooldown if mode == 'limited' else CloudRequestError
        with pytest.raises(error):
            boundary.request('POST', '/open/upload/init', data={'file_name': 'test.mkv'})
    assert auth_calls and len(wire_calls) == 1
    assert type(provider)._request_api is original_request
    assert boundary.native is not provider and '_request_api' not in provider.__dict__
    if mode == 'limited':
        restored = NativeOperations(provider, Cooldown(Store(tmp_path)), Event())
        with pytest.raises(CloudCooldown):
            restored.request('POST', '/open/upload/init', data={'file_name': 'another.mkv'})
        assert len(wire_calls) == 1
    provider.close()


def test_native_dynamic_route_registration_auth_and_raw_ui(native_plugins):
    from fastapi import FastAPI, Header, HTTPException
    from fastapi.testclient import TestClient
    from app.api.deps import get_current_active_user
    from app.adapters.web.plugin.routes import FastAPIDynamicRouteRegistry

    plugin = native_plugins.sbb.SymediaBatchBridge()
    plugin.init_plugin(None)
    app = FastAPI()
    def principal(authorization: str = Header(default='')):
        if authorization not in ('Bearer admin', 'Bearer reader'):
            raise HTTPException(401)
        return SimpleNamespace(is_active=True, is_superuser=authorization == 'Bearer admin')
    app.dependency_overrides[get_current_active_user] = principal
    def key_only():
        raise HTTPException(403)
    def apis(_):
        return [dict(a, path='/SymediaBatchBridge'+a['path']) for a in plugin.get_api()]
    registry = FastAPIDynamicRouteRegistry(app, lambda: ['SymediaBatchBridge'], apis,
                                          principal, key_only, '/api/v1/plugin', Mock())
    for _ in range(2):
        registry.update('SymediaBatchBridge', 'add')
    assert len([r for r in app.routes if getattr(r, 'path', '').startswith('/api/v1/plugin/')]) == len(plugin.get_api())
    with TestClient(app) as client:
        url = '/api/v1/plugin/SymediaBatchBridge/ui'
        assert client.post(url, json={}).status_code == 401
        assert client.post(url, json={}, headers={'Authorization': 'Bearer reader'}).status_code == 403
        response = client.post(url, json={}, headers={'Authorization': 'Bearer admin'})
        assert response.status_code == 200
        assert {'success', 'message', 'view', 'page'} <= response.json().keys()
        assert 'data' not in response.json()
    registry.update('SymediaBatchBridge', 'remove')
    assert not any(getattr(r, 'path', '').startswith('/api/v1/plugin/') for r in app.routes)
    plugin.stop_service()


def test_actual_v3_transfer_record_notification_identity(native_plugins):
    from app.db.models.transferhistory import TransferHistory
    from app.schemas.types import MediaSource
    from app.plugins.symediabatchbridge.media import history_media, notification_media

    row = TransferHistory(id=1, title='Work', year='2026', type='电视剧',
                          media_source=MediaSource.TMDB.value, media_id='123',
                          seasons='S01', episodes='E02', dest='/media/Work/Season 1/Work.S01E02.mkv')
    media = history_media(row)
    assert media['media_id'] == '123' and media['media_source'] == MediaSource.TMDB.value
    lines, _ = notification_media({'title': 'Work', 'media_files': [dict(media, file='Work.S01E02.mkv')]}, {})
    assert 'S01E02' in lines[0] and 'Work' in lines[0]


@pytest.mark.parametrize('television', [False, True])
def test_douban_native_create_boundary_keeps_wash_contract(native_plugins, monkeypatch, television):
    from app.sdk.media import MediaInfo, MetaInfo
    from app.schemas.types import MediaSource, MediaType
    from app.application.subscription.contract import SubscriptionPatch
    p = native_plugins.douban.DoubanRankPlusOptimized()
    monkeypatch.setattr(p, 'get_data', lambda *_: None)
    p.init_plugin(None)
    media = MediaInfo(title='Work', year='2026', type=MediaType.TV if television else MediaType.MOVIE,
                      media_source=MediaSource.TMDB, media_id='123', tmdb_id=123, vote_average=8)
    captured = []
    monkeypatch.setattr(p.subscribechain, 'exists', lambda **_: False)
    def capture(context):
        captured.append(context)
        SubscriptionPatch(context.options)  # Real V3 whitelist: legacy tmdbid would fail here.
        return 'synthetic stop before external recognition and database write'
    monkeypatch.setattr(p.subscribechain, '_SubscribeChain__recognize_subscribe_media', capture)
    p._DoubanRankPlusOptimized__checke_and_add_subscribe(MetaInfo('Work'), media, 2 if television else None, '/library')
    context = captured[0]
    assert (context.media_source, context.media_id) == (MediaSource.TMDB, '123')
    assert context.season == (2 if television else None)
    assert context.options == {'save_path': '/library', 'best_version': 1, 'best_version_full': 0}
    assert type(context.options['best_version']) is int and type(context.options['best_version_full']) is int
    p.stop_service()


def test_douban_completion_guard_accepts_native_event_snapshot(native_plugins, monkeypatch):
    from app.application.subscription.contract import SubscriptionSnapshot
    from app.schemas.event import SubscribeCompletionCheckContractData, SubscribeCompletionCheckEventData
    from app.schemas.types import MediaSource, MediaType
    from app.sdk.media import MediaInfo, MetaInfo

    mod = native_plugins.douban
    plugin = mod.DoubanRankPlusOptimized()
    monkeypatch.setattr(plugin, 'get_data', lambda *_: None)
    plugin.init_plugin({'enabled': True})
    current = SubscriptionSnapshot(id=1, name='Work', type=MediaType.MOVIE.value, year='2024',
                                   media_source=MediaSource.TMDB, media_id='123', username=plugin.plugin_name,
                                   date='2024-01-01 00:00:00', best_version=1, best_version_full=0, state='R')
    media = MediaInfo(title='Work', year='2024', type=MediaType.MOVIE,
                      media_source=MediaSource.TMDB, media_id='123', release_date='2024-01-01')
    monkeypatch.setattr(plugin.subscribechain, 'subscription_repository', SimpleNamespace(get=lambda _: current))
    monkeypatch.setattr(plugin.mediachain, 'recognize_media', Mock(return_value=media))
    monkeypatch.setattr(plugin.mediachain, 'media_exists', Mock(return_value=None))
    raw = SubscribeCompletionCheckEventData(subscribe=current, mediainfo=media, meta=MetaInfo('Work'))
    event = SimpleNamespace(event_data=SubscribeCompletionCheckContractData.model_validate({
        'subscribe': current.to_dict(), 'mediainfo': media,
    }))
    plugin.check_subscription_completion(event)
    assert event.event_data.cancel
    monkeypatch.setattr(plugin.mediachain, 'media_exists', Mock(return_value=SimpleNamespace(
        server='Emby', itemid='100', type=MediaType.MOVIE, seasons=None)))
    monkeypatch.setattr(mod, 'MediaServerChain', lambda: SimpleNamespace(iteminfo=lambda *_: SimpleNamespace(
        media_source=MediaSource.TMDB, media_id='123')))
    event.event_data.cancel = False
    plugin.check_subscription_completion(event)
    assert not event.event_data.cancel, event.event_data.reason
    plugin.check_subscription_completion(SimpleNamespace(event_data=raw))
    assert not raw.cancel
    plugin.stop_service()


def test_douban_expiration_deletes_only_active_row_in_native_database(native_plugins, monkeypatch, tmp_path):
    from app.db.models.downloadhistory import DownloadHistory
    from app.db.models.subscribe import Subscribe
    from app.db.models.subscribehistory import SubscribeHistory
    from app.db.session import SessionFactory
    from app.schemas.types import MediaType

    mod = native_plugins.douban
    p = mod.DoubanRankPlusOptimized()
    data = {"history": [{"title": "Expiry fixture"}]}
    monkeypatch.setattr(p, "get_data", lambda key: deepcopy(data.get(key)))
    monkeypatch.setattr(p, "save_data", lambda key, value: data.__setitem__(key, deepcopy(value)))
    p.init_plugin(None)
    p._enabled = True
    monkeypatch.setattr(p, "_recognize_subscription", lambda _: (None, None))
    fields = dict(media_source="themoviedb", media_id="998899", type=MediaType.MOVIE.value)
    file = tmp_path / "download.mkv"
    file.write_bytes(b"synthetic media")
    with SessionFactory() as session:
        active = Subscribe(name="Expiry fixture", username=p.plugin_name, state="R", best_version=1,
                           date="2020-01-01", **fields)
        history = SubscribeHistory(name=active.name, username=p.plugin_name, **fields)
        download = DownloadHistory(path=str(file), title=active.name, **fields)
        session.add_all([active, history, download])
        session.flush()
        active_id, history_id, download_id = active.id, history.id, download.id
        session.commit()
    p.check_wash_deadlines()
    with SessionFactory() as session:
        assert session.get(Subscribe, active_id) is None
        assert session.get(SubscribeHistory, history_id) is not None
        assert session.get(DownloadHistory, download_id) is not None
    assert data["subscription_expirations"][str(active_id)]["status"] == "removed"
    assert data["history"] == [{"title": "Expiry fixture"}]
    assert file.read_bytes() == b"synthetic media"


def test_old_unrecognized_douban_rss_id_does_not_become_recognized_primary_identity(native_plugins, monkeypatch):
    from app.sdk.media import MediaInfo
    from app.schemas.types import MediaSource, MediaType
    mod = native_plugins.douban
    p = mod.DoubanRankPlusOptimized()
    old = {'unique': 'old-rss', 'title': 'Work', 'year': '2026', 'type': MediaType.MOVIE.value,
           'tmdbid': '0', 'doubanid': '456', 'status': mod.Status.UNRECOGNIZED.value}
    data = {'history': [old]}
    monkeypatch.setattr(p, 'get_data', lambda key: deepcopy(data.get(key)))
    monkeypatch.setattr(p, 'save_data', lambda key, val: data.__setitem__(key, deepcopy(val)))
    p.init_plugin(None)
    history = deepcopy(data['history'])
    previous, payload = deepcopy(history[0]), deepcopy(history[0])
    media = MediaInfo(title='Work', year='2026', type=MediaType.MOVIE,
                      media_source=MediaSource.TMDB, media_id='123', tmdb_id=123, vote_average=8)
    monkeypatch.setattr(p.mediachain, 'recognize_media', lambda **_: media)
    monkeypatch.setattr(p.subscribechain, 'exists', lambda **_: False)
    add = Mock(return_value=(12, 'ok'))
    monkeypatch.setattr(p.subscribechain, 'add', add)
    p._DoubanRankPlusOptimized__process_item({'title': 'Work', 'year': '2026', 'doubanid': '456'},
        {'source': 'https://rss.invalid'}, previous, payload, history, {})
    assert payload['status'] == mod.Status.SUBSCRIPTION_ADDED.value
    assert add.call_count == 1
    assert payload['identity']['media_id'] == '123'
    assert data['history_legacy_backup'][0] == old
    p.stop_service()


def test_real_sdk_migration_preserves_all_receipts_and_flat_media(native_plugins, tmp_path):
    from app.schemas.types import MediaSource
    from app.plugins.symediabatchbridge.store import Store
    initial = Store(tmp_path)
    job = {'id': 'legacy', 'state': 'waiting_upload', 'title': 'Work', 'next_check': 321.5,
           'media': {'tmdbid': '123'},
           'media_files': [{'file': 'Work.S01E01.mkv', 'title': 'Work', 'tmdbid': '123'}],
           'owned_candidates': [{'local': '/media/Work.mkv', 'media': {'tmdbid': '123'}}],
           'files': [{'local': '/media/Work.mkv', 'relative': 'Work.mkv', 'size': 123,
                      'sha1': 'a'*40, 'preid': 'b'*40, 'signature': [1, 2, 3, 4],
                      'instant_misses': 24, 'instant_requests': 26, 'next_attempt': 555,
                      'normal_upload': {'upload_id': 'synthetic-upload-id', 'parts': [{'number': 1, 'etag': 'abc'}]},
                      'receipt': {'fileid': '456', 'method': 'normal'}, 'uploaded': True}],
           'work_handoffs': [{'tmdbid': '123', 'directory_id': '789', 'destination': '/inbox/Work',
                              'move_requested': True, 'move_receipt': {'id': '789'}}],
           'routing': {'local_root': '/media', 'storage': 'u115'}, 'cleanup_local': True}
    with sqlite3.connect(initial.path) as db:
        db.execute('DELETE FROM meta WHERE key=?', (Store.MEDIA_IDENTITY_MARKER,))
        db.execute('INSERT INTO batches VALUES (?,?,?,?,?,?)', ('legacy', 'source-1', json.dumps(job), 20, job['state'], 321.5))
        for key, value in [('cursor', [12, '2026-11-06']), ('u115_cloud_cooldown', {'until': 9999999999})]:
            db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, json.dumps(value)))
        db.execute("INSERT INTO notices(batch,scope,at,body,attempts,next_at,submitted_at) VALUES ('legacy','error',1,'{\"text\":\"original\"}',3,777,0)")
        db.execute("INSERT INTO incoming_transfers(history_id,received_at,context) VALUES (88,1,'{\"cleanup_local\":true}')")
        db.execute("INSERT INTO activity(batch,at,body) VALUES ('legacy',1,'{\"kind\":\"normal\"}')")
    def snapshot(path):
        with sqlite3.connect(path) as db:
            return {table: db.execute('SELECT * FROM '+table+' ORDER BY 1').fetchall()
                    for table in ('meta', 'batches', 'notices', 'incoming_transfers', 'activity')}
    before = snapshot(initial.path)
    with initial.worker_lock() as acquired:
        assert acquired
        Store(tmp_path)
        assert snapshot(initial.path) == before
    restored = Store(tmp_path)
    after = restored.get('legacy')
    assert after['media']['media_source'] == MediaSource.TMDB.value
    assert after['media_files'][0]['media_id'] == '123'
    assert after['media_files'][0]['media_source'] == MediaSource.TMDB.value
    assert after['files'] == job['files'] and after['work_handoffs'] == job['work_handoffs']
    for field in ('routing', 'next_check', 'state', 'cleanup_local'):
        assert after[field] == job[field]
    current = snapshot(restored.path)
    for table in ('notices', 'incoming_transfers', 'activity'):
        assert current[table] == before[table]
    assert dict(before['meta']).items() <= dict(current['meta']).items()
    backup = restored.path.with_name(restored.path.name+'.pre-v3-media-identity.bak')
    assert snapshot(backup) == before
    Store(tmp_path)
    assert snapshot(restored.path) == current
