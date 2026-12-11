"""V3-only regressions for DoubanRankPlusOptimized.

Run: python -m unittest discover -s tests/v3/doubanrankplusoptimized -p '*_regression.py' -v
Offline host fakes only: no network, database, install, or real subscription.
"""

import copy
import datetime
import importlib.util
import json
import re
import sys
import types
import unittest
from enum import Enum
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, Generic, List, Optional, TypeVar
from unittest.mock import MagicMock, Mock, patch

from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[3]
T = TypeVar("T")


class MediaType(Enum):
    MOVIE = "电影"
    TV = "电视剧"
    UNKNOWN = "未知"


class MediaSource(str, Enum):
    TMDB = "themoviedb"
    Douban = "douban"


def resolve_media_identity(media=None, media_source=None, media_id=None):
    if media_source is not None or media_id is not None:
        source = media_source
        if isinstance(source, str):
            source = {"themoviedb": MediaSource.TMDB, "tmdb": MediaSource.TMDB,
                      "douban": MediaSource.Douban}.get(source.strip().casefold(), source)
        ident = str(media_id).strip() if media_id is not None else ""
        if isinstance(source, MediaSource) and ident and ident != "0":
            return source, ident
        return None, None
    if media is None:
        return None, None
    return resolve_media_identity(
        media_source=getattr(media, "media_source", None),
        media_id=getattr(media, "media_id", None),
    )


def build_media_key(source, media_id):
    source, media_id = resolve_media_identity(media_source=source, media_id=media_id)
    if not source:
        return ""
    prefix = "tmdb" if source == MediaSource.TMDB else source.value
    return f"{prefix}:{media_id}"


class Response(BaseModel, Generic[T]):
    success: bool
    message: str = ""
    data: Optional[T] = None


class MetaInfo:
    def __init__(self, title, mtype=None):
        match = re.search(r"S(\d+)|第([一二三四])季", title)
        self.begin_season = (int(match[1]) if match[1] else "一二三四".index(match[2]) + 1) if match else None
        self.name = title[:match.start()].strip() if match else title
        self.type = mtype or (MediaType.TV if match else MediaType.MOVIE)
        self.year = None


class _PluginBase:
    pass


def load_plugin(module_name="app.plugins.doubanrankplusoptimized"):
    exports = {
        "apscheduler.schedulers.background": {"BackgroundScheduler": Mock},
        "apscheduler.triggers.cron": {"CronTrigger": Mock()},
        "app.schemas": {"Response": Response},
        "app.schemas.types": {
            "MediaType": MediaType,
            "MediaSource": MediaSource,
            "ChainEventType": types.SimpleNamespace(
                SubscribeCompletionCheck="check",
                ResourceSelection="selection",
            ),
            "SystemConfigKey": types.SimpleNamespace(
                BestVersionFilterRuleGroups="BestVersionFilterRuleGroups",
                SubscribeFilterRuleGroups="SubscribeFilterRuleGroups",
            ),
        },
        "app.sdk.config": {"settings": types.SimpleNamespace(TZ="Asia/Hong_Kong", API_TOKEN="test-token")},
        "app.sdk.logging": {"logger": Mock()},
        "app.sdk.events": {"eventmanager": types.SimpleNamespace(register=lambda _: lambda func: func)},
        "app.sdk.media": {
            "MediaInfo": types.SimpleNamespace, "MetaBase": MetaInfo,
            "MetaInfo": MetaInfo, "build_media_key": build_media_key,
            "resolve_media_identity": resolve_media_identity,
            "TorrentInfo": lambda **kw: types.SimpleNamespace(
                description="", pri_order=0, size=0, seeders=0, site_name="", labels=[], **kw
            ),
        },
        "app.sdk.network": {"RequestUtils": Mock},
        "app.sdk.plugin": {"_PluginBase": _PluginBase},
        "app.sdk.queries": {"list_subscriptions": Mock(), "list_download_history": Mock(), "list_transfer_history": Mock()},
        "app.sdk.services": {"DownloaderHelper": Mock, "MediaServerHelper": Mock},
        "app.application.subscription.delete": {"SubscribeDeletionActor": lambda u, s: types.SimpleNamespace(
            username=u, is_superuser=s)},
        "app.application.subscription.mutation": {"SubscriptionActor": lambda u, s: types.SimpleNamespace(
            name=u, is_superuser=s)},
        "app.application.subscription.priority": {
            "get_best_version_target_episodes": lambda row: range(row.start_episode, row.total_episode + 1),
            "get_episode_priority": lambda row: dict(row.episode_priority or {}),
            "prepare_subscribe_progress_fields": lambda row: (
                (row.type, row.best_version_full, row.note, row.current_priority)
                and {
                    "current_priority": min(row.episode_priority.values()),
                    "lack_episode": sum(not priority for priority in row.episode_priority.values()),
                }
            ),
        },
        "app.sdk.utilities": {"DomUtils": Mock},
        "app.chain.subscribe": {"SubscribeChain": Mock},
        "app.chain.media": {"MediaChain": Mock},
        "app.chain.mediaserver": {"MediaServerChain": Mock},
    }
    modules = {}
    for name, attributes in exports.items():
        parts = name.split(".")
        for end in range(1, len(parts) + 1):
            modules.setdefault(".".join(parts[:end]), types.ModuleType(".".join(parts[:end])))
        modules[name].__dict__.update(attributes)
    spec = importlib.util.spec_from_file_location(
        module_name, ROOT / "plugins.v3/doubanrankplusoptimized/__init__.py"
    )
    module = importlib.util.module_from_spec(spec)
    modules[module_name] = module
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module


MOD = load_plugin()


def fixture(mtype=MediaType.TV, title="Example S02 Show", all_seasons=True,
            existing_seasons=(), library_exists=True, tmdb_id=123):
    plugin = MOD.DoubanRankPlusOptimized()
    plugin._scheduler = None
    plugin._rss_addrs = ["https://example.invalid/rss;/movies#/tv#/anime"]
    plugin._ranks = []
    plugin._is_seasons_all = all_seasons
    plugin._is_only_movies = False
    plugin._release_year = 0
    plugin._vote = 0
    plugin._min_sleep_time = plugin._max_sleep_time = 0
    plugin._migrate_once = False
    plugin._clearflag = False
    plugin._clearflag_unrecognized = False
    plugin.mediachain = Mock()
    plugin.mediachain.recognize_media.return_value = types.SimpleNamespace(
        title="Example", original_title="Example", title_year="Example (2026)", year="2026",
        type=mtype, tmdb_id=tmdb_id,
        media_source=MediaSource.TMDB if tmdb_id else None,
        media_id=str(tmdb_id) if tmdb_id else None,
        number_of_seasons=3 if mtype == MediaType.TV else None,
        genre_ids=[], vote_average=8.0, overview="Example overview",
        season_info=[{"season_number": i, "episode_count": 10, "air_date": "2026-01-01"} for i in range(4)],
        seasons={i: list(range(1, 11)) for i in range(4)},
        season_years={i: "2026" for i in range(4)},
        get_poster_image=lambda: "poster.jpg",
    )
    plugin.mediachain.search_medias.return_value = []
    rows = {}
    for season in existing_seasons:
        rows[season] = {"id": len(rows) + 1, "best_version": 0, "season": season}
    plugin.subscribechain = Mock()
    plugin.subscribechain.exists.side_effect = lambda *, mediainfo, meta: meta.begin_season in rows

    def add(**kwargs):
        sid = len(rows) + 1
        rows[kwargs["season"]] = {"id": sid, **kwargs}
        return sid, "新增订阅成功"

    plugin.subscribechain.add.side_effect = add
    plugin._DoubanRankPlusOptimized__get_rss_info = Mock(return_value=[{
        "title": title, "year": "2026", "doubanid": "456",
        "mtype": "tv" if mtype == MediaType.TV else "movie",
    }])
    store = {}
    plugin.get_data = lambda key: copy.deepcopy(store.get(key))
    plugin.save_data = lambda key, value: store.__setitem__(key, copy.deepcopy(value))
    state = types.SimpleNamespace(plugin=plugin, rows=rows, store=store,
                                  mediachain=plugin.mediachain,
                                  subscribechain=plugin.subscribechain)
    return state


class WorkflowTests(unittest.TestCase):
    def run_refresh(self, f, retry_only=False):
        f.plugin._DoubanRankPlusOptimized__start_task(retry_only=retry_only)
        self.assertEqual(len(f.store.get("history", [])), 1)
        return f.store["history"][0]["status"]

    def assert_wash(self, row):
        self.assertEqual(row["best_version"], 1)
        self.assertEqual(row["best_version_full"], 0)
        self.assertIs(type(row["best_version"]), int)
        self.assertIs(type(row["best_version_full"]), int)

    def test_movie_and_library_still_use_wash(self):
        f = fixture(MediaType.MOVIE, title="Example Movie")
        f.plugin.downloadchain = Mock()
        self.assertEqual(self.run_refresh(f), MOD.Status.SUBSCRIPTION_ADDED.value)
        self.assert_wash(f.rows[None])
        f.plugin.downloadchain.get_no_exists_info.assert_not_called()
        call = f.plugin.subscribechain.add.call_args.kwargs
        self.assertEqual((call["media_source"], call["media_id"]), (MediaSource.TMDB, "123"))
        self.assertNotIn("tmdbid", call)
        self.assertNotIn("doubanid", call)

    def test_tv_all_seasons_per_episode_wash_and_season_dedup(self):
        f = fixture(existing_seasons=(2,))
        self.assertEqual(self.run_refresh(f), MOD.Status.SUBSCRIPTION_ADDED.value)
        self.assertEqual(set(f.rows), {1, 2, 3})
        self.assertEqual(f.rows[2]["best_version"], 0)
        self.assertEqual([c.kwargs["season"] for c in f.plugin.subscribechain.add.call_args_list], [1, 3])
        for season in (1, 3):
            self.assert_wash(f.rows[season])

    def test_failure_is_not_success_and_retry_schedule_preserved(self):
        f = fixture(all_seasons=False)
        f.plugin.subscribechain.add.side_effect = lambda **kw: (None, "未获取到总集数")
        with patch.object(MOD.time, "time", return_value=1000) as clock:
            self.assertEqual(self.run_refresh(f), MOD.Status.SUBSCRIPTION_FAILED.value)
            retry = f.store["history"][0]["season_results"]["2"]["retry"]
            self.assertEqual((retry["attempts"], retry["next_retry_at"]), (1, 1900))
            self.run_refresh(f)
            self.assertEqual(f.plugin.subscribechain.add.call_count, 1)
            clock.return_value = 1900

    def test_explicit_season_limits_scope_and_keeps_separate_history(self):
        f = fixture(title="Example")
        items = f.plugin._DoubanRankPlusOptimized__get_rss_info
        first = dict(items.return_value[0], season=1)
        items.return_value = [first, dict(first, season=2)]
        f.plugin._DoubanRankPlusOptimized__start_task()
        self.assertEqual(set(f.rows), {1, 2})
        self.assertEqual([f.rows[season]["title"] for season in (1, 2)], ["Example", "Example"])
        self.assertEqual(len({entry["unique"] for entry in f.store["history"]}), 2)

    def test_migration_known_success_prevents_repeat_add_and_is_idempotent(self):
        f = fixture(MediaType.MOVIE, title="New alias")
        f.store["history"] = [dict(unique="old", type=MediaType.MOVIE.value, tmdbid="123",
                                   title="Old alias", status=MOD.Status.SUBSCRIPTION_ADDED.value)]
        f.plugin.init_plugin({"rss_addrs": "https://example.invalid/rss;/movies#/tv#/anime"})
        f.plugin.mediachain, f.plugin.subscribechain = f.mediachain, f.subscribechain
        migrated = f.store["history"][0]
        self.assertEqual(migrated["identity"]["media_source"], "themoviedb")
        self.assertEqual(migrated["identity"]["media_id"], "123")
        self.assertEqual(migrated["media_source"], "themoviedb")
        self.assertEqual(migrated["media_id"], "123")
        backup = f.store["history_legacy_backup"]
        self.assertEqual(backup[0]["tmdbid"], "123")
        self.assertNotIn("identity", backup[0])
        snapshot = copy.deepcopy(f.store["history"])
        f.plugin.init_plugin({"rss_addrs": "https://example.invalid/rss;/movies#/tv#/anime"})
        self.assertEqual(f.store["history"], snapshot)
        f.plugin._DoubanRankPlusOptimized__start_task()
        f.plugin.subscribechain.add.assert_not_called()
        self.assertEqual(len(f.store["history"]), 2)

    def test_migration_prefers_one_complete_pair_and_runs_before_scheduler(self):
        class Scheduler:
            def __init__(self, **kwargs):
                pass

            def add_job(self, **kwargs):
                pass

            def get_jobs(self):
                return [1]

            def print_jobs(self):
                pass

            def start(self):
                Scheduler.seen = f.store["history"][0].get("identity")

        f = fixture(MediaType.MOVIE, title="Alias")
        f.plugin.update_config = Mock()
        f.store["history"] = [dict(
            unique="root-complete", type=MediaType.MOVIE.value,
            media_source="douban", media_id="456",
            identity={"media_source": "themoviedb"},
            status=MOD.Status.SUBSCRIPTION_ADDED.value,
        )]
        with patch.object(MOD, "BackgroundScheduler", Scheduler):
            f.plugin.init_plugin({
                "enabled": True, "onlyonce": True,
                "rss_addrs": "https://example.invalid/rss",
            })
        self.assertEqual((Scheduler.seen["media_source"], Scheduler.seen["media_id"]), ("douban", "456"))
        record = f.store["history"][0]
        self.assertEqual((record["identity"]["media_source"], record["identity"]["media_id"]),
                         ("douban", "456"))

    def test_existing_valid_pair_wins_and_invalid_legacy_is_preserved(self):
        f = fixture(MediaType.MOVIE, title="Alias")
        f.store["history"] = [
            dict(unique="conflict", type=MediaType.MOVIE.value, tmdbid="999",
                 identity={"type": MediaType.MOVIE.value, "media_source": "douban", "media_id": "456"},
                 status=MOD.Status.SUBSCRIPTION_ADDED.value),
            dict(unique="half", identity={"media_source": "themoviedb"}, status=MOD.Status.UNRECOGNIZED.value),
            dict(unique="zero", identity={"media_source": "themoviedb", "media_id": "0"},
                 status=MOD.Status.UNRECOGNIZED.value),
        ]
        f.plugin.init_plugin({"rss_addrs": "https://example.invalid/rss;/movies#/tv#/anime"})
        history = {r["unique"]: r for r in f.store["history"]}
        self.assertEqual(history["conflict"]["identity"]["media_source"], "douban")
        self.assertEqual(history["conflict"]["identity"]["media_id"], "456")
        self.assertEqual(history["conflict"]["identity_migration"], "kept-existing-conflict")
        self.assertEqual(history["half"]["identity_migration"], "skipped-invalid-identity")
        self.assertEqual(history["zero"]["identity_migration"], "skipped-invalid-identity")
        self.assertEqual(history["zero"]["identity"]["media_id"], "0")

    def test_source_mismatch_defers_without_creating(self):
        f = fixture(MediaType.MOVIE, title="Alias")
        f.store["history"] = [dict(unique="doubanrankplusoptimized_douban:456", doubanid="456",
                                   type=MediaType.MOVIE.value, tmdbid="123",
                                   identity={"type": MediaType.MOVIE.value, "media_source": "douban", "media_id": "456"},
                                   status=MOD.Status.UNRECOGNIZED.value)]
        f.plugin.init_plugin({"rss_addrs": "https://example.invalid/rss;/movies#/tv#/anime"})
        f.plugin.mediachain, f.plugin.subscribechain = f.mediachain, f.subscribechain
        self.assertEqual(self.run_refresh(f), MOD.Status.PROCESS_FAILED.value)
        f.plugin.subscribechain.add.assert_not_called()
        self.assertIn("不一致", f.store["history"][0]["error"])

    def test_partial_tv_failure_preserves_successes_and_retries_only_failed_season(self):
        f = fixture()
        add = f.plugin.subscribechain.add.side_effect

        def fail_second(**kw):
            if kw["season"] == 2:
                return None, "temporary failure"
            return add(**kw)

        f.plugin.subscribechain.add.side_effect = fail_second
        with patch.object(MOD.time, "time", return_value=1000) as clock:
            self.assertEqual(self.run_refresh(f), MOD.Status.PARTIAL_SUCCESS.value)
            results = f.store["history"][0]["season_results"]
            self.assertEqual(results["1"]["status"], MOD.Status.SUBSCRIPTION_ADDED.value)
            self.assertEqual(results["2"]["status"], MOD.Status.SUBSCRIPTION_FAILED.value)
            clock.return_value = 1900
            f.plugin.subscribechain.add.side_effect = add
            f.plugin.subscribechain.add.reset_mock()
            self.assertEqual(self.run_refresh(f), MOD.Status.SUBSCRIPTION_ADDED.value)
            self.assertEqual([c.kwargs["season"] for c in f.plugin.subscribechain.add.call_args_list], [2])

    def test_failure_retries_three_times_then_stops(self):
        f = fixture(all_seasons=False)
        f.plugin.subscribechain.add.side_effect = lambda **kw: (None, "未获取到总集数")
        with patch.object(MOD.time, "time", return_value=1000) as clock:
            for attempt, delay in enumerate((900, 3600, 21600, None), 1):
                self.run_refresh(f)
                retry = f.store["history"][0]["season_results"]["2"]["retry"]
                self.assertEqual(retry["attempts"], attempt)
                self.assertEqual(f.plugin.subscribechain.add.call_count, attempt)
                if delay is None:
                    self.assertIsNone(retry["next_retry_at"])
                else:
                    self.assertEqual(retry["next_retry_at"], clock.return_value + delay)
                    self.run_refresh(f)
                    self.assertEqual(f.plugin.subscribechain.add.call_count, attempt)
                    clock.return_value = retry["next_retry_at"]

    def test_legacy_exhausted_season_catalog_recovers_after_leaving_rss(self):
        f = fixture(title="Example")
        media = f.mediachain.recognize_media.return_value
        season_data = media.season_info[:2], {1: [1, 2]}, {1: "2026"}
        media.season_info, media.seasons, media.season_years = [], {}, {}
        self.assertEqual(self.run_refresh(f), MOD.Status.SEASON_UNKNOWN.value)
        row = f.store["history"][0]
        row["retry"] = {"attempts": 4, "next_retry_at": None}
        f.plugin._DoubanRankPlusOptimized__get_rss_info.return_value = []
        with patch.object(MOD.time, "time", return_value=2000) as clock:
            f.mediachain.recognize_media.return_value = None
            self.assertEqual(self.run_refresh(f), MOD.Status.SEASON_UNKNOWN.value)
            wait = f.store["history"][0]["retry"]
            self.assertEqual(wait, {"attempts": 5, "next_retry_at": 88400})
            self.assertFalse(f.mediachain.recognize_media.call_args.kwargs["cache"])
            f.mediachain.recognize_media.reset_mock()
            self.run_refresh(f)
            f.mediachain.recognize_media.assert_not_called()
            media.season_info, media.seasons, media.season_years = season_data
            f.mediachain.recognize_media.return_value = media
            clock.return_value = 88400
            self.assertEqual(self.run_refresh(f), MOD.Status.SUBSCRIPTION_ADDED.value)
            self.assertFalse(f.mediachain.recognize_media.call_args.kwargs["cache"])
            self.run_refresh(f)
        f.subscribechain.add.assert_called_once()
        self.assertEqual(f.subscribechain.add.call_args.kwargs["season"], 1)

    def test_exhausted_season_retries_without_adding_unwanted_seasons(self):
        f = fixture(title="Example")
        media = f.mediachain.recognize_media.return_value
        media.season_info = [{"season_number": 1, "episode_count": 3},
                             {"season_number": 2, "episode_count": 0}]
        media.seasons = {1: [1, 2, 3]}
        self.assertEqual(self.run_refresh(f), MOD.Status.PARTIAL_SUCCESS.value)
        row = f.store["history"][0]
        row["season_results"]["2"]["retry"] = {"attempts": 4, "next_retry_at": None}
        media.seasons.update({2: [1, 2], 3: [1]})
        f.plugin._DoubanRankPlusOptimized__get_rss_info.return_value = []
        self.assertEqual(self.run_refresh(f), MOD.Status.SUBSCRIPTION_ADDED.value)
        self.assertFalse(f.mediachain.recognize_media.call_args.kwargs["cache"])
        self.assertEqual([call.kwargs["season"] for call in f.subscribechain.add.call_args_list], [1, 2])

    def test_explicit_unlisted_season_is_retained_until_metadata_is_available(self):
        f = fixture(all_seasons=False)
        media = f.mediachain.recognize_media.return_value
        season_data = media.season_info.copy(), media.seasons.copy()
        media.season_info = [row for row in media.season_info if row["season_number"] != 2]
        del media.seasons[2]
        self.assertEqual(self.run_refresh(f), MOD.Status.SEASON_UNKNOWN.value)
        f.store["history"][0]["retry"] = {"attempts": 4, "next_retry_at": None}
        media.season_info, media.seasons = season_data
        self.assertEqual(self.run_refresh(f), MOD.Status.SUBSCRIPTION_ADDED.value)
        f.subscribechain.add.assert_called_once()
        self.assertEqual(f.subscribechain.add.call_args.kwargs["season"], 2)

    def test_mp_reported_missing_episode_total_uses_metadata_retry(self):
        f = fixture(all_seasons=False)
        f.plugin.subscribechain.add.side_effect = lambda **kw: (None, "未获取到第 2 季的总集数")
        self.assertEqual(self.run_refresh(f), MOD.Status.SEASON_UNKNOWN.value)
        with patch.object(MOD.time, "time", return_value=2000):
            f.store["history"][0]["season_results"]["2"]["retry"] = {"attempts": 4, "next_retry_at": None}
            self.assertEqual(self.run_refresh(f), MOD.Status.SEASON_UNKNOWN.value)
            retry = f.store["history"][0]["season_results"]["2"]["retry"]
            self.assertEqual(retry, {"attempts": 5, "next_retry_at": 88400})

    def test_douban_season_is_passed_separately_from_name(self):
        f = fixture(title="骑有此理 第四季")
        media = f.plugin.mediachain.recognize_media.return_value
        media.title = "骑有此理 第四季"
        media.media_source = MediaSource.Douban
        media.media_id = "456"
        media.season_info = []
        media.seasons = {4: [1, 2, 3]}
        media.season_years = {4: "2026"}
        f.mediachain.search_medias.return_value = [media]
        self.assertEqual(self.run_refresh(f), MOD.Status.SUBSCRIPTION_ADDED.value)
        self.assertEqual(set(f.rows), {4})
        self.assertEqual((f.rows[4]["title"], f.rows[4]["media_source"], f.rows[4]["media_id"]),
                         ("骑有此理", MediaSource.Douban, "456"))
        search_meta = f.mediachain.search_medias.call_args.kwargs["meta"]
        self.assertEqual(search_meta.name, "骑有此理")
        self.assertIsNone(search_meta.begin_season)

    def test_literal_movie_title_survives_wrong_primary_recognition(self):
        f = fixture(MediaType.MOVIE, title="哥斯拉-0.0")
        wrong = f.mediachain.recognize_media.return_value
        wrong.title, wrong.year, wrong.media_id = "哥斯拉", "2014", "124905"
        right = copy.copy(wrong)
        right.title, right.year, right.media_id = "哥斯拉-0.0", "2026", "1381071"
        f.mediachain.search_medias.return_value = [wrong, right]
        f.mediachain.recognize_media.side_effect = lambda **kw: right if kw.get("media_id") == "1381071" else wrong
        self.assertEqual(self.run_refresh(f), MOD.Status.SUBSCRIPTION_ADDED.value)
        self.assertEqual((f.rows[None]["title"], f.rows[None]["media_id"]), ("哥斯拉-0.0", "1381071"))
        self.assertEqual(f.mediachain.search_medias.call_args.kwargs["meta"].name, "哥斯拉-0.0")

    def test_blue_planet_separate_series_uses_real_first_season(self):
        f = fixture(title="蓝色星球 第三季")
        target = f.mediachain.recognize_media.return_value
        target.title, target.original_title, target.media_id = "蓝色星球3", "Blue Planet III", "208929"
        target.season_info = []
        target.seasons = {1: list(range(1, 7))}
        self.assertEqual(self.run_refresh(f), MOD.Status.SUBSCRIPTION_ADDED.value)
        self.assertEqual(set(f.rows), {1})
        self.assertEqual(f.rows[1]["media_id"], "208929")

    def test_special_uses_verified_main_episodes_when_catalog_empty(self):
        f = fixture(title="兰香如故·花胜秋宴")
        f.plugin._DoubanRankPlusOptimized__get_rss_info.return_value[0]["doubanid"] = None
        media = f.mediachain.recognize_media.return_value
        media.title, media.media_source, media.media_id = "兰香如故·花胜秋宴", MediaSource.Douban, "39004014"
        media.seasons, media.season_info = {}, []
        f.mediachain.search_medias.return_value = [media]
        self.assertEqual(self.run_refresh(f), MOD.Status.SUBSCRIPTION_ADDED.value)
        self.assertEqual(set(f.rows), {1})
        self.assertEqual(f.rows[1]["total_episode"], 2)


class WashTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture()
        self.plugin = self.f.plugin
        self.plugin._enabled = True
        self.now = datetime.datetime.now()
        self.tv = types.SimpleNamespace(
            id=4, name="Example", year="2025", username=self.plugin.plugin_name,
            type=MediaType.TV.value, best_version=1, best_version_full=0, season=2,
            episode_group=None, start_episode=1, total_episode=2, state="R",
            media_source=MediaSource.TMDB.value, media_id="123", date="2025-01-01",
            last_update="2025-10-01", current_priority=0, episode_priority={},
        )
        self.f.subscribechain.subscription_repository.get.return_value = self.tv
        self.media = self.f.mediachain.recognize_media.return_value
        self.media.release_date = "2025-01-01"
        self.library = Mock()
        self.library.iteminfo.return_value = types.SimpleNamespace(
            media_source=MediaSource.TMDB.value, media_id="123"
        )
        self.f.mediachain.media_exists.return_value = types.SimpleNamespace(
            type=MediaType.TV, server="Emby", itemid="42", seasons={2: [1, 2]},
        )
        self.series = {"id": 123, "status": "Ended", "in_production": False,
                       "last_episode_to_air": {"season_number": 2, "episode_number": 2, "air_date": "2025-09-01"},
                       "seasons": [{"season_number": 2, "episode_count": 2}]}
        self.season = {"season_number": 2, "episodes": [
            {"episode_number": 1, "air_date": "2025-08-01"},
            {"episode_number": 2, "air_date": "2025-09-01"},
        ]}
        self.f.mediachain.tmdb_info.side_effect = lambda _, t, season=None: self.season if season is not None else self.series

    def ready(self):
        return MOD.ready_to_finish(self.tv, self.media, self.library, self.f.mediachain, self.now.date())

    def test_requires_confirmed_ending_and_exact_library_coverage(self):
        self.assertTrue(self.ready())
        self.series["status"] = "Returning Series"
        self.assertFalse(self.ready())
        self.series["last_episode_to_air"]["season_number"] = 3
        self.assertTrue(self.ready())
        self.series["next_episode_to_air"] = {"season_number": 2, "episode_number": 3}
        self.assertFalse(self.ready())
        del self.series["next_episode_to_air"]
        self.f.mediachain.media_exists.return_value.seasons = {2: [1], 3: [2]}
        self.assertFalse(self.ready())
        self.f.mediachain.media_exists.return_value.seasons = {2: [1, 2]}
        self.library.iteminfo.return_value.media_id = "999"
        self.assertFalse(self.ready())
        self.library.iteminfo.return_value.media_id = "123"
        self.series["seasons"][0]["episode_count"] = 3
        self.assertFalse(self.ready())

    def test_movie_checks_release_and_media_server_identity(self):
        self.tv.type = MediaType.MOVIE.value
        self.media.type = MediaType.MOVIE
        self.f.mediachain.media_exists.return_value.type = MediaType.MOVIE
        self.assertTrue(self.ready())
        self.media.release_date = "2099-01-01"
        self.assertFalse(self.ready())
        self.media.release_date = "2025-01-01"
        self.f.mediachain.media_exists.return_value = None
        self.assertFalse(self.ready())

    def test_native_guard_blocks_owned_incomplete_and_ignores_others(self):
        def event(subscribe, cancel=False):
            return types.SimpleNamespace(event_data=types.SimpleNamespace(
                subscribe=subscribe, mediainfo=self.media, cancel=cancel, source="other", reason="prior veto",
            ))

        with patch.object(MOD, "MediaServerChain", return_value=self.library):
            good = event(self.tv)
            self.plugin.check_subscription_completion(good)
            self.assertFalse(good.event_data.cancel)
            self.f.mediachain.media_exists.return_value = None
            missing = event(self.tv)
            self.plugin.check_subscription_completion(missing)
            self.assertTrue(missing.event_data.cancel)
            other = copy.copy(self.tv)
            other.username = "manual"
            untouched = event(other)
            self.plugin.check_subscription_completion(untouched)
            self.assertFalse(untouched.event_data.cancel)
            vetoed = event(self.tv, cancel=True)
            self.plugin.check_subscription_completion(vetoed)
            self.assertEqual(vetoed.event_data.source, "other")

    def test_deadline_starts_only_when_ready_and_refreshes_after_download(self):
        self.f.subscribechain.is_best_version_complete.return_value = False
        self.tv.last_update = (self.now - datetime.timedelta(days=1)).isoformat()
        finished = self.f.subscribechain._SubscribeChain__finish_subscribe
        with patch.object(MOD, "list_subscriptions", return_value=types.SimpleNamespace(
                items=[self.tv], has_next=False)), patch.object(MOD, "MediaServerChain", return_value=self.library), \
                patch.object(self.f.subscribechain.subscription_repository, "get", return_value=self.tv) as read:
            self.plugin.check_wash_deadlines()
            record = self.f.store["wash_ready_since"]["4"]
            self.assertGreaterEqual(datetime.datetime.fromisoformat(record["since"]), self.now)
            record["since"] = (self.now - datetime.timedelta(days=46)).isoformat()
            self.plugin.check_wash_deadlines()
            finished.assert_not_called()
            self.tv.last_update = (self.now - datetime.timedelta(days=46)).isoformat()
            read.side_effect = [self.tv, self.tv, None]
            self.plugin.check_wash_deadlines()
            finished.assert_called_once()
            self.assertEqual(self.f.store["wash_ready_since"], {})

    def test_expired_wash_clock_survives_missing_provider_then_finishes(self):
        self.f.subscribechain.is_best_version_complete.return_value = False
        record = {"scope": ["2025-01-01", "themoviedb", "123", MediaType.TV.value, 2, 2, "episode_wash_days"],
                  "since": "2020-01-01T00:00:00"}
        self.f.store["wash_ready_since"] = {"4": record}
        present = self.f.mediachain.media_exists.return_value
        self.f.mediachain.media_exists.return_value = None
        with patch.object(MOD, "list_subscriptions", return_value=types.SimpleNamespace(
                items=[self.tv], has_next=False)), patch.object(MOD, "MediaServerChain", return_value=self.library):
            self.plugin.check_wash_deadlines()
            self.assertEqual(self.f.store["wash_ready_since"], {"4": record})
            self.f.subscribechain._SubscribeChain__finish_subscribe.assert_not_called()
            self.f.subscribechain.sync_subscription_delete_scope.assert_not_called()
            self.f.mediachain.media_exists.return_value = present
            self.f.subscribechain.subscription_repository.get.side_effect = [self.tv, self.tv, None]
            self.plugin.check_wash_deadlines()
        self.f.subscribechain._SubscribeChain__finish_subscribe.assert_called_once()

    def test_unfulfilled_expiration_removes_active_only(self):
        self.f.mediachain.media_exists.return_value = None
        self.f.store["history"] = [{"title": "Example"}]
        delete_scope = self.f.subscribechain.sync_subscription_delete_scope
        context = MagicMock()
        context.__enter__.return_value.execute.return_value = True
        delete_scope.return_value = context
        with patch.object(MOD, "list_subscriptions", return_value=types.SimpleNamespace(
                items=[self.tv], has_next=False)), patch.object(MOD, "MediaServerChain", return_value=self.library):
            self.plugin.check_wash_deadlines()
        context.__enter__.return_value.execute.assert_called_once_with(4, types.SimpleNamespace(
            username=self.plugin.plugin_name, is_superuser=False))
        self.assertEqual(self.f.store["history"], [{"title": "Example"}])
        self.assertEqual(self.f.store["subscription_expirations"]["4"]["status"], "removed")
        self.f.subscribechain._SubscribeChain__finish_subscribe.assert_not_called()

    def test_mid_season_break_overrides_ended_or_later_season(self):
        self.season["episodes"][-1]["episode_type"] = "mid_season"
        self.assertFalse(self.ready())
        self.series["last_episode_to_air"]["season_number"] = 3
        self.assertFalse(self.ready())
        self.season["episodes"][-1]["episode_type"] = "finale"
        self.assertTrue(self.ready())

    def test_time_limit_defaults_and_zero(self):
        config = self.plugin.get_form()[1]
        for key, days in {"movie_subscription_days": 360, "full_subscription_days": 180,
                          "episode_subscription_days": 90, "movie_wash_days": 180,
                          "full_wash_days": 90, "episode_wash_days": 45}.items():
            self.assertEqual(config[key], days)
        self.plugin._subscription_days["episode_subscription_days"] = 0
        self.f.mediachain.media_exists.return_value = None
        with patch.object(MOD, "list_subscriptions", return_value=types.SimpleNamespace(
                items=[self.tv], has_next=False)), patch.object(MOD, "MediaServerChain", return_value=self.library), \
                patch.object(MOD, "recover_failed_downloads", autospec=True) as recover:
            self.plugin.check_wash_deadlines()
        recover.assert_called_once_with(self.f.subscribechain, self.tv, self.media, self.f.mediachain, None)
        self.f.subscribechain.sync_subscription_delete_scope.assert_not_called()

    def test_unlimited_preserves_native_completion_guard(self):
        self.assertFalse(MOD.wash_due("2020-01-01", None, 0, self.now))
        self.plugin._wash_days["episode_wash_days"] = 0
        self.f.subscribechain.is_best_version_complete.return_value = True
        with patch.object(MOD, "list_subscriptions", return_value=types.SimpleNamespace(
                items=[self.tv], has_next=False)), patch.object(MOD, "MediaServerChain", return_value=self.library), \
                patch.object(self.f.subscribechain.subscription_repository, "get", side_effect=[self.tv, self.tv, None]):
            self.plugin.check_wash_deadlines()
        self.f.subscribechain._SubscribeChain__finish_subscribe.assert_called_once()

    def test_legacy_owner_wash_and_normal_subscriptions_are_managed(self):
        legacy_wash = copy.copy(self.tv)
        legacy_wash.id = 11
        legacy_wash.username = "豆瓣榜单Plus优化版"
        legacy_normal_done = copy.copy(self.tv)
        legacy_normal_done.id = 12
        legacy_normal_done.username = "豆瓣榜单Plus优化版"
        legacy_normal_done.best_version = 0
        legacy_normal_expired = copy.copy(self.tv)
        legacy_normal_expired.id = 13
        legacy_normal_expired.username = "豆瓣榜单Plus优化版"
        legacy_normal_expired.best_version = 0
        legacy_normal_expired.media_id = "124"
        legacy_normal_expired.date = "2025-01-01"
        legacy_normal_expired.last_update = "2025-02-01"

        event = types.SimpleNamespace(event_data=types.SimpleNamespace(
            subscribe=legacy_wash, mediainfo=self.media, cancel=False, source="", reason="",
        ))
        with patch.object(MOD, "MediaServerChain", return_value=self.library):
            self.f.mediachain.media_exists.return_value = None
            self.plugin.check_subscription_completion(event)
            self.assertTrue(event.event_data.cancel)
            self.f.mediachain.media_exists.return_value = types.SimpleNamespace(
                type=MediaType.TV, server="Emby", itemid="42", seasons={2: [1, 2]},
            )
            event.event_data.cancel = False
            self.plugin.check_subscription_completion(event)
            self.assertFalse(event.event_data.cancel)

        self.f.subscribechain.is_best_version_complete.return_value = False
        rows = {12: legacy_normal_done, 13: legacy_normal_expired}
        media_124 = copy.copy(self.media)
        media_124.media_id = "124"
        media_124.tmdb_id = 124
        self.f.mediachain.recognize_media.side_effect = (
            lambda **kw: media_124 if kw.get("media_id") == "124" else self.media
        )
        exists_by_id = {
            "123": types.SimpleNamespace(type=MediaType.TV, server="Emby", itemid="42", seasons={2: [1, 2]}),
            "124": None,
        }

        def get_sub(sid):
            return rows.get(sid)

        def finish_sub(sub, media, meta):
            rows.pop(sub.id, None)

        self.f.subscribechain.subscription_repository.get.side_effect = get_sub
        self.f.subscribechain._SubscribeChain__finish_subscribe.side_effect = finish_sub
        self.f.mediachain.media_exists.side_effect = lambda mediainfo: exists_by_id[getattr(mediainfo, "media_id", "123")]

        context = MagicMock()
        context.__enter__.return_value.execute.return_value = True
        self.f.subscribechain.sync_subscription_delete_scope.return_value = context
        with patch.object(MOD, "list_subscriptions", return_value=types.SimpleNamespace(
                items=[legacy_normal_done, legacy_normal_expired], has_next=False)) as list_mock, \
                patch.object(MOD, "MediaServerChain", return_value=self.library):
            self.plugin.check_wash_deadlines()

        self.assertEqual(
            list_mock.call_args.args[0],
            {"usernames": ("豆瓣榜单订阅Plus优化版", "豆瓣榜单Plus优化版")},
        )
        self.f.subscribechain._SubscribeChain__finish_subscribe.assert_called_once()
        self.assertEqual(self.f.subscribechain._SubscribeChain__finish_subscribe.call_args.args[0].id, 12)
        context.__enter__.return_value.execute.assert_called_once_with(
            13, types.SimpleNamespace(username="豆瓣榜单Plus优化版", is_superuser=False),
        )
        self.assertFalse(self.f.store.get("wash_ready_since"))

        # Clone isolation: primary legacy owner must not be managed by a clone instance.
        clone = MOD.DoubanRankPlusOptimized()
        clone.__class__ = type("DoubanRankPlusOptimized_clone", (MOD.DoubanRankPlusOptimized,), {})
        clone._enabled = True
        self.assertEqual(
            clone._subscription_owners,
            ("豆瓣榜单订阅Plus优化版 (DoubanRankPlusOptimized_clone)", "豆瓣榜单Plus优化版 (DoubanRankPlusOptimized_clone)"),
        )
        clone_event = types.SimpleNamespace(event_data=types.SimpleNamespace(
            subscribe=legacy_wash, mediainfo=self.media, cancel=False, source="", reason="",
        ))
        clone.check_subscription_completion(clone_event)
        self.assertFalse(clone_event.event_data.cancel)

    def test_patrol_recognition_reuses_cache_and_refreshes_library_movie_release_date(self):
        self.f.subscribechain.is_best_version_complete.return_value = False
        with patch.object(MOD, "list_subscriptions", return_value=types.SimpleNamespace(
                items=[self.tv], has_next=False)), patch.object(MOD, "MediaServerChain", return_value=self.library):
            self.plugin.check_wash_deadlines()
            self.plugin.check_wash_deadlines()
        self.assertEqual(self.f.mediachain.recognize_media.call_count, 1)
        self.assertTrue(self.f.mediachain.recognize_media.call_args.kwargs["cache"])

        movie = copy.copy(self.tv)
        movie.id = 21
        movie.type = MediaType.MOVIE.value
        movie.season = None
        movie.total_episode = None
        movie.last_update = "2020-01-01"
        stale_movie = copy.copy(self.media)
        stale_movie.type = MediaType.MOVIE
        stale_movie.release_date = "2099-01-01"
        fresh_movie = copy.copy(stale_movie)
        fresh_movie.release_date = "2025-01-01"
        self.f.mediachain.media_exists.return_value.type = MediaType.MOVIE
        self.f.mediachain.recognize_media.reset_mock()
        self.f.mediachain.recognize_media.side_effect = [stale_movie, fresh_movie]
        self.f.subscribechain.is_best_version_complete.return_value = True
        self.plugin._media_cache.clear()
        with patch.object(MOD, "list_subscriptions", return_value=types.SimpleNamespace(
                items=[movie], has_next=False)), patch.object(MOD, "MediaServerChain", return_value=self.library), \
                patch.object(self.f.subscribechain.subscription_repository, "get", side_effect=[movie, movie, None]):
            self.plugin.check_wash_deadlines()
        self.assertEqual([c.kwargs["cache"] for c in self.f.mediachain.recognize_media.call_args_list], [True, False])
        self.f.subscribechain._SubscribeChain__finish_subscribe.assert_called_once()


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        @dataclass
        class Row:
            id: int = 4
            username: str = "owned"
            date: str = "2025-01-01"
            type: str = MediaType.TV.value
            episode_group: str | None = None
            season: int = 2
            start_episode: int = 1
            total_episode: int = 3
            best_version_full: bool = False
            media_source: str = "themoviedb"
            media_id: str = "123"
            current_priority: int = 100
            episode_priority: dict | None = None
            note: list | None = None

        self.sub = Row(episode_priority={"1": 100, "2": 100, "3": 100}, note=[1, 2, 3])
        self.media = types.SimpleNamespace(media_source="themoviedb", media_id="123")
        self.chain = Mock()
        self.chain.parse_subscribe_source_keyword.return_value = {"id": 4, "season": 2}
        self.chain.subscription_repository.get.return_value = self.sub
        self.mutation = MagicMock()
        self.chain.sync_subscription_mutation_scope.return_value = self.mutation
        self.media_chain = Mock()
        self.service = Mock(type="qbittorrent")
        self.service.instance.get_torrents.return_value = ([], False)
        self.library = Mock(type="emby")
        self.library.instance.get_user.return_value = "library-user"
        self.media_chain.media_exists.return_value = None

    def run_recovery(self, rows, missing, transfers=()):
        from contextlib import ExitStack
        recovery = MOD.recovery
        with ExitStack() as stack:
            stack.enter_context(patch.object(recovery, "DownloaderHelper", return_value=Mock(
                get_service=Mock(return_value=self.service))))
            stack.enter_context(patch.object(recovery, "MediaServerHelper", return_value=Mock(
                get_services=Mock(return_value={"main": self.library}))))
            stack.enter_context(patch.object(recovery, "list_download_history", return_value=types.SimpleNamespace(
                items=rows, has_next=False)))
            stack.enter_context(patch.object(recovery, "list_transfer_history", return_value=types.SimpleNamespace(
                items=transfers, has_next=False)))
            MOD.recover_failed_downloads(self.chain, self.sub, self.media, self.media_chain, missing)
        return self.mutation.__enter__.return_value.update

    def download(self, episodes="E01-E03", hash_="hash", note=None):
        return types.SimpleNamespace(date="2025-03-01", seasons="S02", episodes=episodes,
                                     note={"source": "Subscribe|{}", **(note or {})}, downloader="qb",
                                     download_hash=hash_)

    def test_legacy_pack_recovers_only_missing_failed_episodes(self):
        transferred = types.SimpleNamespace(seasons="S02", episodes="E02")
        update = self.run_recovery([self.download()], {2, 3}, [transferred])
        self.assertEqual(update.call_args.args[1], {"episode_priority": {"1": 100, "2": 100, "3": 0},
                                                   "note": [1, 2], "current_priority": 0, "lack_episode": 1})

    def test_modern_history_and_an_alternative_still_downloading(self):
        self.service.instance.get_torrents.side_effect = [([], False), ([{"state": "downloading"}], False)]
        modern = {"subscription_download": {"subscription_id": 4, "best_version_full": False,
                                            "initial_episodes": [3]}}
        update = self.run_recovery([self.download(hash_="new", note=modern), self.download("E03")], {3})
        update.assert_not_called()

    def test_failed_movie_can_recover_but_outage_cannot_clear_priority(self):
        self.sub = replace(self.sub, type=MediaType.MOVIE.value, season=None)
        self.chain.subscription_repository.get.return_value = self.sub
        self.chain.parse_subscribe_source_keyword.return_value = {"id": 4, "season": None}
        self.library.instance.get_user.return_value = None
        self.run_recovery([self.download()], None).assert_not_called()
        self.library.instance.get_user.return_value = "library-user"
        self.service.instance.get_torrents.return_value = ([], True)
        self.run_recovery([self.download()], None).assert_not_called()
        self.service.instance.get_torrents.return_value = ([], False)
        update = self.run_recovery([self.download()], None)
        self.assertEqual(update.call_args.args[1], {"current_priority": 0})


class HistoryPageTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture()
        self.plugin = self.f.plugin
        self.f.store["history"] = [
            {"unique": f"{day}-{index}", "title": "Work", "time_full": f"2026-11-{day} 08:{index:02d}:00",
             "status": MOD.Status.UNRECOGNIZED.value if index == 0 else MOD.Status.SUBSCRIPTION_ADDED.value}
            for day in (12, 13, 14) for index in range(22)
        ] + [{"title": "Legacy without time"}]

    def test_all_history_starts_at_twenty_and_can_flip_pages(self):
        self.plugin._history_type = MOD.HistoryDataType.ALL.value
        first = self.plugin.get_history_page().data
        self.assertEqual((first["total"], first["pages"], len(first["records"])), (67, 4, 20))
        self.assertEqual(first["records"][0]["key"], "14-21")
        second = self.plugin.get_history_page(page=2).data
        self.assertEqual(second["records"][0]["key"], "14-1")
        last = self.plugin.get_history_page(page=99, page_size=50).data
        self.assertEqual((last["page"], len(last["records"])), (2, 17))
        self.assertEqual(len(self.f.store["history"]), 67)

    def test_single_day_inclusive_range_empty_and_inverted(self):
        first, last = datetime.date(2026, 11, 12), datetime.date(2026, 11, 13)
        day = self.plugin.get_history_page(start=last, page_size=50).data
        self.assertEqual(len(day["records"]), 22)
        self.assertTrue(all(row["key"].startswith("13-") for row in day["records"]))
        ran = self.plugin.get_history_page(start=first, end=last, page_size=50).data
        self.assertEqual(len(ran["records"]), 44)
        self.assertEqual(ran["statistics"], day["statistics"])
        self.assertFalse(self.plugin.get_history_page(start=last, end=first).success)
        empty = self.plugin.get_history_page(start=datetime.date(2025, 1, 1)).data
        self.assertEqual((empty["total"], empty["page"], empty["records"]), (0, 1, []))
        self.assertFalse(self.plugin.get_history_page(page_size=1000).success)

    def test_saved_history_type_is_applied_before_pagination(self):
        self.plugin._history_type = MOD.HistoryDataType.UNRECOGNIZED.value
        row = self.plugin.get_history_page(start=datetime.date(2026, 11, 12)).data
        self.assertEqual([item["key"] for item in row["records"]], ["12-0"])

    def test_history_proxies_saved_douban_img_and_explains_legacy_wait(self):
        self.f.store["history"] = [{
            "unique": "waiting", "title": "A title that stays complete", "type": "电视剧",
            "poster": "https://img9.doubanio.com/view/photo/m/public/poster.jpg",
            "status": MOD.Status.SEASON_UNKNOWN.value, "retry": {"attempts": 4, "next_retry_at": None},
        }]
        with patch.object(MOD.settings, "API_V1_STR", "/api/v1", create=True):
            record = self.plugin.get_history_page().data["records"][0]
        self.assertIn("/api/v1/system/img/", repr(record["card"]))
        self.assertIn("cache=true", repr(record["card"]))
        self.assertIn("自动尝试订阅", str(record["details"]))
        self.assertNotIn("重试上限", str(record["details"]))
        self.assertEqual(record["title"], "A title that stays complete")


class ContractTests(unittest.TestCase):
    def test_version_api_models_auth_and_clone_paths(self):
        self.assertEqual(MOD.DoubanRankPlusOptimized.plugin_version, "2.4.3")
        f = fixture()
        apis = {api["path"]: api for api in f.plugin.get_api()}
        self.assertEqual(apis["/delete_history"]["auth"], "bear")
        self.assertEqual(apis["/retry_history"]["auth"], "bear")
        self.assertEqual(apis["/history-page"]["auth"], "bear")
        self.assertEqual(apis["/migrate-history"]["auth"], "apikey")
        for api in apis.values():
            self.assertIn("response_model", api)
        self.assertEqual(f.plugin._plugin_id, "DoubanRankPlusOptimized")
        source = (ROOT / "plugins.v3/doubanrankplusoptimized/__init__.py").read_text(encoding="utf-8")
        for forbidden in ("app.core", "app.utils", "app.log", "app.plugins", "app.modules.douban.apiv2",
                          "SessionFactory", "tmdbid=mediainfo"):
            self.assertNotIn(forbidden, source)

    def test_native_route_registration_models_without_http_client(self):
        from fastapi import FastAPI
        f = fixture()
        app = FastAPI()
        for api in f.plugin.get_api():
            route = dict(api)
            route.pop("auth", None)
            route.pop("summary", None)
            app.add_api_route(**route)
        schema = app.openapi()["paths"]
        for path in ("/history-page", "/delete_history", "/retry_history", "/migrate-history", "/migrate-config"):
            self.assertIn(path, schema)
        self.assertIn("application/json", schema["/retry_history"]["post"]["responses"]["200"]["content"])

    def test_empty_reinit_one_shot_and_stop(self):
        f = fixture()
        f.plugin.init_plugin({"enabled": True, "proxy": True, "rss_addrs": "https://example.invalid/rss"})
        self.assertTrue(f.plugin.get_state())
        f.plugin.init_plugin(None)
        self.assertFalse(f.plugin.get_state())
        self.assertEqual(f.plugin.get_service(), [])
        f.plugin.update_config = Mock()
        f.plugin.init_plugin({"enabled": True, "clear": True, "onlyonce": True})
        saved = f.plugin.update_config.call_args.args[0]
        self.assertFalse(saved["onlyonce"])
        self.assertFalse(saved["clear"])
        f.plugin.stop_service()
        self.assertTrue(f.plugin._event.is_set())


class GovernanceTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture(mtype=MediaType.MOVIE, title="Example", all_seasons=False)
        self.plugin = self.f.plugin
        self.plugin._enabled = True

    def test_normalization_fallback_and_library_baseline_seeding_and_skip(self):
        from tempfile import TemporaryDirectory
        gov = MOD.governance
        self.assertEqual(
            gov.normalize_strm_stem_for_rules("Work.2025.2160p.Ultra HD BluRay.DoVi.H.265.TrueHD 7.1.strm"),
            "Work.2025.2160p.Ultra HD BluRay.DoVi.x265.TrueHD 7.1",
        )
        self.assertEqual(
            gov.normalize_strm_stem_for_rules("Work_2025_2160p_BluRay_H.265.strm"),
            "Work_2025_2160p_BluRay_x265",
        )
        self.assertEqual(
            gov.normalize_strm_stem_for_rules("Work.2025.2160p.Ultra HD Blu-ray REMUX.H.265.DTS-HD MA 5.1-Mo Cuishle.strm"),
            "Work.2025.2160p.Ultra HD Blu-ray REMUX.HDR.H.265.DTS-HD MA 5.1-Mo Cuishle",
        )
        self.assertEqual(
            gov.normalize_strm_stem_for_rules("Work.2025.2160p.Ultra HD BluRay Remux.DoVi.HDR.H.265.strm"),
            "Work.2025.2160p.Ultra HD BluRay Remux.DoVi.HDR.H.265",
        )
        self.assertEqual(
            gov.normalize_strm_stem_for_rules("Work.2025.2160p.UHD.BluRay.Remux.SDR.H.265.strm"),
            "Work.2025.2160p.UHD.BluRay.Remux.SDR.H.265",
        )
        self.assertEqual(
            gov.normalize_strm_stem_for_rules("Work.2025.1080p.BluRay.Remux.H.264.strm"),
            "Work.2025.1080p.BluRay.Remux.H.264",
        )

        # Ranking groups filter strips "前置" (never lets lone "前置过滤" assign 100); returns None if ranking_groups empty.
        chain = Mock()
        chain.systemconfig = types.SimpleNamespace(get=lambda *_: ["前置过滤", "外语电影"])
        chain.filter_torrents.return_value = [types.SimpleNamespace(pri_order=80)]
        media = copy.copy(self.f.mediachain.recognize_media.return_value)
        media.release_date = "2025-01-01"
        self.assertIsNone(gov.score_media_filename(chain, media, "Work.2025.720p.strm", rule_groups=["前置过滤"]))
        self.assertEqual(gov.score_media_filename(chain, media, "Work.2025.2160p.BluRay.H.265.strm"), 80)

        def probe_score(_groups, torrents, mediainfo=None):
            for t in torrents:
                if "WEB-DL" in t.title and "-ADWeb" in t.title:
                    t.pri_order = 96
                    return [t]
                if "BluRay" in t.title and "-CHDBits" in t.title:
                    t.pri_order = 85
                    return [t]
                if "WEB-DL-HHWEB" in t.title:
                    t.pri_order = 78
                    return [t]
            return []

        chain.filter_torrents.side_effect = probe_score
        self.assertEqual(gov.score_media_filename(chain, media, "Work.2025.2160p.WEB-DL.DoVi.H.265.strm"), 95)
        self.assertEqual(gov.score_media_filename(chain, media, "Work.2025.2160p.BluRay.H.265.strm"), 84)
        self.assertEqual(gov.score_media_filename(chain, media, "Work.2025.2160p.H.265.DDP 5.1.strm"), 77)
        self.assertEqual(gov.score_media_filename(chain, media, "Work.2025.720p.strm"), 1)
        chain.filter_torrents.side_effect = lambda _g, ts, mediainfo=None: ts
        self.assertIsNone(gov.score_media_filename(chain, media, "Work.2025.2160p.WEB-DL.strm"))

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "Movies" / "外语电影" / "Example (2026) {tmdb-123}"
            work.mkdir(parents=True)
            (work / "extras").mkdir()
            (work / "extras" / "Trailer.2160p.BluRay.Remux.strm").write_text("/115/trailer")
            (work / "Example.2026.2160p.BluRay.H.265.TrueHD.strm").write_text("/115/path")
            # Build index once and verify it does not descend inside tagged work dirs.
            index = gov.build_strm_work_index((root,))
            self.assertEqual(index[(MediaSource.TMDB, "123")], [work])
            self.plugin._strm_roots = str(root)
            self.plugin.subscribechain.systemconfig = types.SimpleNamespace(get=lambda *_: ["前置过滤", "外语电影"])
            self.f.mediachain.media_exists.return_value = types.SimpleNamespace(
                type=MediaType.MOVIE, server="Emby", itemid="42", seasons=None,
            )
            lib = Mock()
            lib.iteminfo.return_value = types.SimpleNamespace(media_source=MediaSource.TMDB, media_id="123")

            def score_movie(groups, torrents, mediainfo=None):
                for t in torrents:
                    if "Trailer" in t.title:
                        raise AssertionError("extras/ trailer should be ignored")
                    if "x265" in t.title and "Remux" not in t.title:
                        t.pri_order = 80
                        return [t]
                    if "Remux" in t.title:
                        t.pri_order = 100
                        return [t]
                return []

            self.plugin.subscribechain.filter_torrents.side_effect = score_movie
            with patch.object(MOD, "MediaServerChain", return_value=lib):
                status, _ = self.plugin._DoubanRankPlusOptimized__checke_and_add_subscribe(MetaInfo("Example"), media, None, "/movies")
            self.assertEqual(status, MOD.Status.SUBSCRIPTION_ADDED)
            self.assertEqual(self.f.rows[None]["current_priority"], 80)

            # Upgrade on disk to tier-1 Remux (100) + released + Emby confirmed -> skips redundant wash sub.
            self.f.rows.clear()
            (work / "Example.2026.2160p.BluRay.Remux.H.265.strm").write_text("/115/remux")
            with patch.object(MOD, "MediaServerChain", return_value=lib):
                status2, _ = self.plugin._DoubanRankPlusOptimized__checke_and_add_subscribe(MetaInfo("Example"), media, None, "/movies")
            self.assertEqual(status2, MOD.Status.MEDIA_EXISTS)
            self.assertEqual(self.plugin.subscribechain.add.call_count, 1)

            # Orphan STRM without Emby confirmation (media_exists=None) does NOT skip with MEDIA_EXISTS.
            self.f.rows.clear()
            self.f.mediachain.media_exists.return_value = None
            status3, _ = self.plugin._DoubanRankPlusOptimized__checke_and_add_subscribe(MetaInfo("Example"), media, None, "/movies")
            self.assertEqual(status3, MOD.Status.SUBSCRIPTION_ADDED)
            self.assertIsNone(self.f.rows[None].get("current_priority"))

    def test_tv_partial_baseline_episode_span_and_backfill_safety(self):
        from tempfile import TemporaryDirectory
        gov = MOD.governance
        tv_fix = fixture(mtype=MediaType.TV, title="Show S01", all_seasons=False)
        plugin = tv_fix.plugin
        plugin._enabled = True
        media = copy.copy(tv_fix.mediachain.recognize_media.return_value)
        media.seasons = {1: [1, 2, 3]}
        media.season_info = [{"season_number": 1, "episode_count": 3, "air_date": "2026-01-01"}]

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "TvShows" / "欧美剧" / "Example (2026) {tmdb-123}"
            season_dir = work / "Season 1"
            season_dir.mkdir(parents=True)
            # S01E01-1080p must parse ONLY episode 1, never 1..1080.
            (season_dir / "Example.S01E01-1080p.WEB-DL.H.265.strm").write_text("/strm1")
            (season_dir / "Example.S01E02.2160p.WEB-DL.H.265.strm").write_text("/strm2")
            (work / "Specials").mkdir()
            (work / "Specials" / "Example.S00E01.2160p.strm").write_text("/special")
            collected = gov._collect_strm_files(work, MediaType.TV, 1)
            self.assertEqual(sorted(collected.keys()), [1, 2])

            plugin._strm_roots = str(root)
            plugin.subscribechain.systemconfig = types.SimpleNamespace(get=lambda *_: ["欧美剧"])
            plugin.subscribechain.filter_torrents.side_effect = lambda _g, ts, mediainfo=None: [
                setattr(t, "pri_order", 100 if "2160p" in t.title else 1) or t for t in ts
            ]
            tv_fix.mediachain.media_exists.return_value = types.SimpleNamespace(
                type=MediaType.TV, server="Emby", itemid="42", seasons={1: [1, 2]},
            )
            lib = Mock()
            lib.iteminfo.return_value = types.SimpleNamespace(media_source=MediaSource.TMDB, media_id="123")

            with patch.object(MOD, "MediaServerChain", return_value=lib):
                status, _ = plugin._DoubanRankPlusOptimized__checke_and_add_subscribe(MetaInfo("Show S01"), media, 1, "/tv")
            self.assertEqual(status, MOD.Status.SUBSCRIPTION_ADDED)
            created = tv_fix.rows[1]
            self.assertEqual(created["episode_priority"], {"1": 1, "2": 100, "3": 0})
            self.assertEqual(created["note"], [1, 2])
            self.assertEqual(created["current_priority"], 0)
            self.assertEqual(created["lack_episode"], 1)

            # Even when E01=100, E02=1 (complete=True, best_score=100, current_priority=1), MUST NOT skip with MEDIA_EXISTS!
            tv_fix.rows.clear()
            (season_dir / "Example.S01E03.1080p.WEB-DL.H.265.strm").write_text("/strm3")
            tv_fix.mediachain.media_exists.return_value = types.SimpleNamespace(
                type=MediaType.TV, server="Emby", itemid="42", seasons={1: [1, 2, 3]},
            )
            with patch.object(MOD, "MediaServerChain", return_value=lib):
                status_mix, _ = plugin._DoubanRankPlusOptimized__checke_and_add_subscribe(MetaInfo("Show S01"), media, 1, "/tv")
            self.assertEqual(status_mix, MOD.Status.SUBSCRIPTION_ADDED)
            self.assertEqual(tv_fix.rows[1]["current_priority"], 1)
            self.assertEqual(tv_fix.rows[1]["lack_episode"], 0)

            # Active backfill uses full snapshot (prepare_subscribe_progress_fields), never backfills when missing=None.
            sub = types.SimpleNamespace(
                id=50, name="Show", year="2026", type=MediaType.TV.value,
                media_source="themoviedb", media_id="123", username=plugin.plugin_name,
                date="2026-01-01", last_update=None, season=1, start_episode=1, total_episode=3,
                episode_group=None, best_version=1, best_version_full=0, state="R",
                current_priority=0, episode_priority={"1": 0, "2": 0, "3": 0}, note=[], lack_episode=3,
            )
            chain = Mock()
            chain.subscription_repository.get.return_value = sub
            mutation_ctx = MagicMock()
            chain.sync_subscription_mutation_scope.return_value = mutation_ctx
            baseline = {
                "current_priority": 95,
                "episode_priority": {"1": 95, "2": 95, "3": 95},
                "note": [1, 2, 3],
                "lack_episode": 0,
            }
            self.assertFalse(gov.backfill_subscription_baseline(chain, sub, baseline, plugin.plugin_name, missing=None))
            updated = gov.backfill_subscription_baseline(chain, sub, baseline, plugin.plugin_name, missing={3})
            self.assertTrue(updated)
            payload = mutation_ctx.__enter__.return_value.update.call_args.args[1]
            self.assertEqual(payload["episode_priority"], {"1": 95, "2": 95, "3": 0})
            self.assertEqual(payload["note"], [1, 2])
            self.assertEqual(payload["lack_episode"], 1)

            # Post-add sync repairs SubscribeChain.add overwriting lack_episode=0 -> total_episode=3.
            drift_sub = copy.copy(sub)
            drift_sub.episode_priority = {"1": 95, "2": 95, "3": 95}
            drift_sub.note = [1, 2, 3]
            drift_sub.current_priority = 95
            drift_sub.lack_episode = 3
            chain.subscription_repository.get.return_value = drift_sub
            repaired = gov.backfill_subscription_baseline(
                chain, drift_sub, baseline, plugin.plugin_name, require_library_verified=False,
            )
            self.assertTrue(repaired)
            self.assertEqual(mutation_ctx.__enter__.return_value.update.call_args.args[1]["lack_episode"], 0)

    def test_dual_pool_smart_routing(self):
        from tempfile import TemporaryDirectory
        gov = MOD.governance
        media = copy.copy(self.f.mediachain.recognize_media.return_value)
        media.type = MediaType.TV
        media.seasons = {1: [1, 2], 2: [1, 2]}
        media.season_info = [
            {"season_number": 1, "episode_count": 2, "air_date": "2024-01-01"},
            {"season_number": 2, "episode_count": 2, "air_date": "2026-01-01"},
        ]
        chain = Mock()
        chain.tmdb_info.side_effect = lambda tid, mtype, season=None: (
            {
                "id": 123, "status": "Returning Series", "in_production": True,
                "last_episode_to_air": {"season_number": 2, "episode_number": 1, "air_date": "2026-01-01"},
                "next_episode_to_air": {"season_number": 2, "episode_number": 2},
                "seasons": [{"season_number": 1, "episode_count": 2}, {"season_number": 2, "episode_count": 2}],
            } if season is None else {
                "season_number": season,
                "episodes": [
                    {"episode_number": 1, "air_date": "2024-01-01", "episode_type": "standard"},
                    {"episode_number": 2, "air_date": "2024-01-02", "episode_type": "finale"},
                ] if season == 1 else [{"episode_number": 1, "air_date": "2026-01-01"}],
            }
        )
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # S01 finished -> main pool even if base_save_path was /updating; S02 ongoing -> updating pool.
            routed_s1 = gov.resolve_optimal_save_path(
                "/updating", media, chain, season=1, today=datetime.date(2026, 5, 1),
                strm_roots=(root,), main_tv_path="/main", updating_tv_path="/updating",
            )
            routed_s2 = gov.resolve_optimal_save_path(
                "/main", media, chain, season=2, today=datetime.date(2026, 5, 1),
                strm_roots=(root,), main_tv_path="/main", updating_tv_path="/updating",
            )
            self.assertEqual(routed_s1, "/main")
            self.assertEqual(routed_s2, "/updating")

            # Existing STRM in main forces main; unrelated custom path stays untouched.
            s2_main = root / "TvShows" / "欧美剧" / "Example (2026) {tmdb-123}" / "Season 2"
            s2_main.mkdir(parents=True)
            (s2_main / "Example.S02E01.strm").write_text("/strm")
            routed_existing = gov.resolve_optimal_save_path(
                "/updating", media, chain, season=2, today=datetime.date(2026, 5, 1),
                strm_roots=(root,), main_tv_path="/main", updating_tv_path="/updating",
            )
            self.assertEqual(routed_existing, "/main")
            self.assertEqual(
                gov.resolve_optimal_save_path(
                    "/custom/unrelated", media, chain, season=1, today=datetime.date(2026, 5, 1),
                    strm_roots=(root,), main_tv_path="/main", updating_tv_path="/updating",
                ),
                "/custom/unrelated",
            )

    def test_resource_selection_same_group_affinity_guards_priority_and_episodes(self):
        media = types.SimpleNamespace(type=MediaType.TV, media_source=MediaSource.TMDB, media_id="123")
        meta_e5 = types.SimpleNamespace(type=MediaType.TV, begin_season=2, episode_list=[5])
        meta_e6 = types.SimpleNamespace(type=MediaType.TV, begin_season=2, episode_list=[6])
        ctx_other = types.SimpleNamespace(
            media_info=media, meta_info=meta_e5,
            torrent_info=types.SimpleNamespace(title="Example.S02E05.2160p.WEB-DL-ZmWeb", pri_order=95, seeders=10),
        )
        ctx_pref = types.SimpleNamespace(
            media_info=media, meta_info=meta_e5,
            torrent_info=types.SimpleNamespace(title="Example.S02E05.2160p.WEB-DL-ADWeb", pri_order=95, seeders=10),
        )
        ctx_pref_dead = types.SimpleNamespace(
            media_info=media, meta_info=meta_e5,
            torrent_info=types.SimpleNamespace(title="Example.S02E05.2160p.WEB-DL-ADWeb", pri_order=95, seeders=0),
        )
        ctx_higher = types.SimpleNamespace(
            media_info=media, meta_info=meta_e5,
            torrent_info=types.SimpleNamespace(title="Example.S02E05.2160p.Remux-CHD", pri_order=100, seeders=10),
        )
        ctx_missing_ep = types.SimpleNamespace(
            media_info=media, meta_info=meta_e6,
            torrent_info=types.SimpleNamespace(title="Example.S02E06.2160p.WEB-DL-ZmWeb", pri_order=95, seeders=10),
        )
        ctx_pack = types.SimpleNamespace(
            media_info=media, meta_info=types.SimpleNamespace(type=MediaType.TV, begin_season=2, episode_list=[5, 6]),
            torrent_info=types.SimpleNamespace(title="Example.S02E05-E06.2160p.WEB-DL-ZmWeb", pri_order=95, seeders=10),
        )
        ctx_pref_e6 = types.SimpleNamespace(
            media_info=media, meta_info=meta_e6,
            torrent_info=types.SimpleNamespace(title="Example.S02E06.2160p.WEB-DL-ADWeb", pri_order=95, seeders=10),
        )
        history_page = types.SimpleNamespace(items=[
            types.SimpleNamespace(seasons="S02", torrent_name="Example.S02E01.2160p.WEB-DL-ADWeb"),
            types.SimpleNamespace(seasons="S02", torrent_name="Example.S02E02.2160p.WEB-DL-ADWeb"),
        ])

        with patch.object(MOD.governance, "list_download_history", return_value=history_page):
            ev1 = types.SimpleNamespace(event_data=types.SimpleNamespace(
                contexts=[ctx_other, ctx_pref], updated=False, updated_contexts=None, source="",
            ))
            self.plugin.on_resource_selection(ev1)
            self.assertTrue(ev1.event_data.updated)
            self.assertEqual(ev1.event_data.updated_contexts, [ctx_pref])

            # Dead preferred torrent (seeders=0) MUST NOT suppress healthy fallback.
            ev_dead = types.SimpleNamespace(event_data=types.SimpleNamespace(
                contexts=[ctx_other, ctx_pref_dead], updated=False, updated_contexts=None, source="",
            ))
            self.plugin.on_resource_selection(ev_dead)
            self.assertFalse(ev_dead.event_data.updated)

            # Fragmented single-episode preferred MUST NOT suppress a full multi-episode pack.
            ev_pack = types.SimpleNamespace(event_data=types.SimpleNamespace(
                contexts=[ctx_pack, ctx_pref, ctx_pref_e6], updated=False, updated_contexts=None, source="",
            ))
            self.plugin.on_resource_selection(ev_pack)
            self.assertFalse(ev_pack.event_data.updated)

            ev_higher = types.SimpleNamespace(event_data=types.SimpleNamespace(
                contexts=[ctx_higher, ctx_pref], updated=False, updated_contexts=None, source="",
            ))
            self.plugin.on_resource_selection(ev_higher)
            self.assertFalse(ev_higher.event_data.updated)

            ev_missing = types.SimpleNamespace(event_data=types.SimpleNamespace(
                contexts=[ctx_pref, ctx_missing_ep], updated=False, updated_contexts=None, source="",
            ))
            self.plugin.on_resource_selection(ev_missing)
            self.assertFalse(ev_missing.event_data.updated)

    def test_config_roundtrip_preserves_new_keys_and_unowned_invariants(self):
        saved_configs = []
        p = fixture(mtype=MediaType.MOVIE, title="Example", all_seasons=False).plugin
        p.update_config = lambda cfg: saved_configs.append(cfg)
        p.get_data = lambda _k: None
        p.save_data = lambda *_a: None
        p.init_plugin({
            "enabled": True,
            "onlyonce": True,
            "seed_library_baseline": False,
            "smart_pool_routing": False,
            "same_group_affinity": False,
            "manage_unowned_wash": False,
            "strm_roots": "/custom/strm",
            "main_tv_save_path": "/custom/main",
            "updating_tv_save_path": "/custom/upd",
        })
        p.stop_service()
        self.assertTrue(saved_configs)
        persisted = saved_configs[-1]
        self.assertFalse(persisted["seed_library_baseline"])
        self.assertFalse(persisted["smart_pool_routing"])
        self.assertFalse(persisted["same_group_affinity"])
        self.assertFalse(persisted["manage_unowned_wash"])
        self.assertEqual(persisted["strm_roots"], "/custom/strm")
        self.assertEqual(persisted["main_tv_save_path"], "/custom/main")
        self.assertEqual(persisted["updating_tv_save_path"], "/custom/upd")

        # Unowned invariants: episode_group / start_episode != 1 / non-TMDB TV are excluded.
        gov = MOD.governance
        bad_ep_grp = types.SimpleNamespace(
            username=None, best_version=1, state="R", type=MediaType.TV.value,
            episode_group="grp1", start_episode=1, season=1, total_episode=10,
            media_source="themoviedb", media_id="123",
        )
        bad_non_tmdb = types.SimpleNamespace(
            username=None, best_version=1, state="R", type=MediaType.TV.value,
            episode_group=None, start_episode=1, season=1, total_episode=10,
            media_source="douban", media_id="456",
        )
        self.assertFalse(gov.is_unowned_wash_subscription(bad_ep_grp))
        self.assertFalse(gov.is_unowned_wash_subscription(bad_non_tmdb))

    def test_unowned_wash_governance_and_clone_and_admin_isolation(self):
        unowned_wash = types.SimpleNamespace(
            id=91, name="Unowned", year="2020", type=MediaType.MOVIE.value,
            media_source="themoviedb", media_id="901", username=None,
            date="2020-01-01", last_update=None, season=None, start_episode=1,
            total_episode=1, episode_group=None, best_version=1, best_version_full=0, state="R",
        )
        admin_wash = copy.copy(unowned_wash)
        admin_wash.id = 92
        admin_wash.username = "admin"
        unowned_normal = copy.copy(unowned_wash)
        unowned_normal.id = 93
        unowned_normal.best_version = 0

        self.assertTrue(self.plugin._owns_subscription(unowned_wash))
        self.assertFalse(self.plugin._owns_subscription(admin_wash))
        self.assertFalse(self.plugin._owns_subscription(unowned_normal))

        clone = MOD.DoubanRankPlusOptimized()
        clone.__class__ = type("DoubanRankPlusOptimized_clone", (MOD.DoubanRankPlusOptimized,), {})
        clone._enabled = True
        self.assertFalse(clone._owns_subscription(unowned_wash))

        media_901 = types.SimpleNamespace(
            title="Unowned", original_title="Unowned", year="2020", type=MediaType.MOVIE,
            tmdb_id=901, media_source=MediaSource.TMDB, media_id="901", release_date="2020-01-01",
        )
        self.plugin.mediachain = Mock()
        self.plugin.mediachain.recognize_media.return_value = media_901
        self.plugin.mediachain.media_exists.return_value = None
        self.plugin.subscribechain = Mock()
        self.plugin.subscribechain.subscription_repository.get.return_value = unowned_wash
        del_ctx = MagicMock()
        del_ctx.__enter__.return_value.execute.return_value = True
        self.plugin.subscribechain.sync_subscription_delete_scope.return_value = del_ctx

        with patch.object(MOD, "list_subscriptions", side_effect=[
            types.SimpleNamespace(items=[unowned_wash, admin_wash, unowned_normal], has_next=False),
            types.SimpleNamespace(items=[], has_next=False),
        ]), patch.object(MOD, "MediaServerChain", return_value=Mock()):
            self.plugin.check_wash_deadlines()

        del_ctx.__enter__.return_value.execute.assert_called_once_with(
            91, types.SimpleNamespace(username="豆瓣榜单订阅Plus优化版", is_superuser=True),
        )

    def test_v242_namespace_isolation_group_probe_multiep_and_emby_verified_add(self):
        from tempfile import TemporaryDirectory
        gov = MOD.governance
        wash = MOD.wash

        # 1. Rejected real release group MUST NOT be stripped to probe official groups; group-less technical suffixes still probe.
        chain = Mock()
        chain.systemconfig = types.SimpleNamespace(get=lambda *_: ["国产剧"])

        def strict_official(_groups, torrents, mediainfo=None):
            for t in torrents:
                if "-HHWEB" in t.title or "-ADWeb" in t.title:
                    t.pri_order = 94
                    return [t]
            return []

        chain.filter_torrents.side_effect = strict_official
        tv_media = copy.copy(self.f.mediachain.recognize_media.return_value)
        tv_media.type = MediaType.TV
        self.assertEqual(
            gov.score_media_filename(chain, tv_media, "BadShow.2026.S01E01.2160p.WEB-DL.DV.H.265-GarbageGroup.mkv"),
            1,
        )
        self.assertEqual(
            gov.score_media_filename(chain, tv_media, "GoodShow.2026.S01E01.2160p.WEB-DL.DV.H.265.10-bit.strm"),
            93,
        )

        # 2. Movie vs TV TMDB ID namespace collision & tupei/dedup_backup exclusion + strict multi-episode parsing.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            movie_dir = root / "Movies" / "欧美电影" / "镜子 (1975) {tmdb-1396}"
            tv_dir = root / "TvShows" / "欧美剧" / "绝命毒师 (2008) {tmdb-1396}"
            tupei_dir = root / "tupei" / "Movies" / "欧美电影" / "镜子 (1975) {tmdb-1396}"
            backup_dir = root / "dedup_backup_2026" / "Movies" / "镜子 (1975) {tmdb-1396}"
            for d in (movie_dir, tv_dir / "Season 1", tv_dir / "Season 10", tupei_dir, backup_dir):
                d.mkdir(parents=True)
            (movie_dir / "镜子.1975.1080p.BluRay.strm").write_text("/m")
            (tupei_dir / "镜子.1975.2160p.Remux-HHWEB.strm").write_text("/tupei")
            (backup_dir / "镜子.1975.2160p.Remux-HHWEB.strm").write_text("/bak")
            (tv_dir / "Season 1" / "绝命毒师.S01E01-2026.2160p.WEB-DL-HHWEB.strm").write_text("/t1")
            (tv_dir / "Season 1" / "绝命毒师.S01E03 - 4-5-1.2160p.WEB-DL-HHWEB.strm").write_text("/t3")
            (tv_dir / "Season 1" / "绝命毒师.S01E12 - 2%.2160p.WEB-DL-HHWEB.strm").write_text("/t12")
            (tv_dir / "Season 1" / "绝命毒师.S01E14-10-bit.2160p.WEB-DL-HHWEB.strm").write_text("/t14")
            (tv_dir / "Season 1" / "绝命毒师.S01E24-S02E01.2160p.WEB-DL-HHWEB.strm").write_text("/t24")
            (tv_dir / "Season 10" / "绝命毒师.S10E17-18.1080p.WEB-DL-HHWEB.strm").write_text("/t1718")

            idx = gov.build_strm_work_index((root,))
            self.assertEqual(gov.locate_library_work_dirs((root,), MediaSource.TMDB, "1396", work_index=idx, mtype=MediaType.MOVIE), [movie_dir])
            self.assertEqual(gov.locate_library_work_dirs((root,), MediaSource.TMDB, "1396", work_index=idx, mtype=MediaType.TV), [tv_dir])
            self.assertEqual(gov.locate_library_work_dirs((root,), MediaSource.TMDB, "1396", mtype=MediaType.MOVIE), [movie_dir])
            self.assertEqual(gov.locate_library_work_dirs((root,), MediaSource.TMDB, "1396", mtype=MediaType.TV), [tv_dir])

            # Movie baseline must NOT pick up TV's 2160p HHWEB or tupei/backup dirs.
            movie_media = copy.copy(self.f.mediachain.recognize_media.return_value)
            movie_media.type = MediaType.MOVIE
            movie_media.media_id = "1396"
            movie_media.tmdb_id = 1396
            chain.filter_torrents.side_effect = lambda _g, ts, mediainfo=None: [
                setattr(t, "pri_order", 100 if "2160p" in t.title else 60) or t for t in ts
            ]
            mb = gov.infer_library_baseline(chain, movie_media, strm_roots=(root,), rule_groups=["外语电影"], work_index=idx)
            self.assertEqual(mb["current_priority"], 60)

            # Strict multi-episode parsing checks.
            s1 = gov._collect_strm_files(tv_dir, MediaType.TV, 1)
            self.assertEqual(sorted(s1.keys()), [1, 3, 12, 14, 24])
            s10 = gov._collect_strm_files(tv_dir, MediaType.TV, 10)
            self.assertEqual(sorted(s10.keys()), [17, 18])

            # 3. release_finished & resolve_optimal_save_path handle total_episode=None and trailing slash safely.
            no_total_media = copy.copy(tv_media)
            no_total_media.media_id = "999999"
            no_total_media.tmdb_id = 999999
            no_total_media.seasons = {}
            no_total_media.season_info = []
            tmdb_mock = Mock()
            tmdb_mock.tmdb_info.return_value = {"id": 999999, "status": "Ended", "seasons": []}
            pseudo_none = types.SimpleNamespace(type=MediaType.TV.value, season=1, total_episode=None)
            self.assertFalse(wash.release_finished(pseudo_none, no_total_media, tmdb_mock, datetime.date(2026, 12, 8)))
            self.assertEqual(
                gov.resolve_optimal_save_path(
                    "/updating/", no_total_media, tmdb_mock, season=1, today=datetime.date(2026, 12, 8),
                    strm_roots=(root,), main_tv_path="/main", updating_tv_path="/updating", allow_host_discovery=False,
                ),
                "/updating",
            )

            # 4. Initial add MUST verify season episodes in Emby (never seed unverified Season 2 or dangling E03).
            tv_fix = fixture(mtype=MediaType.TV, title="Multi S02", all_seasons=False)
            p = tv_fix.plugin
            p._enabled = True
            p._strm_roots = str(root)
            m2 = copy.copy(tv_fix.mediachain.recognize_media.return_value)
            m2.media_id = "1396"
            m2.tmdb_id = 1396
            m2.seasons = {1: [1, 2], 2: [1, 2]}
            m2.season_info = [
                {"season_number": 1, "episode_count": 2, "air_date": "2024-01-01"},
                {"season_number": 2, "episode_count": 2, "air_date": "2026-01-01"},
            ]
            s2_dir = tv_dir / "Season 2"
            s2_dir.mkdir(parents=True)
            (s2_dir / "绝命毒师.S02E01.2160p.WEB-DL-HHWEB.strm").write_text("/unverified")
            (s2_dir / "绝命毒师.S02E02.2160p.WEB-DL-HHWEB.strm").write_text("/unverified")
            p.subscribechain.systemconfig = types.SimpleNamespace(get=lambda *_: ["欧美剧"])
            p.subscribechain.filter_torrents.side_effect = lambda _g, ts, mediainfo=None: [
                setattr(t, "pri_order", 95) or t for t in ts
            ]
            # Emby has ONLY Season 1, NOT Season 2!
            tv_fix.mediachain.media_exists.return_value = types.SimpleNamespace(
                type=MediaType.TV, server="Emby", itemid="42", seasons={1: [1, 2]},
            )
            lib = Mock()
            lib.iteminfo.return_value = types.SimpleNamespace(media_source=MediaSource.TMDB, media_id="1396")
            with patch.object(MOD, "MediaServerChain", return_value=lib):
                st_s2, _ = p._DoubanRankPlusOptimized__checke_and_add_subscribe(MetaInfo("Multi S02"), m2, 2, "/tv")
            self.assertEqual(st_s2, MOD.Status.SUBSCRIPTION_ADDED)
            self.assertNotIn("episode_priority", tv_fix.rows[2])

        # 5. Timezone-aware vs naive datetime normalization in wash_due never raises TypeError & ignores invalid dates.
        self.assertTrue(
            wash.wash_due(
                "2026-01-01T00:00:00+00:00",
                "2026-01-02 08:00:00",
                10,
                datetime.datetime(2026, 1, 12, 8, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=8))),
            )
        )
        self.assertFalse(
            wash.wash_due(
                "2026-01-01T00:00:00Z",
                "2026-01-02 08:00:00",
                10,
                datetime.datetime(2026, 1, 12, 7, 59, 0),
            )
        )
        self.assertIsNone(wash.parse_local_datetime("not-a-date"))
        self.assertFalse(wash.wash_due("not-a-date", "2026-01-02", 10, datetime.datetime(2026, 2, 1)))

        # 6. Adversarial probe edge cases (no false positives on E02/HDR10+/DTS-ES/1080i; catches -Garbage-HD/-Bad.Group/.mkv.strm)
        chain.filter_torrents.side_effect = strict_official
        for groupless in (
            "Show.2024.S01E01-E02.2160p.WEB-DL.strm",
            "Show.2024.S01E01-S01E02.2160p.WEB-DL.strm",
            "Movie.2024.2160p.WEB-DL-HDR10+.strm",
            "Movie.2024.2160p.WEB-DL.DTS-ES.strm",
            "Movie.2024.2160p.WEB-DL-1080i.strm",
        ):
            self.assertEqual(gov.score_media_filename(chain, tv_media, groupless), 93, groupless)
        for bad_grouped in (
            "Show.2024.S01E01.2160p.WEB-DL-Garbage-HD.mkv",
            "Show.2024.S01E01.2160p.WEB-DL-Trash-WEB.mkv",
            "Show.2024.S01E01.2160p.WEB-DL-Bad.Group.mkv",
            "Show.2024.S01E01.2160p.WEB-DL-BadGroup.CHS.mkv",
            "Show.2024.S01E01.2160p.WEB-DL-GarbageGroup.mkv.strm",
        ):
            self.assertEqual(gov.score_media_filename(chain, tv_media, bad_grouped), 1, bad_grouped)

        # 7. Adversarial multi-episode edge cases (channels/decimals/chained hyphens/cross-season) + bounded root classification
        with TemporaryDirectory() as tmp2:
            parent_trap = Path(tmp2) / "tv" / "strm_root"
            flat_anime = parent_trap / "Anime" / "日番" / "Frieren (2023) {tmdb-209867}"
            doc_flat = parent_trap / "纪录片" / "Planet (2024) {tmdb-8888}"
            movie_under_tv_mount = parent_trap / "纪录片" / "SoloDoc (2024) {tmdb-8889}"
            for d in (flat_anime, doc_flat, movie_under_tv_mount):
                d.mkdir(parents=True)
            (flat_anime / "[VCB-Studio] Frieren - 01.strm").write_text("/a1")
            (doc_flat / "Planet.S01E01-5.1.2160p.strm").write_text("/d1")
            (doc_flat / "Planet.S01E01-7.1.TrueHD.strm").write_text("/d2")
            (doc_flat / "Planet.S01E01-60.fps.2160p.strm").write_text("/d3")
            (doc_flat / "Planet.S03E03-4-5-1.2160p.strm").write_text("/d4")
            (doc_flat / "Planet.S00E01-S01E02.2160p.strm").write_text("/d5")
            (movie_under_tv_mount / "SoloDoc.2024.2160p.strm").write_text("/m1")

            self.assertEqual(gov._classify_work_dir_media_type(flat_anime, roots=(parent_trap,)), MediaType.TV)
            # Ancestor "/tv/" outside strm_root must NOT misclassify a movie inside strm_root as TV!
            self.assertEqual(gov._classify_work_dir_media_type(movie_under_tv_mount, roots=(parent_trap,)), MediaType.MOVIE)
            self.assertEqual(sorted(gov._collect_strm_files(doc_flat, MediaType.TV, 1).keys()), [1, 2])
            self.assertEqual(sorted(gov._collect_strm_files(doc_flat, MediaType.TV, 3).keys()), [3])

            # Emby outage during initial add must degrade cleanly and still create subscription.
            tv_fix2 = fixture(mtype=MediaType.MOVIE, title="Outage", all_seasons=False)
            p2 = tv_fix2.plugin
            p2._enabled = True
            p2._strm_roots = str(parent_trap)
            m_out = copy.copy(tv_fix2.mediachain.recognize_media.return_value)
            broken_lib = Mock()
            broken_lib.iteminfo.side_effect = RuntimeError("emby timeout")
            tv_fix2.mediachain.media_exists.return_value = types.SimpleNamespace(
                type=MediaType.MOVIE, server="Emby", itemid="9", seasons=None,
            )
            with patch.object(MOD, "MediaServerChain", return_value=broken_lib):
                st_out, _ = p2._DoubanRankPlusOptimized__checke_and_add_subscribe(MetaInfo("Outage"), m_out, None, "/movies")
            self.assertEqual(st_out, MOD.Status.SUBSCRIPTION_ADDED)


class MovieYearAndTmdbResolutionTests(unittest.TestCase):
    def test_movie_rolling_window_and_future_unlock_without_affecting_tv(self):
        # 1. Movie rolling window=1 in 2026 -> allows 2025/2026, blocks 2024 and 2027 (future).
        now_2026 = datetime.datetime(2026, 12, 11, 17, 0, 0)
        now_2027 = datetime.datetime(2027, 2, 1, 10, 0, 0)

        for yr, expected_status in (
            ("2024", MOD.Status.YEAR_NOT_MATCH.value),
            ("2025", MOD.Status.SUBSCRIPTION_ADDED.value),
            ("2026", MOD.Status.SUBSCRIPTION_ADDED.value),
            ("2027", MOD.Status.YEAR_NOT_MATCH.value),
            ("", MOD.Status.YEAR_UNKNOWN.value),
        ):
            f = fixture(MediaType.MOVIE, title=f"Film-{yr or 'none'}")
            f.plugin._movie_recent_years = 1
            f.plugin._movie_skip_future = True
            f.plugin._DoubanRankPlusOptimized__get_rss_info.return_value = [
                {"title": f"Film-{yr or 'none'}", "year": yr or None, "doubanid": f"9{yr or '0'}"}
            ]
            media = f.mediachain.recognize_media.return_value
            media.title = f"Film-{yr or 'none'}"
            media.year = yr
            media.title_year = f"{media.title} ({yr})" if yr else media.title
            with patch.object(MOD, "current_local_now", return_value=now_2026):
                f.plugin._DoubanRankPlusOptimized__start_task()
            rec = f.store["history"][0]
            self.assertEqual(rec["status"], expected_status, f"year={yr}")
            if yr == "2027":
                self.assertEqual(rec.get("future_year"), 2027)
                # In 2027: history replay alone (empty RSS) does NOT subscribe; live RSS DOES unlock & subscribe!
                f.plugin._DoubanRankPlusOptimized__get_rss_info.return_value = []
                with patch.object(MOD, "current_local_now", return_value=now_2027):
                    f.plugin._DoubanRankPlusOptimized__start_task()
                self.assertEqual(f.store["history"][0]["status"], MOD.Status.YEAR_NOT_MATCH.value)
                self.assertEqual(len(f.rows), 0)

                f.plugin._DoubanRankPlusOptimized__get_rss_info.return_value = [
                    {"title": "Film-2027", "year": "2027", "doubanid": "92027"}
                ]
                with patch.object(MOD, "current_local_now", return_value=now_2027):
                    f.plugin._DoubanRankPlusOptimized__start_task()
                self.assertEqual(f.store["history"][0]["status"], MOD.Status.SUBSCRIPTION_ADDED.value)
                self.assertNotIn("future_year", f.store["history"][0])
                self.assertIn(None, f.rows)

        # 2. Returning TV series with Season 1 premiere year 2011 is NOT blocked by movie_recent_years!
        f_tv = fixture(MediaType.TV, title="老剧", all_seasons=False)
        f_tv.plugin._movie_recent_years = 1
        f_tv.plugin._movie_skip_future = True
        f_tv.plugin._DoubanRankPlusOptimized__get_rss_info.return_value = [
            {"title": "老剧", "year": "2026", "doubanid": "8888", "season": 13}
        ]
        tv_media = f_tv.mediachain.recognize_media.return_value
        tv_media.title = "老剧"
        tv_media.year = "2011"
        tv_media.season_info = [{"season_number": 13, "episode_count": 10, "air_date": "2026-10-01"}]
        tv_media.seasons = {13: list(range(1, 11))}
        with patch.object(MOD, "current_local_now", return_value=now_2026):
            f_tv.plugin._DoubanRankPlusOptimized__start_task()
        self.assertEqual(f_tv.store["history"][0]["status"], MOD.Status.SUBSCRIPTION_ADDED.value)
        self.assertIn(13, f_tv.rows)

        # 3. Malformed / negative movie_recent_years safely defaults to 0.
        self.assertEqual(MOD.DoubanRankPlusOptimized._DoubanRankPlusOptimized__non_negative_int("-3", 0), 0)
        self.assertEqual(MOD.DoubanRankPlusOptimized._DoubanRankPlusOptimized__non_negative_int("abc", 0), 0)
        self.assertEqual(MOD.DoubanRankPlusOptimized._DoubanRankPlusOptimized__non_negative_int("2", 0), 2)

    def test_invisible_format_char_stripped_for_tmdb_lookup(self):
        f = fixture(MediaType.MOVIE, title="神探之痕迹\u200e")
        f.plugin._require_tmdb = True
        tmdb_movie = copy.copy(f.mediachain.recognize_media.return_value)
        tmdb_movie.title = "神探之痕迹"
        tmdb_movie.original_title = "神探之痕迹"
        tmdb_movie.year = "2026"
        tmdb_movie.media_source = MediaSource.TMDB
        tmdb_movie.media_id = "1439171"
        tmdb_movie.tmdb_id = 1439171
        f.mediachain.recognize_media.side_effect = (
            lambda **kw: tmdb_movie
            if kw.get("media_id") == "1439171"
            or (kw.get("meta") and kw["meta"].name == "神探之痕迹")
            else None
        )
        f.mediachain.search_medias.return_value = [tmdb_movie]
        f.plugin._DoubanRankPlusOptimized__start_task()
        self.assertEqual(f.store["history"][0]["status"], MOD.Status.SUBSCRIPTION_ADDED.value)
        self.assertEqual(f.rows[None]["media_source"], MediaSource.TMDB)
        self.assertEqual(f.rows[None]["media_id"], "1439171")

    def test_tv_sequel_and_subtitle_resolve_exact_tmdb_season_only(self):
        def mk_tv(mid, title, orig, year, seasons_spec, source=MediaSource.TMDB):
            return types.SimpleNamespace(
                type=MediaType.TV, title=title, original_title=orig, year=year,
                title_year=f"{title} ({year})", media_source=source, media_id=str(mid),
                tmdb_id=int(mid) if source == MediaSource.TMDB else None,
                vote_average=8.0, genre_ids=[], overview="", get_poster_image=lambda: None,
                season_info=[{"season_number": s, "episode_count": eps, "air_date": f"{sy}-01-01"} for s, eps, sy in seasons_spec],
                seasons={s: list(range(1, eps + 1)) for s, eps, _ in seasons_spec},
                season_years={s: sy for s, _, sy in seasons_spec},
            )

        # Case A: "好搭档2" (2026) -> tmdb:243761 Season 2 ONLY (is_seasons_all=True must NOT add S1!).
        gp_tmdb = mk_tv("243761", "好搭档", "굿파트너", "2024", [(1, 16, "2024"), (2, 16, "2026")])
        gp_db = mk_tv("37172392", "好搭档2", "굿파트너2", "2026", [(1, 16, "2026")], MediaSource.Douban)
        f = fixture(MediaType.TV, title="好搭档2", all_seasons=True)
        f.plugin._require_tmdb = True
        f.plugin._DoubanRankPlusOptimized__get_rss_info.return_value = [
            {"title": "好搭档2", "year": "2026", "doubanid": "37172392"}
        ]
        f.mediachain.convert_media_identity.return_value = None
        f.mediachain.search_medias.side_effect = (
            lambda meta=None, media_source=None: [gp_tmdb] if meta and meta.name == "好搭档" else [gp_db]
        )
        f.mediachain.recognize_media.side_effect = (
            lambda **kw: gp_tmdb if kw.get("media_id") == "243761"
            else (gp_db if kw.get("media_id") == "37172392" else None)
        )
        f.plugin._DoubanRankPlusOptimized__start_task()
        self.assertEqual(f.store["history"][0]["status"], MOD.Status.SUBSCRIPTION_ADDED.value)
        self.assertEqual(set(f.rows.keys()), {2})
        self.assertEqual((f.rows[2]["media_source"], f.rows[2]["media_id"]), (MediaSource.TMDB, "243761"))

        # Case B: "魔鬼的计谋：死亡重启" (2026, Douban 14 eps) disambiguated from sibling "魔鬼的计谋：B计划" (6 eps) -> tmdb:214582 S3.
        dp_main = mk_tv("214582", "魔鬼的计谋", "데블스 플랜", "2023", [(1, 12, "2023"), (2, 12, "2025"), (3, 14, "2026")])
        dp_sib = mk_tv("342270", "魔鬼的计谋：B计划", "데블스플랜 B", "2026", [(1, 6, "2026")])
        dp_db = mk_tv("37662385", "魔鬼的计谋：死亡重启", "魔鬼的计谋：死亡重启", "2026", [(1, 14, "2026")], MediaSource.Douban)
        f2 = fixture(MediaType.TV, title="魔鬼的计谋：死亡重启", all_seasons=True)
        f2.plugin._require_tmdb = True
        f2.plugin._DoubanRankPlusOptimized__get_rss_info.return_value = [
            {"title": "魔鬼的计谋：死亡重启", "year": "2026", "doubanid": "37662385"}
        ]
        f2.mediachain.convert_media_identity.return_value = None
        f2.mediachain.search_medias.side_effect = (
            lambda meta=None, media_source=None: [dp_main, dp_sib] if meta and meta.name == "魔鬼的计谋" else [dp_db]
        )
        f2.mediachain.recognize_media.side_effect = (
            lambda **kw: {"214582": dp_main, "342270": dp_sib, "37662385": dp_db}.get(str(kw.get("media_id") or ""))
        )
        f2.plugin._DoubanRankPlusOptimized__start_task()
        self.assertEqual(f2.store["history"][0]["status"], MOD.Status.SUBSCRIPTION_ADDED.value)
        self.assertEqual(set(f2.rows.keys()), {3})
        self.assertEqual(f2.rows[3]["media_id"], "214582")

        # Case C: "奔跑吧·大湾区篇" (2026, Douban 8 eps) with ambiguous main (12 eps) + sibling (3 eps) -> deferred when require_tmdb=True!
        kr_main = mk_tv("98031", "奔跑吧", "奔跑吧", "2014", [(14, 12, "2026")])
        kr_sib = mk_tv("239870", "奔跑吧·特别篇", "奔跑吧·特别篇", "2020", [(7, 3, "2026")])
        kr_db = mk_tv("38993119", "奔跑吧·大湾区篇", "奔跑吧·大湾区篇", "2026", [(1, 8, "2026")], MediaSource.Douban)
        f3 = fixture(MediaType.TV, title="奔跑吧·大湾区篇", all_seasons=True)
        f3.plugin._require_tmdb = True
        f3.plugin._DoubanRankPlusOptimized__get_rss_info.return_value = [
            {"title": "奔跑吧·大湾区篇", "year": "2026", "doubanid": "38993119"}
        ]
        f3.mediachain.convert_media_identity.return_value = None
        f3.mediachain.search_medias.side_effect = (
            lambda meta=None, media_source=None: [kr_main, kr_sib] if meta and meta.name == "奔跑吧" else [kr_db]
        )
        f3.mediachain.recognize_media.side_effect = (
            lambda **kw: {"98031": kr_main, "239870": kr_sib, "38993119": kr_db}.get(str(kw.get("media_id") or ""))
        )
        f3.plugin._DoubanRankPlusOptimized__start_task()
        self.assertEqual(f3.store["history"][0]["status"], MOD.Status.IDENTITY_MISMATCH.value)
        self.assertTrue(f3.store["history"][0].get("awaiting_tmdb"))
        self.assertEqual(len(f3.rows), 0)

        # Case D: "披荆斩棘2026" without doubanid resolves to TMDB:131040 S6.
        pj = mk_tv("131040", "披荆斩棘", "披荆斩棘", "2021", [(5, 27, "2025"), (6, 23, "2026")])
        f4 = fixture(MediaType.TV, title="披荆斩棘2026", all_seasons=True)
        f4.plugin._require_tmdb = True
        f4.plugin._DoubanRankPlusOptimized__get_rss_info.return_value = [
            {"title": "披荆斩棘2026", "year": "2026", "doubanid": None, "mtype": "tv"}
        ]
        f4.mediachain.search_medias.side_effect = (
            lambda meta=None, media_source=None: [pj] if meta and meta.name == "披荆斩棘" else []
        )
        f4.mediachain.recognize_media.side_effect = (
            lambda **kw: pj if kw.get("media_id") == "131040" else None
        )
        f4.plugin._DoubanRankPlusOptimized__start_task()
        self.assertEqual(f4.store["history"][0]["status"], MOD.Status.SUBSCRIPTION_ADDED.value)
        self.assertEqual(set(f4.rows.keys()), {6})
        self.assertEqual(f4.rows[6]["media_id"], "131040")

        # Case E: MP convert_media_identity projects Douban "好搭档2" -> TMDB "好搭档" (243761) -> matches S2 ONLY!
        f5 = fixture(MediaType.TV, title="好搭档2", all_seasons=True)
        f5.plugin._require_tmdb = True
        f5.plugin._DoubanRankPlusOptimized__get_rss_info.return_value = [
            {"title": "好搭档2", "year": "2026", "doubanid": "37172392", "mtype": "tv"}
        ]
        f5.mediachain.convert_media_identity.return_value = {"id": "243761"}
        f5.mediachain.search_medias.return_value = [gp_db]
        f5.mediachain.recognize_media.side_effect = (
            lambda **kw: gp_tmdb if kw.get("media_id") == "243761"
            else (gp_db if kw.get("media_id") == "37172392" else None)
        )
        with patch.object(MOD.settings, "RECOGNIZE_SOURCE", "themoviedb", create=True):
            f5.plugin._DoubanRankPlusOptimized__start_task()
        self.assertEqual(f5.store["history"][0]["status"], MOD.Status.SUBSCRIPTION_ADDED.value)
        self.assertEqual(set(f5.rows.keys()), {2})
        self.assertEqual((f5.rows[2]["media_source"], f5.rows[2]["media_id"]), (MediaSource.TMDB, "243761"))

    def test_require_tmdb_blocks_douban_orphan_then_succeeds_when_tmdb_appears(self):
        f = fixture(MediaType.TV, title="新剧")
        f.plugin._require_tmdb = True
        db_only = copy.copy(f.mediachain.recognize_media.return_value)
        db_only.title = "新剧"
        db_only.original_title = "新剧"
        db_only.year = "2026"
        db_only.media_source = MediaSource.Douban
        db_only.media_id = "456"
        f.mediachain.convert_media_identity.return_value = None
        f.mediachain.search_medias.return_value = [db_only]
        f.mediachain.recognize_media.side_effect = lambda **kw: db_only if kw.get("media_id") == "456" else None

        with patch.object(MOD.settings, "RECOGNIZE_SOURCE", "themoviedb", create=True):
            f.plugin._DoubanRankPlusOptimized__start_task()
        rec = f.store["history"][0]
        self.assertEqual(rec["status"], MOD.Status.IDENTITY_MISMATCH.value)
        self.assertTrue(rec.get("awaiting_tmdb"))
        self.assertEqual(len(f.rows), 0)

        # Later TMDB adds the show -> retries and creates a clean TMDB subscription (no old_identity conflict).
        tmdb_new = copy.copy(db_only)
        tmdb_new.media_source = MediaSource.TMDB
        tmdb_new.media_id = "99999"
        tmdb_new.tmdb_id = 99999
        rec["retry"]["next_retry_at"] = 0
        f.mediachain.search_medias.return_value = [tmdb_new]
        f.mediachain.recognize_media.side_effect = lambda **kw: tmdb_new if kw.get("media_id") == "99999" else None
        f.plugin._DoubanRankPlusOptimized__start_task()
        self.assertEqual(f.store["history"][0]["status"], MOD.Status.SUBSCRIPTION_ADDED.value)
        self.assertFalse(f.store["history"][0].get("awaiting_tmdb"))
        self.assertEqual((f.rows[1]["media_source"], f.rows[1]["media_id"]), (MediaSource.TMDB, "99999"))


if __name__ == "__main__":
    unittest.main()
