"""Run in MP V3's dependency environment; only external LLM I/O is synthetic."""
import asyncio
import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

if os.environ.get('MP_V3_TEST_HOST') != '1':
    pytest.skip('Requires the isolated MP V3 host', allow_module_level=True)

from app.sdk.config import settings
from app.sdk.events import Event, eventmanager
from app.runtime.event.binding import EventHandlerBinding
from app.chain.media.plugin import MediaPluginOwner
from app.schemas.types import ChainEventType, MediaSource, MediaType

ROOT = Path(__file__).resolve().parents[3]
import app.plugins
app.plugins.__path__.append(str(ROOT / 'plugins.v2'))
plugin_module = importlib.import_module('app.plugins.chatgptplusultra')


@pytest.fixture
def configured(monkeypatch):
    assert settings.VERSION_FLAG == 'v3'
    calls, replies, saved, notices = [], [], [], []
    original_client = httpx.Client

    def transport(request):
        calls.append(json.loads(request.content))
        reply = replies.pop(0) if replies else {'name': 'Corrected', 'year': '2024'}
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(reply)}}]}, request=request)

    def client_factory(**kwargs):
        return original_client(transport=httpx.MockTransport(transport), **kwargs)

    transport_module = importlib.import_module(plugin_module.OpenAi.__module__)
    monkeypatch.setattr(transport_module.httpx, 'Client', client_factory)
    plugin = plugin_module.ChatGPTPlusUltra()
    monkeypatch.setattr(plugin, 'update_config', lambda value: saved.append(value.copy()))
    monkeypatch.setattr(plugin, 'post_message', lambda **value: notices.append(value))
    config = {'enabled': True, 'recognize': True, 'chat_enabled': False,
              'openai_url': 'https://llm.invalid/v1', 'openai_key': 'synthetic-test-key',
              'model': 'test-model', 'request_profile': 'generic', 'max_attempts': 1}
    plugin.init_plugin(config)
    eventmanager.register_handler_instance_resolver(
        'chatgpt-v3-contract',
        lambda cls: EventHandlerBinding(plugin, 'ChatGPTPlusUltra') if cls is type(plugin) else None,
    )
    eventmanager.enable_event_handler(type(plugin))
    yield SimpleNamespace(plugin=plugin, config=config, calls=calls, replies=replies, saved=saved, notices=notices)
    eventmanager.disable_event_handler(type(plugin))
    eventmanager.unregister_handler_instance_resolver('chatgpt-v3-contract')
    plugin.stop_service()


@pytest.mark.parametrize('asynchronous', [False, True])
@pytest.mark.parametrize('scope', [None, (0, 1), (2, 3), (2, None)])
def test_native_v3_name_event_and_consumer(configured, scope, asynchronous):
    title = 'Original [Corrected] 2024'
    if scope is not None:
        title += f' S{scope[0]:02}' + (f'E{scope[1]:02}' if scope[1] is not None else '')
    calls = []
    def recognize(**kwargs):
        calls.append(kwargs)
        return kwargs['meta']
    async def async_recognize(**kwargs):
        return recognize(**kwargs)
    host = SimpleNamespace(eventmanager=eventmanager, recognize_media=recognize,
                           async_recognize_media=async_recognize)
    original = SimpleNamespace(name='Original', year='2024', type=MediaType.MOVIE,
                               begin_season=9, begin_episode=9, end_episode=12)
    kwargs = {'title': title, 'org_meta': original, 'media_source': MediaSource.TMDB,
              'share_meta': 'request-context', 'episode_group': 'group'}
    result = (asyncio.run(MediaPluginOwner.async_recognize_help(host, **kwargs)) if asynchronous
              else MediaPluginOwner.recognize_help(host, **kwargs))
    assert result is original
    assert (result.name, result.year) == ('Corrected', '2024')
    assert (result.begin_season, result.begin_episode) == (scope if scope is not None else (None, None))
    assert result.end_episode == 12
    assert calls[0]['media_source'] is MediaSource.TMDB
    assert calls[0]['share_meta'] == 'request-context'
    assert calls[0]['episode_group'] == 'group'
    assert len(configured.calls) == 1


def test_native_event_reuses_positive_cache(configured):
    for _ in range(2):
        result = eventmanager.send_event(ChainEventType.NameRecognize, {'title': '[Corrected] 2024 S01E02'})
        assert result.event_data['name'] == 'Corrected'
    assert len(configured.calls) == 1


@pytest.mark.parametrize('reply', [{'name': '', 'year': ''}, {'name': 'Unrelated', 'year': '2024'}, {'name': 'Corrected', 'year': '2099'}])
def test_native_event_invalid_output_leaves_identity_unset(configured, reply):
    configured.replies.append(reply)
    result = eventmanager.send_event(ChainEventType.NameRecognize, {'title': '[Corrected] 2024'})
    assert not result.event_data.get('name')
    assert 'media_source' not in result.event_data and 'media_id' not in result.event_data


def test_reinit_and_stop_close_real_httpx_clients(configured):
    p = configured.plugin
    eventmanager.send_event(ChainEventType.NameRecognize, {'title': '[Corrected] 2024'})
    first = p.openai
    clients = list(first._clients.values())
    p.init_plugin(configured.config)
    assert p.openai is not first and all(c.is_closed for c in clients)
    p.init_plugin(None)
    assert not p.get_state() and p.openai is None
    p.stop_service()
    assert not p.get_state()


def test_same_name_year_preserves_native_short_circuit(configured):
    host = SimpleNamespace(eventmanager=eventmanager)
    original = SimpleNamespace(name='Corrected', year='2024', type=MediaType.MOVIE,
                               begin_season=None, begin_episode=None)
    result = MediaPluginOwner.recognize_help(host, title='[Corrected] 2024 S00E01', org_meta=original)
    assert result is None
    assert original.begin_season is None
