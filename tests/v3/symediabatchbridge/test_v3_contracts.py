"""Bounded V3 acceptance: changed host/network/identity/migration edges + preservation."""
import json
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

ROOT = Path(__file__).resolve().parents[3]
V2 = ROOT / "plugins.v2" / "symediabatchbridge"
V3 = ROOT / "plugins.v3" / "symediabatchbridge"


@pytest.fixture
def host_source():
    source = Path(os.environ.get('MP_V3_CONTRACT_SOURCE', ROOT / 'dist/mpv3-audit-20261106/host-v3'))
    if not (source / 'app/modules/filemanager/storages/u115.py').is_file():
        pytest.skip('Set MP_V3_CONTRACT_SOURCE to pinned MP 3.2.4 source')
    return source


def test_s01_stable_sdk_and_meta_source_contract(host_source):
    sources = {p.name: p.read_text(encoding="utf-8") for p in V3.glob("*.py")}
    init = sources["__init__.py"]
    assert "from app.sdk.events import eventmanager" in init
    assert "from app.sdk.logging import logger" in init
    assert "from app.sdk.plugin import _PluginBase" in init
    assert "from app.core.event" not in init and "from app.log" not in init
    assert "from app.sdk.media import resolve_media_identity" in sources["media.py"]
    assert "from app.sdk.config import settings" in sources["host.py"]
    assert "from app.sdk.services import DownloaderHelper" in sources["contentproof.py"]
    # Pinned host body facts used by the plugin, asserted from the vendored source.
    host = host_source
    u115 = (host / "app/modules/filemanager/storages/u115.py").read_text(encoding="utf-8")
    assert "self._request_utils.request(" in u115 and "raise_exception=True" in u115
    assert "def get_folder(self, path: Path)" in u115
    assert "def get_item(self, path: Path)" in u115
    assert "def list(self, fileitem: _SchemaFileItem)" in u115
    assert "def create_folder(" in u115 and "parent_item: _SchemaFileItem, name: str" in u115
    http = (host / "app/adapters/network/http.py").read_text(encoding="utf-8")
    assert 'self, method: str, url: str, raise_exception: bool = False, **kwargs: Any' in http
    assert "method_upper in _REQUESTS_RETRY_IDEMPOTENT_METHODS" in http
    assert "_REQUESTS_RETRY_IDEMPOTENT_METHODS = (\"GET\", \"HEAD\", \"OPTIONS\")" in http


def test_s01_native_callgraph_guard_matches_pinned_bodies(host_source):
    """The existing guard is valid for V3; no weakening or bypass is needed."""
    import ast
    host = host_source
    path = host / "app/modules/filemanager/storages/u115.py"
    tree = compile(ast.parse(path.read_text(encoding="utf-8")), str(path), "exec")
    found = {}

    def code_names(code):
        names = set(code.co_names)
        for item in code.co_consts:
            if hasattr(item, "co_names"):
                names |= code_names(item)
        return names

    def walk(code):
        found[code.co_name] = (tuple(code.co_varnames[:code.co_argcount]), code_names(code))
        for item in code.co_consts:
            if hasattr(item, "co_names"):
                walk(item)

    walk(tree)
    expected = {
        "get_folder": (("self", "path"), {"get_item", "list", "create_folder"}),
        "upload": (("self", "target_dir", "local_path", "new_name"),
                   {"_request_api", "_calc_sha1", "get_item"}),
        "get_item": (("self", "path"), {"_U115Pan__get_info_item"}),
        "list": (("self", "fileitem"), {"_request_api", "get_item", "detail"}),
        "create_folder": (("self", "parent_item", "name"), {"_request_api", "get_item"}),
        "detail": (("self", "fileitem"), {"get_item"}),
    }
    for name, (params, required) in expected.items():
        assert found[name][0] == params, name
        assert required <= found[name][1], name
        assert not found[name][1] & {"session", "httpx", "requests", "_request", "urlopen"}, name
    info = found["__get_info_item"]
    assert info[0] == ("self", "path") and "_request_api" in info[1]
    assert not info[1] & {"session", "httpx", "requests", "_request", "urlopen"}


def test_s06_v2_preserved_and_v3_packaging():
    init = (V2 / "__init__.py").read_text(encoding="utf-8")
    assert 'plugin_version = "1.10.0"' in init
    assert (V2 / "requirements.txt").exists()
    assert not (V3 / "requirements.txt").exists()
    pyproject = (V3 / "pyproject.toml").read_text(encoding="utf-8")
    assert 'dynamic = ["version"]' in pyproject
    assert "clouddrive2-client==0.3.0" in pyproject
    assert not (V3 / "uv.lock").exists()
    assert '"version": "2.0.0"' in (V3 / "frontend/package.json").read_text(encoding="utf-8")
    assert '"version": "2.0.0"' in (V3 / "frontend/package-lock.json").read_text(encoding="utf-8")


def _legacy_job(identifier, state):
    return {
        "id": identifier, "history_id": 11, "title": "Show", "state": state,
        "media": {"title": "Show", "tmdbid": 123},
        "media_files": [{"file": "Show.S01E01.mkv", "title": "Show", "tmdbid": 123}],
        "files": [{"relative": "Show.S01E01.mkv", "sha1": "a" * 40, "signature": "s"}],
        "inventory_files": [{"local": "/x/a.mkv", "media": {"title": "Show", "tmdbid": "456"}}],
        "owned_candidates": [{"local": "/x/a.mkv", "media": {"title": "Show", "tmdbid": 123}}],
        "work_handoffs": [{"tmdbid": "123", "prefix": "Show (2020) {tmdb-123}"}],
        "next_check": 99, "first_delay_until": 5, "created": 1,
        "normal_upload": {"upload_id": "up-1", "parts": [{"number": 1, "etag": "e"}]},
        "cooldown": {"until": 10}, "notice_state": "sent", "receive_cursor": 7,
    }


def _seed(path):
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE batches (id TEXT PRIMARY KEY, source_key TEXT UNIQUE NOT NULL,
            body TEXT NOT NULL, updated REAL NOT NULL, state TEXT NOT NULL DEFAULT 'waiting',
            next_check REAL NOT NULL DEFAULT 0);
        CREATE TABLE activity (seq INTEGER PRIMARY KEY AUTOINCREMENT, batch TEXT NOT NULL,
            at REAL NOT NULL, body TEXT NOT NULL);
        CREATE TABLE notices (id INTEGER PRIMARY KEY AUTOINCREMENT, batch TEXT NOT NULL,
            scope TEXT NOT NULL, at REAL NOT NULL, body TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
            submitted_at REAL NOT NULL DEFAULT 0);
        CREATE TABLE incoming_transfers (history_id INTEGER PRIMARY KEY,
            revision INTEGER NOT NULL DEFAULT 1, received_at REAL NOT NULL,
            next_at REAL NOT NULL DEFAULT 0, context TEXT NOT NULL DEFAULT '{}',
            attempts INTEGER NOT NULL DEFAULT 0, missing INTEGER NOT NULL DEFAULT 0);
        """)
        for identifier, state in (("complete-1", "handed_off"), ("cancel-1", "cancelled"),
                                  ("pending-1", "waiting_upload")):
            job = _legacy_job(identifier, state)
            db.execute("INSERT INTO batches VALUES (?,?,?,?,?,?)",
                       (identifier, identifier, json.dumps(job), 1, state, 99))
        db.execute("INSERT INTO notices(batch,scope,at,body,attempts,next_at,submitted_at) "
                   "VALUES ('complete-1','ok',1,'{\"text\":\"x\"}',2,0,1)")
        db.execute("INSERT INTO meta VALUES ('u115_cloud_cooldown','{\"until\":9999999999}')")
        db.execute("INSERT INTO incoming_transfers(history_id,received_at) VALUES (7,1)")


def test_s04_migration_idempotent_preserves_volatile_fields(modules, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    path = data / "batches.sqlite3"
    _seed(path)
    Store = modules.store.Store
    Store(data)
    with sqlite3.connect(path) as db:
        marker = db.execute("SELECT value FROM meta WHERE key='schema_media_identity_v3'").fetchone()
        assert marker
        rows = dict(db.execute("SELECT id, body FROM batches"))
        notice = db.execute("SELECT body, attempts, submitted_at FROM notices").fetchone()
        cooldown = db.execute("SELECT value FROM meta WHERE key='u115_cloud_cooldown'").fetchone()[0]
        cursor = db.execute("SELECT history_id FROM incoming_transfers").fetchone()[0]
    assert (data / "batches.sqlite3.pre-v3-media-identity.bak").exists()
    assert cursor == 7 and notice[1] == 2 and notice[2] == 1
    assert json.loads(cooldown)["until"] == 9999999999
    for identifier in ("complete-1", "cancel-1", "pending-1"):
        before, after = _legacy_job(identifier, rows[identifier] and json.loads(rows[identifier])["state"]), json.loads(rows[identifier])
        assert after["media"]["media_source"] == "themoviedb" and after["media"]["media_id"] == "123"
        # Actual engine shape is flat ({**media, "file": ...}), not nested.
        assert after["media_files"][0]["media_source"] == "themoviedb"
        assert after["media_files"][0]["media_id"] == "123"
        assert after["inventory_files"][0]["media"]["media_id"] == "456"
        assert after["work_handoffs"] == before["work_handoffs"]
        for key in ("sha1", "signature"):
            assert after["files"][0][key] == before["files"][0][key]
        for key in ("next_check", "first_delay_until", "created", "normal_upload",
                    "cooldown", "notice_state", "receive_cursor"):
            assert after[key] == before[key]
    # Second initialization is a no-op and keeps the same marker.
    Store(data)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT value FROM meta WHERE key='schema_media_identity_v3'").fetchone()
        assert json.loads(dict(db.execute("SELECT id, body FROM batches"))["pending-1"])["media"]["media_id"] == "123"


def test_s04_invalid_identity_is_preserved_and_failure_rolls_back(modules, tmp_path, monkeypatch):
    data = tmp_path / "fail"
    data.mkdir()
    path = data / "batches.sqlite3"
    _seed(path)
    with sqlite3.connect(path) as db:
        job = _legacy_job("bad-1", "waiting")
        job["media"] = {"title": "Bad", "media_source": "tmdb", "media_id": "0", "tmdbid": 99}
        db.execute("INSERT INTO batches VALUES (?,?,?,?,?,?)",
                   ("bad-1", "bad-1", json.dumps(job), 1, "waiting", 0))
    Store = modules.store.Store
    original = Store._migrate_job

    def explode(cls, job):
        if job["id"] == "bad-1":
            raise RuntimeError("simulated interruption")
        return original.__func__(cls, job)

    monkeypatch.setattr(Store, "_migrate_job", classmethod(explode))
    with pytest.raises(RuntimeError):
        Store(data)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT value FROM meta WHERE key='schema_media_identity_v3'").fetchone() is None
        raw = dict(db.execute("SELECT id, body FROM batches"))["complete-1"]
        assert "media_source" not in json.loads(raw)["media"]
    monkeypatch.setattr(Store, "_migrate_job", original)
    Store(data)
    with sqlite3.connect(path) as db:
        bad = json.loads(dict(db.execute("SELECT id, body FROM batches"))["bad-1"])
    assert bad["media"] == {"title": "Bad", "media_source": "tmdb", "media_id": "0", "tmdbid": 99}


def test_s03_identity_grouping_and_subtitle_conflicts(modules):
    media = modules.media
    assert media.history_media({"title": "A", "tmdbid": 12})["media_source"] == "themoviedb"
    assert media.history_media({"title": "A", "tmdbid": 0}) == {"title": "A", "tmdbid": "0"}
    unified = {"title": "Same", "type": "tv", "seasons": "1", "episodes": "1",
               "media_source": "douban", "media_id": "9"}
    job = {"title": "Same", "media": unified,
           "media_files": [{"file": "A.S01E01.mkv", **unified},
                           {"file": "A.S01E01.srt", **unified}]}
    assert len(media.notification_media(job, {})[0]) == 1
    sub = {"local": "/subs/Show.S01E01.srt", "media": {"title": "Show", "type": "tv",
           "seasons": "1", "episodes": "1", "media_source": "tmdb", "media_id": "1"}}
    video = {"local": "/other/Show.S01E01.mkv", "media": {"title": "Show", "type": "tv",
             "seasons": "1", "episodes": "1", "media_source": "tmdb", "media_id": "2"}}
    assert modules.subtitle_scope.matches(sub, [video]) is False
    assert modules.subtitle_scope.reason(sub, [video]) == "media_identity_conflict"
    # Mixed alias: legacy "tmdb" and fresh native "themoviedb" are one work.
    video["media"] = dict(video["media"], media_source="themoviedb", media_id="1")
    assert modules.subtitle_scope.matches(sub, [video]) is True
    # Valid unified identity wins over stale/differing legacy tmdbid receipts.
    stale_sub = {"local": "/subs/Show.S01E01.srt", "media": dict(sub["media"], tmdbid="111")}
    stale_video = {"local": "/other/Show.S01E01.mkv",
                   "media": dict(video["media"], media_source="tmdb", media_id="1", tmdbid="222")}
    assert modules.subtitle_scope.matches(stale_sub, [stale_video]) is True
    # A distinct source is a conflict even with the same numeric id/title.
    video["media"] = dict(video["media"], media_source="douban", media_id="1")
    assert modules.subtitle_scope.matches(sub, [video]) is False
    video["media"] = dict(video["media"], media_source="tmdb", media_id="1", episodes="2")
    assert modules.subtitle_scope.matches(sub, [video]) is False


def test_scope_repair_retains_frozen_pair_with_valid_identity_and_stale_auxiliary_id(modules, config_values):
    from threading import Event
    from unittest.mock import Mock
    config = modules.domain.Config.parse(config_values)
    root = Path(config.local_root)
    video, subtitle = root / 'Show.S01E01.mkv', root / 'Show.S01E01.srt'
    video.write_bytes(b'video')
    subtitle.write_text('subtitle', encoding='utf-8')
    # MP changed display scopes after acceptance; original filenames and HASH
    # receipts still prove the frozen companion pair. Primary identities agree.
    media = {'title': 'Show', 'type': 'tv', 'seasons': '2', 'episodes': '2',
             'media_source': 'tmdb', 'media_id': '123'}
    candidates = [{'local': str(video), 'media': dict(media, tmdbid='111')},
                  {'local': str(subtitle), 'media': dict(media, media_source='themoviedb', tmdbid='222')}]
    job = {'id': 'legacy-pair', 'files': [{'local': str(p), 'relative': p.name, 'sha1': 'a'*40}
                                         for p in (video, subtitle)]}
    store = Mock()
    assert modules.scoperepair.prepare(job, candidates, config, store, Event()) is None
    store.save.assert_not_called()


class _Wrap:
    """RequestUtils-shaped wrapper over a real requests.Session transport."""
    def __init__(self):
        self.session = requests.Session()

    def request(self, method, url, raise_exception=False, **kwargs):
        try:
            return self.session.request(method, url, **kwargs)
        except requests.exceptions.RequestException:
            if raise_exception:
                raise
            return None


def _provider():
    class Limiter:
        def acquire(self):
            pass

    class Stats:
        def record(self):
            pass
    return SimpleNamespace(_request_utils=_Wrap(), _check_session=lambda: None,
                           _api_limiter=Limiter(), _rate_stats=Stats(),
                           base_url="https://proapi.115.com", limit_sleep_seconds=3600)


def _response(status, body=None, headers=None):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body or {}).encode()
    response.headers.update(headers or {})
    response.url = "https://proapi.115.com/test"
    return response


def test_s02_request_redirect_and_no_post_replay(modules, monkeypatch, tmp_path):
    from threading import Event
    ops = modules.cloud_requests.NativeOperations(
        _provider(), modules.cooldown.Cooldown(modules.store.Store(tmp_path)), Event())
    calls = []

    def send(adapter, request, **kwargs):
        calls.append(request)
        if len(calls) == 1:
            return _response(302, headers={"Location": "https://proapi.115.com/next"})
        return _response(200, {"state": True, "code": 0, "data": {"file_id": "1"}})

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(modules.cooldown.CloudRequestError):
        ops.request("POST", "/open/upload/init", data={"file_name": "x"})
    assert len(calls) == 1, "non-idempotent POST must not follow a redirect"
    calls.clear()
    # A failed POST latches closed; a new operation represents the next tick.
    ops = modules.cloud_requests.NativeOperations(
        _provider(), modules.cooldown.Cooldown(modules.store.Store(tmp_path)), Event())
    result = ops.request("GET", "/open/ufile/files", "data")
    assert result == {"file_id": "1"} and len(calls) == 2


def test_s02_network_classification_and_429_shared_cooldown(modules, tmp_path, monkeypatch):
    from threading import Event
    # Network classification uses the no-cooldown construction; it must not
    # disable request/stop checks (regression guard for before(None)).
    ops = modules.cloud_requests.NativeOperations(_provider(), None, Event())
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send",
                        lambda *a, **k: (_ for _ in ()).throw(requests.exceptions.ConnectionError("lost")))
    with pytest.raises(modules.cooldown.CloudRequestError) as error:
        ops.request("GET", "/open/ufile/files")
    assert error.value.kind == "network"
    limited = tmp_path / "limited"
    limited.mkdir()
    store = modules.store.Store(limited)
    ops = modules.cloud_requests.NativeOperations(
        _provider(), modules.cooldown.Cooldown(store), Event())
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send",
                        lambda *a, **k: _response(429, {"message": "busy"}, {"Retry-After": "60"}))
    with pytest.raises(modules.cooldown.CloudCooldown):
        ops.request("GET", "/open/ufile/files")
    # A fresh Store/Cooldown sees the same persisted deadline.
    with pytest.raises(modules.cooldown.CloudCooldown):
        modules.cooldown.Cooldown(modules.store.Store(limited)).before()


def test_s05_api_auth_models_and_lifecycle(modules, config_values):
    from fastapi import HTTPException
    plugin = modules.plugin.SymediaBatchBridge()
    api = plugin.get_api()
    assert len(api) == 7 and all(route["auth"] == "bear" for route in api)
    assert all(route.get("response_model") for route in api)
    ui = next(route for route in api if route["path"] == "/ui")
    assert ui["response_model"] is modules.plugin.UIActionResponse
    model = modules.plugin.UIActionResponse(success=True, message="", view={}, page=[])
    assert set(model.model_dump()) == {"success", "message", "view", "page"}
    retry = next(route for route in api if route["path"] == "/retry")
    administrator = retry["endpoint"].__defaults__[-1].dependency
    with pytest.raises(HTTPException):
        administrator(SimpleNamespace(is_superuser=False))
    assert administrator(SimpleNamespace(is_superuser=True)) is None
    plugin.init_plugin({})
    plugin.init_plugin({})
    plugin.stop_service()
    assert plugin.get_state() is False


def test_s03_alias_grouping_unified_wins_and_scoperepair_canonical(modules):
    media_mod = modules.media
    title = "Same"
    job = {"title": title, "media": {"title": title},
           "media_files": [
               {"file": "A.S01E01.mkv", "title": title, "type": "tv", "seasons": "1",
                "episodes": "1", "media_source": "tmdb", "media_id": "7"},
               {"file": "A.S01E02.mkv", "title": title, "type": "tv", "seasons": "1",
                "episodes": "2", "media_source": "themoviedb", "media_id": "7"}]}
    assert len(media_mod.notification_media(job, {})[0]) == 1
    job["media_files"][1]["media_source"] = "douban"
    assert len(media_mod.notification_media(job, {})[0]) == 2
    # A valid unified pair beats a stale legacy tmdbid; it is not overwritten.
    record = {"title": "Same", "media_source": "douban", "media_id": "9", "tmdbid": 7}
    media_mod.migrate_identity(record)
    assert (record["media_source"], record["media_id"]) == ("douban", "9")
    assert media_mod.same_work_identity(
        {"media_source": "tmdb", "media_id": "7"},
        {"media_source": "themoviedb", "media_id": "7"}) is True
    assert media_mod.same_work_identity(
        {"media_source": "tmdb", "media_id": "7"},
        {"media_source": "douban", "media_id": "7"}) is False
    source = (V3 / "scoperepair.py").read_text(encoding="utf-8")
    assert "same_work_identity" in source


def test_unchanged_business_modules_are_byte_identical():
    # Pure business copies retained unchanged; only real V3 differences were edited.
    for name in ("engine.py", "cd2.py", "activity.py", "page.py"):
        assert (V3 / name).read_bytes() == (V2 / name).read_bytes(), name
