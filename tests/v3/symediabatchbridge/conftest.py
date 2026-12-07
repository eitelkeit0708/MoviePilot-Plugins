"""V3 offline harness: shim only stable host SDK boundaries, load the real V3 plugin."""
import importlib
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[3]


def _install(monkeypatch, greenlet=False):
    class Base:
        post_message = Mock()
        update_config = Mock(return_value=True)

        def get_data_path(self):
            return Path(monkeypatch._tmp / "plugin-data" / self.__class__.__name__)

    class Response(BaseModel):
        success: bool
        message: str = ""
        data: dict | None = None

    class Events:
        def __init__(self):
            self.handlers = {}

        def add_event_listener(self, kind, handler):
            self.handlers[kind, handler] = handler

        def remove_event_listener(self, kind, handler):
            self.handlers.pop((kind, handler), None)

    mods = ("app", "app.sdk", "app.sdk.plugin", "app.sdk.config", "app.sdk.events",
            "app.sdk.logging", "app.sdk.media", "app.sdk.security", "app.sdk.network",
            "app.schemas", "app.schemas.types", "app.api", "app.api.deps",
            "app.db", "app.db.user_oper",
            "apscheduler", "apscheduler.triggers", "apscheduler.triggers.interval")
    for name in mods:
        module = ModuleType(name)
        module.__path__ = []
        monkeypatch.setitem(sys.modules, name, module)
    sys.modules["app.sdk.plugin"]._PluginBase = Base
    sys.modules["app.sdk.config"].settings = SimpleNamespace(
        RMT_MEDIAEXT=[".mp4", ".mkv"], RMT_SUBEXT=[".srt", ".ass"], RMT_AUDIOEXT=[".flac"])
    sys.modules["app.sdk.events"].eventmanager = Events()
    sys.modules["app.sdk.logging"].logger = Mock()
    sys.modules["app.schemas"].Response = Response
    sys.modules["app.schemas.types"].EventType = SimpleNamespace(
        TransferComplete="video", SubtitleTransferComplete="subtitle", AudioTransferComplete="audio")
    sys.modules["app.schemas.types"].NotificationType = SimpleNamespace(Plugin="插件")

    class MediaSource:
        TMDB = "themoviedb"
        Douban = "douban"

        def __init__(self, value):
            self.value = value

    def normalize(source):
        if isinstance(source, MediaSource):
            return source
        if source is None:
            return None
        text = str(source).strip().casefold()
        if text in ("tmdb", "themoviedb"):
            return MediaSource("themoviedb")
        if text == "douban":
            return MediaSource("douban")
        return MediaSource(text) if text else None

    def resolve_media_identity(media=None, media_source=None, media_id=None):
        if media_source is not None or media_id is not None:
            src = normalize(media_source)
            ident = str(media_id).strip() if media_id is not None else ""
            return (src, ident) if src and ident and ident != "0" else (None, None)
        if media is None:
            return None, None
        get = media.get if isinstance(media, dict) else lambda k: getattr(media, k, None)
        src = normalize(get("media_source"))
        ident = get("media_id")
        ident = str(ident).strip() if ident is not None else ""
        return (src, ident) if src and ident and ident != "0" else (None, None)

    sys.modules["app.sdk.media"].resolve_media_identity = resolve_media_identity

    from fastapi import Header, HTTPException

    def active_user(authorization: str = Header(default="")):
        if authorization not in ("Bearer test-login", "Bearer regular-login"):
            raise HTTPException(403)
        return SimpleNamespace(is_superuser=authorization == "Bearer test-login", is_active=True)

    sys.modules["app.api.deps"].get_current_active_user = active_user

    class IntervalTrigger:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
    sys.modules["apscheduler.triggers.interval"].IntervalTrigger = IntervalTrigger

    name = "app.plugins.symediabatchbridge"
    for key in list(sys.modules):
        if key.startswith(name + "."):
            monkeypatch.delitem(sys.modules, key, raising=False)
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "plugins.v3/symediabatchbridge/__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, plugin)
    spec.loader.exec_module(plugin)
    result = {"plugin": plugin}
    for part in ("domain", "store", "engine", "host", "cd2", "instant", "activity",
                 "media", "subtitle_scope", "scoperepair", "cloud_requests", "cooldown",
                 "ownership", "cleanup", "quality_gate"):
        result[part] = importlib.import_module(name + "." + part)
    return SimpleNamespace(**result)


@pytest.fixture
def modules(monkeypatch, tmp_path):
    monkeypatch._tmp = tmp_path
    ns = _install(monkeypatch)
    yield ns
    for key in list(sys.modules):
        if key.startswith("app.plugins.symediabatchbridge."):
            sys.modules.pop(key, None)


@pytest.fixture
def config_values(tmp_path):
    root = tmp_path / "organized"
    root.mkdir()
    return {"enabled": True, "local_root": str(root), "storage": "u115",
            "staging": "/MP暂存", "cd2_prefix": "/115", "inbox": "/115/Symedia待归档",
            "cd2_address": "http://cd2:19798", "cd2_token": "test-secret",
            "interval": 1, "first_upload_delay": False}
