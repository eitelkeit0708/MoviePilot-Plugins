import datetime
import math
import re
import unicodedata
import xml.dom.minidom
from collections import OrderedDict
from copy import copy, deepcopy
from threading import Event, Lock
from urllib.parse import urlencode, urlsplit
from types import SimpleNamespace
from typing import Optional, Tuple, List, Dict, Any, TypedDict, NotRequired
import time
import random
import pytz
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from enum import Enum
from pathlib import Path

from app.schemas import Response
from app.schemas.types import ChainEventType, MediaSource, MediaType
from app.sdk.config import settings
from app.sdk.events import eventmanager
from app.sdk.logging import logger
from app.sdk.media import (
    MediaInfo,
    MetaBase,
    MetaInfo,
    build_media_key,
    resolve_media_identity,
)
from app.sdk.network import RequestUtils
from app.sdk.plugin import _PluginBase
from app.sdk.queries import list_subscriptions
from app.sdk.utilities import DomUtils
from app.chain.subscribe import SubscribeChain
from app.chain.media import MediaChain
from app.chain.mediaserver import MediaServerChain

from .governance import (
    apply_same_group_affinity,
    backfill_subscription_baseline,
    build_strm_work_index,
    deletion_actor,
    filter_mismatched_candidates,
    infer_library_baseline,
    is_unowned_wash_subscription,
    parse_strm_roots,
    preferred_season_group,
    resolve_optimal_save_path,
)
from .recovery import recover_failed_downloads
from .wash import (
    SUBSCRIPTION_DAYS,
    WASH_DAYS,
    current_local_now,
    library_missing,
    library_wash_window_expired,
    ready_to_finish,
    release_finished,
    release_finished_on,
    wash_days,
    wash_due,
)


class Status(Enum):
    UNRECOGNIZED = "未识别"
    UNCATEGORIZED = "已识别未分类"
    YEAR_NOT_MATCH = "年份不符合"
    RATING_NOT_MATCH = "评分不符合"
    MEDIA_EXISTS = "媒体库已存在"
    SUBSCRIPTION_EXISTS = "订阅已存在"
    SUBSCRIPTION_ADDED = "已添加订阅"
    SUBSCRIPTION_FAILED = "添加订阅失败"
    PARTIAL_SUCCESS = "部分订阅成功"
    PROCESS_FAILED = "处理失败"
    YEAR_UNKNOWN = "年份信息缺失"
    RATING_UNKNOWN = "评分信息缺失"
    SEASON_UNKNOWN = "季度信息缺失"
    IDENTITY_MISMATCH = "识别信息待核对"


class HistoryDataType(Enum):
    STATISTICS = "历史处理统计"
    RECOGNIZED = "已识别历史"
    UNRECOGNIZED = "未识别历史"
    ALL = "所有历史"
    LATEST = "最新12条历史"


HISTORY_PAGE_SIZES = (20, 50, 100)


class Icons(Enum):
    RECOGNIZED = "icon_recognized"
    STATISTICS = "icon_statistics"
    UNRECOGNIZED = "icon_unrecognized"
    RSS = "icon_rss"


class HistoryPayload(TypedDict):
    title: str
    type: str
    year: str
    poster: Optional[str]
    overview: str
    tmdbid: str
    doubanid: str
    unique: str
    time: str
    time_full: str
    vote: float
    status: str


class RssInfo(TypedDict):
    title: str
    link: str
    mtype: str
    doubanid: str | None
    year: str | None
    season: NotRequired[int]


class DoubanRankPlusOptimized(_PluginBase):
    # 插件名称
    plugin_name = "豆瓣榜单订阅Plus优化版"
    # 插件描述
    plugin_desc = "豆瓣榜单自动洗版订阅：电影洗版、剧集分集洗版，支持自定义RSS、按季重试与历史去重"
    # 插件图标
    plugin_icon = "https://raw.githubusercontent.com/eitelkeit0708/MoviePilot-Plugins/main/icons/DouBanRankPlus.png"
    # 插件版本
    plugin_version = "2.4.7"
    legacy_plugin_names = ("豆瓣榜单Plus优化版",)
    media_cache_ttl = 86400
    media_cache_maxsize = 1024
    # 插件作者
    plugin_author = "eitelkeit0708 (based on boeto's work)"
    # 作者主页
    author_url = "https://github.com/eitelkeit0708/MoviePilot-Plugins"
    # 插件配置项ID前缀
    plugin_config_prefix = "doubanrankplusoptimized_"
    # 加载顺序
    plugin_order = 7
    # 可使用的用户级别
    auth_level = 2

    _retry_delays = (15 * 60, 60 * 60, 6 * 60 * 60)
    _season_retry_delay = 24 * 60 * 60
    _tmdb_wait_max_attempts = 14
    _tmdb_wait_message = "尚未匹配到 TMDB 作品，按仅允许 TMDB 建订设置暂缓"
    _retryable_statuses = {
        Status.UNRECOGNIZED.value, Status.SUBSCRIPTION_FAILED.value,
        Status.PROCESS_FAILED.value, Status.YEAR_UNKNOWN.value, Status.RATING_UNKNOWN.value,
        Status.SEASON_UNKNOWN.value, Status.IDENTITY_MISMATCH.value,
    }
    _successful_statuses = {
        Status.SUBSCRIPTION_ADDED.value,
        Status.SUBSCRIPTION_EXISTS.value,
        Status.MEDIA_EXISTS.value,
    }

    subscribechain: SubscribeChain
    mediachain: MediaChain

    # 私有属性
    _msg_install = "适用于 MoviePilot V3（>=3.2.4，本次核验宿主版本）；API 在安装或重载插件时自动注册"
    _msg_migrate_install = "请确保原MP已**安装并启用**此插件"

    _scheduler = None

    _enabled: bool = False
    _cron: str = ""
    _onlyonce: bool = False
    _rss_addrs: List[str] = []
    _ranks: List[str] = []
    _vote: float = 0.0
    _clear: bool = False
    _clearflag: bool = False
    _clear_unrecognized: bool = False
    _clearflag_unrecognized: bool = False
    _proxy: bool = False
    _is_seasons_all: bool = True
    _release_year: int = 0
    _movie_recent_years: int = 0
    _movie_skip_future: bool = False
    _require_tmdb: bool = False
    _min_sleep_time: int = 3
    _max_sleep_time: int = 10
    _history_type: str = HistoryDataType.LATEST.value
    _is_exit_ip_rate_limit: bool = False
    _is_only_movies: bool = False
    _seed_library_baseline: bool = True
    _smart_pool_routing: bool = True
    _same_group_affinity: bool = True
    _guard_tv_remake_mismatch: bool = True
    _manage_unowned_wash: bool = True
    _strm_roots: str = ""
    _main_tv_save_path: str = ""
    _updating_tv_save_path: str = ""

    _migrate_from_url = ""
    _migrate_api_token = ""
    _migrate_once = False

    def __init__(self):
        """每个运行实例独立持有退出信号、任务锁及可变状态。"""
        super().__init__()
        self._event = Event()
        self._task_lock = Lock()
        self._scheduler = None
        self._rss_addrs = []
        self._ranks = []
        self._wash_days = WASH_DAYS.copy()
        self._subscription_days = SUBSCRIPTION_DAYS.copy()
        self._media_cache = OrderedDict()
        self._media_cache_lock = Lock()
        self._remake_probe_cache = OrderedDict()
        self._remake_probe_lock = Lock()
        self._task_work_index = None
        self._successful_targets = set()
        self._subscribed_targets = set()
        self._media_exists_targets = set()

    @property
    def _plugin_id(self):
        """使用宿主为原插件或分身分配的当前类名。"""
        return self.__class__.__name__

    def init_plugin(self, config: dict[str, Any] | None = None):
        self.stop_service()
        # 等旧任务退出后再更新配置，避免清除退出信号使旧任务继续运行。
        with self._task_lock:
            self._event.clear()
            self._clearflag = False
            self._clearflag_unrecognized = False
            with self._media_cache_lock:
                self._media_cache.clear()
            with self._remake_probe_lock:
                self._remake_probe_cache.clear()
            self.__configure_plugin(config)

    @staticmethod
    def __sleep_range(value):
        try:
            minimum, maximum = map(int, re.split("[,，]", str(value)))
            if 0 <= minimum <= maximum <= 3600:
                return minimum, maximum
        except (ValueError, TypeError):
            pass
        logger.warn("处理间隔格式不正确，使用默认值 3,10（允许 0 至 3600 秒）")
        return 3, 10

    @staticmethod
    def __non_negative_int(value, default: int = 0) -> int:
        raw = str(value if value is not None else "").strip()
        if not raw:
            return default
        try:
            parsed = int(raw)
            if parsed >= 0:
                return parsed
        except (ValueError, TypeError):
            pass
        logger.warn(f"整数配置值无效（{raw}），使用默认值 {default}")
        return default

    def __configure_plugin(self, config):
        self.subscribechain = SubscribeChain()
        self.mediachain = MediaChain()

        config = config or {}
        self._enabled = config.get("enabled", False)
        self._wash_days = {key: wash_days(config.get(key), default) for key, default in WASH_DAYS.items()}
        self._subscription_days = {key: wash_days(config.get(key), default) for key, default in SUBSCRIPTION_DAYS.items()}
        self._proxy = config.get("proxy", False)
        self._onlyonce = config.get("onlyonce", False)
        self._is_seasons_all = config.get("is_seasons_all", True)
        self._is_only_movies = config.get("is_only_movies", False)

        self._migrate_from_url = config.get("migrate_from_url", "")
        self._migrate_api_token = config.get("migrate_api_token", "")
        self._migrate_once = config.get("migrate_once", False)

        self._cron = (
            config.get("cron", "").strip()
            if config.get("cron", "").strip()
            else ""
        )

        self._release_year = (
            int(str(config.get("release_year") or "").strip())
            if str(config.get("release_year") or "").strip()
            else 0
        )
        self._movie_recent_years = self.__non_negative_int(config.get("movie_recent_years"), 0)
        self._movie_skip_future = bool(config.get("movie_skip_future", False))
        self._require_tmdb = bool(config.get("require_tmdb", False))

        self._vote = (
            float(str(config.get("vote", "")).strip())
            if str(config.get("vote", "")).strip()
            else 0.0
        )

        self._min_sleep_time, self._max_sleep_time = self.__sleep_range(config.get("sleep_time", "3,10"))

        rss_addrs = config.get("rss_addrs")
        if rss_addrs and isinstance(rss_addrs, str):
            self._rss_addrs = rss_addrs.split("\n")
        else:
            self._rss_addrs = []

        self._ranks = config.get("ranks", [])
        self._clear = config.get("clear", False)
        self._clear_unrecognized = config.get("clear_unrecognized", False)
        self._history_type = config.get(
            "history_type", HistoryDataType.LATEST.value
        )
        self._is_exit_ip_rate_limit = config.get(
            "is_exit_ip_rate_limit", False
        )
        self._seed_library_baseline = config.get("seed_library_baseline", True)
        self._smart_pool_routing = config.get("smart_pool_routing", True)
        self._same_group_affinity = config.get("same_group_affinity", True)
        self._guard_tv_remake_mismatch = bool(config.get("guard_tv_remake_mismatch", True))
        self._manage_unowned_wash = config.get("manage_unowned_wash", True)
        self._strm_roots = str(config.get("strm_roots") or "").strip()
        self._main_tv_save_path = str(config.get("main_tv_save_path") or "").strip()
        self._updating_tv_save_path = str(config.get("updating_tv_save_path") or "").strip()

        # V3：先幂等迁移历史主身份，再启动任何定时/一次性任务。
        self.__migrate_history()

        # 启动服务
        if self._enabled or self._onlyonce:
            save_config = self._onlyonce or self._clear or self._clear_unrecognized
            if self._onlyonce:
                self._scheduler = BackgroundScheduler(timezone=settings.TZ)
                logger.info("豆瓣榜单Plus服务启动，立即运行一次")
                self._scheduler.add_job(
                    func=self.__start_task,
                    trigger="date",
                    run_date=datetime.datetime.now(
                        tz=pytz.timezone(settings.TZ)
                    )
                    + datetime.timedelta(seconds=3),
                )

                if self._scheduler.get_jobs():
                    # 启动服务
                    self._scheduler.print_jobs()
                    self._scheduler.start()

            if self._onlyonce or self._clear:
                # 记录缓存清理标志
                self._clearflag = self._clear
                # 关闭清理缓存
                self._clear = False

            if self._onlyonce or self._clear_unrecognized:
                # 记录未识别缓存清理标志
                self._clearflag_unrecognized = self._clear_unrecognized
                # 关闭未识别清理缓存
                self._clear_unrecognized = False

            if save_config:
                # 关闭一次性开关
                self._onlyonce = False
                # 保存配置
                self.__update_config()

    @classmethod
    def __history_identity(cls, record):
        """Read complete primary pairs; an RSS subject ID is not a recognized identity."""
        nested = record.get("identity")
        nested = nested if isinstance(nested, dict) else {}
        for container in (nested, record):
            source, media_id = resolve_media_identity(
                media_source=container.get("media_source"), media_id=container.get("media_id"))
            if source and media_id:
                return source, media_id, True
        legacy_id = cls.__positive_id(str(nested.get("tmdbid") or record.get("tmdbid") or "").strip())
        if legacy_id:
            return MediaSource.TMDB, legacy_id, False
        return None, None, False

    def __migrate_history(self):
        """Migrate legacy history identities to source-aware pairs before scheduled work."""
        history = self.get_data("history")
        if not isinstance(history, list) or not history:
            return
        backup_key = "history_legacy_backup"
        if self.get_data(backup_key) is None:
            # Save rollback proof before replacing any record reference.
            self.save_data(backup_key, deepcopy(history))
        migrated = deepcopy(history)
        stats = {"migrated": 0, "preserved": 0, "skipped_invalid": 0}
        for record in migrated:
            if not isinstance(record, dict):
                stats["preserved"] += 1
                continue
            identity = record.get("identity")
            identity = deepcopy(identity) if isinstance(identity, dict) else {}
            source, media_id, existing_valid = self.__history_identity(record)
            if not source or not media_id:
                # Keep unidentifiable legacy rows untouched; explicit marker only when
                # the row already claimed a (now invalid) unified identity.
                if identity or "media_source" in record or "media_id" in record:
                    record["identity_migration"] = "skipped-invalid-identity"
                    stats["skipped_invalid"] += 1
                else:
                    stats["preserved"] += 1
                continue
            media_type = identity.get("type") or record.get("type") or MediaType.UNKNOWN.value
            if existing_valid:
                # Existing valid pair wins; never overwrite it from legacy fields.
                legacy_tmdb = self.__positive_id(identity.get("tmdbid") or record.get("tmdbid"))
                conflict = bool(legacy_tmdb and (source != MediaSource.TMDB or legacy_tmdb != media_id))
            else:
                conflict = False
            identity.update(type=media_type, media_source=source.value, media_id=str(media_id))
            record["identity"] = identity
            record["media_source"] = source.value
            record["media_id"] = str(media_id)
            if conflict:
                record["identity_migration"] = "kept-existing-conflict"
            else:
                record.pop("identity_migration", None)
            stats["migrated"] += 1
        # Rebuild target index from the migrated records so known successes stay known.
        targets = set()
        subscribed = set()
        media_exists = set()
        for record in migrated:
            if not isinstance(record, dict):
                continue
            results = record.get("season_results")
            results = results.values() if isinstance(results, dict) else ()
            for result in results:
                if not isinstance(result, dict):
                    continue
                target = self.__target_key(record, result.get("season"))
                status_val = result.get("status")
                if target and status_val in self._successful_statuses:
                    targets.add(target)
                    if status_val == Status.MEDIA_EXISTS.value:
                        media_exists.add(target)
                    else:
                        subscribed.add(target)
            if not record.get("season_results") and record.get("type") == MediaType.MOVIE.value \
                    and record.get("status") in self._successful_statuses:
                target = self.__target_key(record, None)
                if target:
                    targets.add(target)
                    if record.get("status") == Status.MEDIA_EXISTS.value:
                        media_exists.add(target)
                    else:
                        subscribed.add(target)
        self._successful_targets = targets
        self._subscribed_targets = subscribed
        self._media_exists_targets = media_exists
        if migrated != history:
            # Persist migrated rows only after the backup has been written.
            self.save_data("history", migrated)
        self.save_data("history_migration", {
            "version": self.plugin_version,
            "backup_key": backup_key,
            **stats,
        })

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    @staticmethod
    def get_render_mode():
        # A source-only checkout can still display the first page in MP.
        if (Path(__file__).parent / "dist/assets/remoteEntry.js").is_file():
            return "vue", "dist/assets"
        return "vuetify", None

    def get_api(self) -> List[Dict[str, Any]]:
        """
        获取插件API
        [{
            "path": "/xx",
            "endpoint": self.xxx,
            "methods": ["GET", "POST"],
            "summary": "API说明"
        }]
        """
        return [
            {
                "path": "/history-page",
                "endpoint": self.get_history_page,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "按日期和页码查询榜单历史",
                "response_model": Response[Dict[str, Any]],
            },
            {
                "path": "/delete_history",
                "endpoint": self.delete_history,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "删除豆瓣榜单Plus历史记录",
                "response_model": Response,
            },
            {
                "path": "/retry_history",
                "endpoint": self.retry_history,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "重新处理失败的榜单条目",
                "response_model": Response,
            },
            {
                "path": "/migrate-history",
                "endpoint": self.get_migrate_history,
                "methods": ["GET"],
                "auth": "apikey",
                "summary": "获取豆瓣榜单Plus历史记录",
                "response_model": Response[List[Dict[str, Any]]],
            },
            {
                "path": "/migrate-config",
                "endpoint": self.get_migrate_config,
                "methods": ["GET"],
                "auth": "apikey",
                "summary": "获取豆瓣榜单Plus配置",
                "response_model": Response[Dict[str, Any]],
            },
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        if not self._enabled:
            return []
        return [
            {
                "id": self._plugin_id,
                "name": "豆瓣榜单Plus订阅",
                "trigger": CronTrigger.from_crontab(self._cron or "0 8 * * *"),
                "func": self.__start_task,
                "kwargs": {},
            },
            {
                "id": f"{self._plugin_id}.wash",
                "name": "豆瓣订阅洗版巡检",
                "trigger": "interval",
                "func": self.check_wash_deadlines,
                "kwargs": {"hours": 6},
            },
        ]

    @property
    def _subscription_owner(self):
        if self._plugin_id == "DoubanRankPlusOptimized":
            return self.plugin_name
        return f"{self.plugin_name} ({self._plugin_id})"

    @property
    def _subscription_owners(self) -> Tuple[str, ...]:
        names = (self.plugin_name, *self.legacy_plugin_names)
        if self._plugin_id == "DoubanRankPlusOptimized":
            return names
        return tuple(f"{name} ({self._plugin_id})" for name in names)

    def _owns_subscription(self, subscribe) -> bool:
        if not subscribe:
            return False
        if getattr(subscribe, "username", None) in self._subscription_owners:
            return True
        return (
            self._manage_unowned_wash
            and self._plugin_id == "DoubanRankPlusOptimized"
            and is_unowned_wash_subscription(subscribe)
        )

    def _check_completion(self, subscribe, media, now):
        library = MediaServerChain()
        today = now.date()
        if ready_to_finish(subscribe, media, library, self.mediachain, today):
            return True
        if (subscribe.type == MediaType.MOVIE.value
                and library_missing(subscribe, media, library, self.mediachain) == set()):
            _, refreshed = self._recognize_subscription(subscribe, refresh=True)
            if refreshed is not None:
                return ready_to_finish(subscribe, refreshed, library, self.mediachain, today)
        return False

    def _recognize_subscription(self, subscribe, refresh=False):
        mtype = MediaType(subscribe.type)
        meta = MetaInfo(subscribe.name, mtype=mtype)
        meta.year = subscribe.year
        meta.begin_season = subscribe.season
        source, media_id = resolve_media_identity(
            media_source=subscribe.media_source, media_id=subscribe.media_id,
        )
        cache_key = (
            (source.value, media_id, mtype.value, subscribe.season, getattr(subscribe, "episode_group", None))
            if source and media_id else None
        )
        now_mono = time.monotonic()
        if cache_key and not refresh:
            with self._media_cache_lock:
                for expired_key in [k for k, (exp, _) in self._media_cache.items() if exp <= now_mono]:
                    self._media_cache.pop(expired_key, None)
                cached = self._media_cache.get(cache_key)
                if cached is not None:
                    self._media_cache.move_to_end(cache_key)
                    return meta, cached[1]
        media = self.mediachain.recognize_media(
            meta=meta, mtype=mtype, media_source=subscribe.media_source,
            media_id=subscribe.media_id, cache=not refresh,
        )
        if cache_key and media is not None and resolve_media_identity(media=media) == (source, media_id):
            with self._media_cache_lock:
                self._media_cache[cache_key] = (now_mono + self.media_cache_ttl, media)
                self._media_cache.move_to_end(cache_key)
                while len(self._media_cache) > self.media_cache_maxsize:
                    self._media_cache.popitem(last=False)
        return meta, media

    @staticmethod
    def _apply_subscription_classification(media, subscribe):
        if media is None or subscribe is None:
            return media
        try:
            from app.chain.subscribe.metadata import apply_subscription_classification

            return apply_subscription_classification(media, subscribe)
        except Exception:
            return media

    @staticmethod
    def _load_default_filter_groups(mtype: MediaType) -> Optional[List[str]]:
        try:
            from app.application.configuration import get_configured_system_config
            from app.schemas.types import SystemConfigKey

            key = (
                getattr(SystemConfigKey, "DefaultMovieSubscribeConfig", None)
                if mtype == MediaType.MOVIE
                else getattr(SystemConfigKey, "DefaultTvSubscribeConfig", None)
            )
            if key is None:
                return None
            cfg = get_configured_system_config().get(key)
            if isinstance(cfg, dict) and cfg.get("filter_groups"):
                return [str(g) for g in cfg["filter_groups"] if g]
        except Exception:
            pass
        return None

    @eventmanager.register(ChainEventType.ResourceSelection)
    def on_resource_selection(self, event):
        data = getattr(event, "event_data", None)
        if (
            not self._enabled
            or self._event.is_set()
            or not data
            or self._plugin_id != "DoubanRankPlusOptimized"
        ):
            return
        contexts = (
            getattr(data, "updated_contexts", None)
            if getattr(data, "updated", False)
            else getattr(data, "contexts", None)
        )
        if not isinstance(contexts, list) or not contexts:
            return

        # Stage 1: Anti-mismatch guard against old/remake TV & Movie shows on automatic subscription/RSS flows only.
        origin = str(getattr(data, "origin", None) or "").strip()
        is_auto_origin = (
            not origin
            or origin.startswith("Subscribe")
            or origin.casefold() in ("automatic", "rss", "auto")
        )
        if self._guard_tv_remake_mismatch and is_auto_origin:
            try:
                recognizer = getattr(getattr(self, "mediachain", None), "recognize_media", None)
                with self._remake_probe_lock:
                    kept, rejected = filter_mismatched_candidates(
                        contexts,
                        recognizer=recognizer,
                        probe_cache=self._remake_probe_cache,
                        now_mono=time.monotonic(),
                    )
                if rejected:
                    data.updated = True
                    data.updated_contexts = kept
                    data.source = self._plugin_id
                    for ctx, reason in rejected:
                        media = getattr(ctx, "media_info", None)
                        torrent = getattr(ctx, "torrent_info", None)
                        label = "老片/异作" if getattr(media, "type", None) == MediaType.MOVIE else "老剧/异作"
                        logger.warning(
                            f"豆瓣防错配护栏拦截{label}种子：{getattr(media, 'title', '')} ({getattr(media, 'year', '')}) "
                            f"<- [{getattr(torrent, 'site_name', '')}] {getattr(torrent, 'title', '')}｜原因：{reason}"
                        )
                    contexts = kept
            except Exception as error:
                logger.warning(f"豆瓣防错配护栏执行异常，已保守放行（{type(error).__name__}: {error}）")

        # Stage 2: Same-tier release-group affinity for airing TV seasons.
        if not self._same_group_affinity or len(contexts) <= 1:
            return
        try:
            first_ctx = contexts[0]
            media = getattr(first_ctx, "media_info", None)
            meta = getattr(first_ctx, "meta_info", None)
            if not media or not meta or getattr(media, "type", None) != MediaType.TV:
                return
            season = getattr(meta, "begin_season", None)
            if season is None:
                return
            source, media_id = resolve_media_identity(media=media)
            if not source or not media_id:
                return
            preferred = preferred_season_group(source.value, str(media_id), season)
            if not preferred:
                return
            updated = apply_same_group_affinity(contexts, preferred)
            if updated:
                data.updated = True
                data.updated_contexts = updated
                data.source = self._plugin_id
                logger.info(
                    f"豆瓣同档制作组亲和生效：{getattr(media, 'title', media_id)} S{int(season):02d} "
                    f"优先制作组 {preferred}（{len(contexts)} -> {len(updated)}）"
                )
        except Exception as error:
            logger.debug(f"豆瓣同档制作组亲和筛选跳过（{type(error).__name__}）")

    @eventmanager.register(ChainEventType.SubscribeCompletionCheck)
    def check_subscription_completion(self, event):
        data = event.event_data
        if (not self._enabled or not data or not data.subscribe or data.cancel
                or not self._owns_subscription(data.subscribe)):
            return
        data.cancel = True
        data.source = self._plugin_id
        data.reason = "尚未确认完结并完整入库"
        if self._event.is_set():
            return
        try:
            current = self.subscribechain.subscription_repository.get(data.subscribe.id)
            if (not current or not self._owns_subscription(current) or current.state not in ("N", "R")
                    or any(getattr(current, field) != getattr(data.subscribe, field) for field in
                           ("date", "type", "media_source", "media_id", "season", "start_episode", "total_episode",
                            "episode_group", "best_version", "best_version_full"))):
                data.reason = "订阅已变更或暂停，等待下次检查"
                return
            media = data.mediainfo
            if not isinstance(media, MediaInfo):
                _, media = self._recognize_subscription(current)
            if self._check_completion(current, media, current_local_now()):
                data.cancel = False
        except Exception as error:
            logger.warning(f"订阅 {data.subscribe.id} 的完成核验失败（{type(error).__name__}）")

    def check_wash_deadlines(self):
        if not self._enabled or not self._task_lock.acquire(blocking=False):
            return
        try:
            subscription_ids = set()
            sort_spec = {"field": "id", "direction": "asc"}
            multi_page = False
            if self._manage_unowned_wash and self._plugin_id == "DoubanRankPlusOptimized":
                page_number = 1
                while not self._event.is_set():
                    page = list_subscriptions({"states": ("N", "R", "P")},
                                              {"page": page_number, "count": 100, "sort": sort_spec})
                    for row in page.items:
                        if is_unowned_wash_subscription(row):
                            subscription_ids.add(row.id)
                    if not page.has_next:
                        break
                    multi_page = True
                    page_number += 1
            page_number = 1
            while not self._event.is_set():
                page = list_subscriptions({"usernames": self._subscription_owners},
                                          {"page": page_number, "count": 100, "sort": sort_spec})
                subscription_ids.update(row.id for row in page.items)
                if not page.has_next:
                    break
                multi_page = True
                page_number += 1
            if self._event.is_set():
                return

            strm_roots = parse_strm_roots(self._strm_roots, allow_default=bool(self._enabled))
            work_index = (
                build_strm_work_index(strm_roots, self._event)
                if self._seed_library_baseline and strm_roots
                else {}
            )
            anchors = self.get_data("wash_ready_since") or {}
            next_anchors = {}
            for key, record in anchors.items():
                try:
                    sub_id = int(key)
                except (TypeError, ValueError):
                    continue
                if sub_id in subscription_ids:
                    next_anchors[key] = record
                elif multi_page:
                    still = self.subscribechain.subscription_repository.get(sub_id)
                    if still is not None and self._owns_subscription(still):
                        next_anchors[key] = record
            expirations = self.get_data("subscription_expirations") or {}
            for key, record in expirations.items():
                if record["status"] == "pending" and int(key) not in subscription_ids:
                    record["status"] = "removed"
                    self.save_data("subscription_expirations", expirations)
            for subscription_id in sorted(subscription_ids):
                if self._event.is_set():
                    return
                key = str(subscription_id)
                try:
                    subscribe = self.subscribechain.subscription_repository.get(subscription_id)
                    if (subscribe is None or not self._owns_subscription(subscribe)
                            or subscribe.state not in ("N", "R", "P")
                            or subscribe.type not in (MediaType.MOVIE.value, MediaType.TV.value)):
                        continue
                    is_wash = bool(subscribe.best_version)
                    mode = ("movie_wash_days" if subscribe.type == MediaType.MOVIE.value else
                            "full_wash_days" if (not is_wash or subscribe.best_version_full) else "episode_wash_days")
                    scope = [subscribe.date, subscribe.media_source, subscribe.media_id, subscribe.type,
                             subscribe.season, subscribe.total_episode, mode]
                    record = next_anchors.get(key) if is_wash else next_anchors.pop(key, None)
                    if record and record["scope"][:5] != scope[:5]:
                        next_anchors.pop(key, None)
                        record = None
                    now = current_local_now()
                    meta, media = self._recognize_subscription(subscribe)
                    media = self._apply_subscription_classification(media, subscribe)
                    library = MediaServerChain()
                    today = now.date()
                    missing = library_missing(subscribe, media, library, self.mediachain)
                    if is_wash and self._seed_library_baseline and media is not None and missing is not None:
                        sub_groups = getattr(subscribe, "filter_groups", None)
                        baseline = infer_library_baseline(
                            self.subscribechain,
                            media,
                            season=subscribe.season,
                            total_episode=subscribe.total_episode,
                            strm_roots=strm_roots,
                            rule_groups=list(sub_groups) if sub_groups else None,
                            work_index=work_index,
                        )
                        if baseline and backfill_subscription_baseline(
                            self.subscribechain,
                            subscribe,
                            baseline,
                            self._subscription_owner,
                            missing=missing,
                        ):
                            refreshed_sub = self.subscribechain.subscription_repository.get(subscription_id)
                            if refreshed_sub is not None:
                                subscribe = refreshed_sub
                    natural_completion = self.subscribechain.is_best_version_complete(subscribe) if is_wash else True
                    finished = missing == set() and release_finished(subscribe, media, self.mediachain, today)
                    if not finished and missing == set() and subscribe.type == MediaType.MOVIE.value:
                        meta, refreshed = self._recognize_subscription(subscribe, refresh=True)
                        if refreshed is not None:
                            media = self._apply_subscription_classification(refreshed, subscribe)
                            missing = library_missing(subscribe, media, library, self.mediachain)
                            finished = missing == set() and release_finished(subscribe, media, self.mediachain, today)
                    if not finished:
                        days = self._subscription_days[mode.replace("_wash_", "_subscription_")]
                        is_unowned = not str(getattr(subscribe, "username", None) or "").strip()
                        last_activity = subscribe.last_update if (not is_wash or is_unowned) else None
                        if not record and subscribe.date and wash_due(subscribe.date, last_activity, days, now):
                            if self.subscribechain.subscription_repository.get(subscription_id) != subscribe or self._event.is_set():
                                continue
                            expirations[key] = {
                                "scope": scope, "title": subscribe.name, "days": days,
                                "time": now.isoformat(), "status": "pending",
                            }
                            self.save_data("subscription_expirations", expirations)
                            with self.subscribechain.sync_subscription_delete_scope() as command:
                                removed = command.execute(subscription_id,
                                                          deletion_actor(subscribe, self._subscription_owner))
                            if removed:
                                expirations[key]["status"] = "removed"
                                self.save_data("subscription_expirations", expirations)
                                logger.info(f"豆瓣订阅 {subscription_id} 订阅到期，已移除活动订阅")
                        elif missing != set() and is_wash:
                            recover_failed_downloads(self.subscribechain, subscribe, media, self.mediachain, missing)
                        continue
                    if not is_wash:
                        if subscribe.state == "P":
                            continue
                        current = self.subscribechain.subscription_repository.get(subscribe.id)
                        if current != subscribe or self._event.is_set():
                            continue
                        self.subscribechain._SubscribeChain__finish_subscribe(current, media, meta)
                        if self.subscribechain.subscription_repository.get(subscribe.id) is None:
                            logger.info(f"豆瓣订阅 {subscribe.id} 已确认完结并完整入库，完成历史普通订阅")
                        continue
                    record = anchors.get(key)
                    if not record or record["scope"] != scope:
                        record = {"scope": scope, "since": now.isoformat()}
                    next_anchors[key] = record
                    if subscribe.state == "P":
                        continue
                    if not natural_completion and not wash_due(
                        record["since"], subscribe.last_update, self._wash_days[mode], now
                    ):
                        continue
                    current = self.subscribechain.subscription_repository.get(subscribe.id)
                    if current != subscribe or self._event.is_set():
                        continue
                    # Let MP keep the history, event and notification transaction.
                    self.subscribechain._SubscribeChain__finish_subscribe(current, media, meta)
                    if self.subscribechain.subscription_repository.get(subscribe.id) is None:
                        next_anchors.pop(key, None)
                        reason = "已达最高优先级" if natural_completion else "洗版时限已到"
                        logger.info(f"豆瓣订阅 {subscribe.id} {reason}，已确认完结并完整入库")
                except Exception as error:
                    logger.warning(f"豆瓣订阅 {subscription_id} 时限巡检失败（{type(error).__name__}），等待下次巡检")
            if next_anchors != anchors and not self._event.is_set():
                self.save_data("wash_ready_since", next_anchors)
        finally:
            self._task_lock.release()

    def get_form(self) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        return (
            [
                {
                    "component": "VForm",
                    "content": [
                        *({
                            "component": "VRow",
                            "content": [
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12, "md": 4},
                                    "content": [{
                                        "component": "VTextField",
                                        "props": {"model": key, "label": label, "type": "number", "min": 0,
                                                  "suffix": "天", "hint": hint},
                                    }],
                                } for key, label in zip(defaults, labels)
                            ],
                        } for defaults, labels, hint in (
                            (SUBSCRIPTION_DAYS, ("电影订阅时限", "全集订阅时限", "分集订阅时限"),
                             "创建后起算，未达成时到期移除活动订阅，0 为不限"),
                            (WASH_DAYS, ("电影洗版时限", "全集洗版时限", "分集洗版时限"),
                             "确认完结且完整入库后起算，0 为不限"),
                        )),
                        {
                            "component": "VRow",
                            "content": [
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "enabled",
                                                "label": "启用插件",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "onlyonce",
                                                "label": "立即运行一次",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "proxy",
                                                "label": "使用代理服务器",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "is_seasons_all",
                                                "label": "订阅剧集全季度",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "is_only_movies",
                                                "label": "只订阅电影",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "is_exit_ip_rate_limit",
                                                "label": "豆瓣限制时结束",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "clear",
                                                "label": "清理历史记录",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "clear_unrecognized",
                                                "label": "清理未识别历史",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "seed_library_baseline",
                                                "label": "库内质量基线回填",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "smart_pool_routing",
                                                "label": "追更/完结双池路由",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "same_group_affinity",
                                                "label": "同档制作组亲和",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "guard_tv_remake_mismatch",
                                                "label": "同名老片/老剧防错配护栏",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "manage_unowned_wash",
                                                "label": "纳管无署名洗版订阅",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "movie_skip_future",
                                                "label": "屏蔽未来年份电影",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 6, "md": 4},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "require_tmdb",
                                                "label": "仅允许 TMDB 建订",
                                            },
                                        }
                                    ],
                                },
                            ],
                        },
                        {
                            "component": "VRow",
                            "content": [
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12, "md": 4},
                                    "content": [
                                        {
                                            "component": "VTextField",
                                            "props": {
                                                "model": "strm_roots",
                                                "label": "STRM 媒体库根目录（留空自动）",
                                                "placeholder": "/vol2/1000/strm/115/media",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12, "md": 4},
                                    "content": [
                                        {
                                            "component": "VTextField",
                                            "props": {
                                                "model": "main_tv_save_path",
                                                "label": "电视剧完结主库下载路径（留空自动）",
                                                "placeholder": "留空按目录配置自动匹配",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12, "md": 4},
                                    "content": [
                                        {
                                            "component": "VTextField",
                                            "props": {
                                                "model": "updating_tv_save_path",
                                                "label": "电视剧连载追更下载路径（留空自动）",
                                                "placeholder": "留空按目录配置自动匹配",
                                            },
                                        }
                                    ],
                                },
                            ],
                        },
                        {
                            "component": "VRow",
                            "content": [
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12, "md": 6},
                                    "content": [
                                        {
                                            "component": "VTextField",
                                            "props": {
                                                "model": "cron",
                                                "label": "执行周期",
                                                "placeholder": "5位cron表达式，留空自动",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12, "md": 6},
                                    "content": [
                                        {
                                            "component": "VTextField",
                                            "props": {
                                                "model": "sleep_time",
                                                "label": "条目处理间隔（秒）",
                                                "placeholder": "默认 3,10；每处理一条后随机等待，可填 0,0；范围 0–3600。",
                                            },
                                        }
                                    ],
                                },
                            ],
                        },
                        {
                            "component": "VRow",
                            "content": [
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12, "md": 4},
                                    "content": [
                                        {
                                            "component": "VTextField",
                                            "props": {
                                                "model": "vote",
                                                "label": "MP 识别评分下限",
                                                "placeholder": "0–10，留空不限；不保证是豆瓣评分",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12, "md": 4},
                                    "content": [
                                        {
                                            "component": "VTextField",
                                            "props": {
                                                "model": "release_year",
                                                "label": "全局上映年份下限",
                                                "placeholder": "影剧共用；年份大于等于该值才订阅",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12, "md": 4},
                                    "content": [
                                        {
                                            "component": "VTextField",
                                            "props": {
                                                "model": "movie_recent_years",
                                                "label": "电影滚动年份窗口（年）",
                                                "placeholder": "仅限电影：0/留空不限；1=近1年(去年至今)",
                                            },
                                        }
                                    ],
                                },
                            ],
                        },
                        {
                            "component": "VRow",
                            "props": {"cols": 12, "md": 6},
                            "content": [
                                {
                                    "component": "VCol",
                                    "content": [
                                        {
                                            "component": "VSelect",
                                            "props": {
                                                "model": "history_type",
                                                "label": "数据面板历史显示",
                                                "items": [
                                                    {
                                                        "title": "最新历史",
                                                        "value": f"{HistoryDataType.LATEST.value}",
                                                    },
                                                    {
                                                        "title": f"{HistoryDataType.RECOGNIZED.value}",
                                                        "value": f"{HistoryDataType.RECOGNIZED.value}",
                                                    },
                                                    {
                                                        "title": f"{HistoryDataType.UNRECOGNIZED.value}",
                                                        "value": f"{HistoryDataType.UNRECOGNIZED.value}",
                                                    },
                                                    {
                                                        "title": f"{HistoryDataType.ALL.value}",
                                                        "value": f"{HistoryDataType.ALL.value}",
                                                    },
                                                ],
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12, "md": 6},
                                    "content": [
                                        {
                                            "component": "VSelect",
                                            "props": {
                                                "chips": True,
                                                "multiple": True,
                                                "model": "ranks",
                                                "label": "热门榜单",
                                                "items": [
                                                    {
                                                        "title": "电影北美票房榜",
                                                        "value": "movie-ustop",
                                                    },
                                                    {
                                                        "title": "一周口碑电影榜",
                                                        "value": "movie-weekly",
                                                    },
                                                    {
                                                        "title": "实时热门电影",
                                                        "value": "movie-real-time",
                                                    },
                                                    {
                                                        "title": "热门综艺",
                                                        "value": "show-domestic",
                                                    },
                                                    {
                                                        "title": "热门电影",
                                                        "value": "movie-hot-gaia",
                                                    },
                                                    {
                                                        "title": "热门电视剧",
                                                        "value": "tv-hot",
                                                    },
                                                    {
                                                        "title": "电影TOP10",
                                                        "value": "movie-top250",
                                                    },
                                                    {
                                                        "title": "电影TOP250",
                                                        "value": "movie-top250-full",
                                                    },
                                                ],
                                            },
                                        }
                                    ],
                                },
                            ],
                        },
                        {
                            "component": "VRow",
                            "content": [
                                {
                                    "component": "VCol",
                                    "content": [
                                        {
                                            "component": "VTextarea",
                                            "props": {
                                                "model": "rss_addrs",
                                                "label": "自定义榜单地址",
                                                "placeholder": "",
                                            },
                                        },
                                        {
                                            "component": "VAlert",
                                            "props": {
                                                "type": "info",
                                                "variant": "tonal",
                                            },
                                            "content": [
                                                {
                                                    "component": "p",
                                                    "text": "电影和电视剧均创建洗版订阅，电视剧使用分集洗版。已成功处理的记录不会重复创建；失败项最多自动重试三次，分别在15分钟、1小时、6小时后的任务运行中处理，也可在历史卡片中重新处理。",
                                                },
                                                {
                                                    "component": "p",
                                                    "text": "评分采用 MP 识别结果，不保证来自豆瓣。洗版质量、分辨率和优先级由 MP 规则决定：订阅继承的默认过滤规则组优先，未设置时使用 MP 洗版规则组。本插件不单独指定 4K 等质量目标。",
                                                },
                                                {
                                                    "component": "p",
                                                    "text": "全部季度只处理 MP 元数据中实际存在的正式季；集数未提供的季度稍后重试。关闭全部季度时按标题中的明确季号处理，未指定则为第 1 季；特别篇需明确第 0 季。数字结尾片名不会被强制改成季号。RSS 类型、年份或季度与识别结果冲突时暂缓订阅，请在历史卡片查看原因。",
                                                },
                                                {
                                                    "component": "p",
                                                    "text": "每行一个地址。地址后可选加分号 `;`，第一个分号后是自定义地址的下载路径，用#按类型分割下载路径/电影#/电视剧#/动漫；第二个分号后以@开头并以@结尾，则按类型订阅，只订阅电影：@movies@，只订阅电视剧： @tv@。如果你只需要类型则以两个分号+@作为类型选择.。注意电影英文后面是带s的，tv没有s",
                                                },
                                                {
                                                    "component": "p",
                                                    "text": "https://rsshub.app/douban/movie/ustop",
                                                },
                                                {
                                                    "component": "p",
                                                    "text": "https://rsshub.app/douban/movie/ustop;/download_to_path",
                                                },
                                                {
                                                    "component": "p",
                                                    "text": "https://rsshub.app/douban/doulist/44852852;/download_to_movies#/download_to_tv#/download_to_anime",
                                                },
                                                {
                                                    "component": "p",
                                                    "text": "示例格式: URL@@TYPE",
                                                },
                                                {
                                                    "component": "p",
                                                    "text": "https://rsshub.app/douban/list/tv_real_time_hotest@@TV",
                                                },
                                                {
                                                    "component": "p",
                                                    "text": "https://rsshub.app/douban/movie/ustop@@Movie",
                                                },{
                                                    "component": "p",
                                                    "text": "http://192.168.50.6:1200/douban/list/ECFA5DI7Q/@@TV",
                                                },
                                            ],
                                        },
                                        {
                                            "component": "VAlert",
                                            "props": {
                                                "type": "info",
                                                "variant": "tonal",
                                            },
                                            "content": [
                                                {
                                                    "component": "span",
                                                    "text": "每行一个RSS地址，格式：URL@@TYPE（可选 TV 或 Movie）。类型用于辅助识别和校验；标题中的明确季号由 MP 解析。",
                                                },
                                            ],
                                        },
                                    ],
                                }
                            ],
                        },
                        {
                            "component": "VRow",
                            "content": [
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12},
                                    "content": [
                                        {
                                            "component": "VAlert",
                                            "props": {
                                                "type": "info",
                                                "variant": "tonal",
                                            },
                                            "content": [
                                                {
                                                    "component": "span",
                                                    "text": f"{self._msg_install}",
                                                }
                                            ],
                                        },
                                        {
                                            "component": "VAlert",
                                            "props": {
                                                "type": "info",
                                                "variant": "tonal",
                                            },
                                            "content": [
                                                {
                                                    "component": "span",
                                                    "text": f"下面配置仅在需要迁移插件的历史记录和配置时，在新MP中填写，开启运行一次选项并立即运行一次。原MP不需要填写下面的配置或开启选项，{self._msg_migrate_install}",
                                                }
                                            ],
                                        },
                                    ],
                                },
                            ],
                        },
                        {
                            "component": "VRow",
                            "content": [
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12},
                                    "content": [
                                        {
                                            "component": "VSwitch",
                                            "props": {
                                                "model": "migrate_once",
                                                "label": "迁移配置和历史一次",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12, "md": 6},
                                    "content": [
                                        {
                                            "component": "VTextField",
                                            "props": {
                                                "model": "migrate_from_url",
                                                "label": "原MP地址: 例如 http://mp.com:3001",
                                            },
                                        }
                                    ],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12, "md": 6},
                                    "content": [
                                        {
                                            "component": "VTextField",
                                            "props": {
                                                "model": "migrate_api_token",
                                                "label": "原MP API Token",
                                            },
                                        }
                                    ],
                                },
                            ],
                        },
                    ],
                }
            ],
            {
                "enabled": False,
                **SUBSCRIPTION_DAYS,
                **WASH_DAYS,
                "cron": "",
                "proxy": False,
                "onlyonce": False,
                "vote": 0.0,
                "ranks": [],
                "rss_addrs": [],
                "clear": False,
                "clear_unrecognized": False,
                "release_year": "0",
                "movie_recent_years": "0",
                "movie_skip_future": False,
                "require_tmdb": False,
                "sleep_time": "3,10",
                "is_seasons_all": True,
                "is_only_movies": False,
                "history_type": HistoryDataType.LATEST.value,
                "is_exit_ip_rate_limit": False,
                "seed_library_baseline": True,
                "smart_pool_routing": True,
                "same_group_affinity": True,
                "guard_tv_remake_mismatch": True,
                "manage_unowned_wash": True,
                "strm_roots": "",
                "main_tv_save_path": "",
                "updating_tv_save_path": "",
                "migrate_from_url": "",
                "migrate_api_token": "",
                "migrate_once": False,
            },
        )

    @staticmethod
    def __get_svg_content(color: str, ds: List[str]):
        def __get_path_content(fill: str, d: str) -> dict[str, Any]:
            return {
                "component": "path",
                "props": {"fill": fill, "d": d},
            }

        path_content = [__get_path_content(color, d) for d in ds]
        component = {
            "component": "svg",
            "props": {
                "class": "icon",
                "viewBox": "0 0 1024 1024",
                "width": "40",
                "height": "40",
            },
            "content": path_content,
        }
        return component

    @classmethod
    def __get_icon_content(cls):
        color = "#8a8a8a"
        icon_content = {
            Icons.RECOGNIZED: cls.__get_svg_content(
                color,
                [
                    "M512 417.792c-53.248 0-94.208 40.96-94.208 94.208 0 53.248 40.96 94.208 94.208 94.208 53.248 0 94.208-40.96 94.208-94.208 0-53.248-40.96-94.208-94.208-94.208z",
                    "M512 229.376C245.76 229.376 36.864 475.136 28.672 487.424c-12.288 16.384-12.288 36.864 0 53.248 8.192 12.288 217.088 258.048 483.328 258.048 266.24 0 475.136-245.76 483.328-258.048 12.288-16.384 12.288-36.864 0-53.248-8.192-12.288-217.088-258.048-483.328-258.048z m0 479.232c-106.496 0-196.608-90.112-196.608-196.608 0-110.592 90.112-196.608 196.608-196.608 110.592 0 196.608 90.112 196.608 196.608 0 110.592-86.016 196.608-196.608 196.608zM61.44 741.376c-24.576 0-40.96 16.384-40.96 40.96v180.224c0 24.576 16.384 40.96 40.96 40.96h180.224c24.576 0 40.96-16.384 40.96-40.96s-16.384-40.96-40.96-40.96H102.4v-139.264c0-24.576-16.384-40.96-40.96-40.96zM61.44 282.624c24.576 0 40.96-16.384 40.96-40.96V102.4H245.76c24.576 0 40.96-16.384 40.96-40.96s-16.384-40.96-40.96-40.96H61.44c-24.576 0-40.96 16.384-40.96 40.96V245.76c0 20.48 16.384 36.864 40.96 36.864zM782.336 102.4h139.264v139.264c0 24.576 16.384 40.96 40.96 40.96s40.96-16.384 40.96-40.96V61.44c0-24.576-16.384-40.96-40.96-40.96h-180.224c-24.576 0-40.96 16.384-40.96 40.96s16.384 40.96 40.96 40.96zM962.56 741.376c-24.576 0-40.96 16.384-40.96 40.96v143.36h-139.264c-24.576 0-40.96 16.384-40.96 40.96s16.384 40.96 40.96 40.96h180.224c24.576 0 40.96-16.384 40.96-40.96v-184.32c0-24.576-16.384-40.96-40.96-40.96z",
                ],
            ),
            Icons.STATISTICS: cls.__get_svg_content(
                color,
                [
                    "M471.04 270.336V20.48c-249.856 20.48-450.56 233.472-450.56 491.52 0 274.432 225.28 491.52 491.52 491.52 118.784 0 229.376-40.96 315.392-114.688L655.36 708.608c-40.96 28.672-94.208 45.056-139.264 45.056-135.168 0-245.76-106.496-245.76-245.76 0-114.688 81.92-217.088 200.704-237.568z",
                    "M552.96 20.48v249.856C655.36 286.72 737.28 368.64 753.664 471.04h249.856C983.04 233.472 790.528 40.96 552.96 20.48zM712.704 651.264l176.128 176.128c65.536-77.824 106.496-172.032 114.688-274.432h-249.856c-8.192 36.864-20.48 69.632-40.96 98.304z",
                ],
            ),
            Icons.UNRECOGNIZED: cls.__get_svg_content(
                color,
                [
                    "M241.664 921.6H102.4v-139.264c0-24.576-16.384-40.96-40.96-40.96s-40.96 16.384-40.96 40.96v180.224c0 24.576 16.384 40.96 40.96 40.96h180.224c24.576 0 40.96-16.384 40.96-40.96s-16.384-40.96-40.96-40.96zM245.76 20.48H61.44c-24.576 0-40.96 16.384-40.96 40.96V245.76c0 24.576 16.384 40.96 40.96 40.96s40.96-16.384 40.96-40.96V102.4H245.76c24.576 0 40.96-16.384 40.96-40.96s-20.48-40.96-40.96-40.96zM962.56 20.48h-180.224c-24.576 0-40.96 16.384-40.96 40.96s16.384 40.96 40.96 40.96h139.264v139.264c0 24.576 16.384 40.96 40.96 40.96s40.96-16.384 40.96-40.96V61.44c0-24.576-16.384-40.96-40.96-40.96zM962.56 741.376c-24.576 0-40.96 16.384-40.96 40.96v143.36h-139.264c-24.576 0-40.96 16.384-40.96 40.96s16.384 40.96 40.96 40.96h180.224c24.576 0 40.96-16.384 40.96-40.96v-184.32c0-24.576-16.384-40.96-40.96-40.96zM696.32 401.408c0-102.4-81.92-184.32-184.32-184.32S327.68 299.008 327.68 401.408c0 57.344 24.576 110.592 69.632 143.36l-36.864 204.8c-4.096 12.288 0 28.672 8.192 36.864 8.192 12.288 20.48 16.384 36.864 16.384h212.992c12.288 0 28.672-4.096 36.864-16.384 8.192-12.288 12.288-24.576 8.192-36.864l-36.864-204.8c45.056-28.672 69.632-81.92 69.632-143.36z"
                ],
            ),
            Icons.RSS: cls.__get_svg_content(
                color,
                [
                    "M320.16155 831.918c0 70.738-57.344 128.082-128.082 128.082S63.99955 902.656 63.99955 831.918s57.344-128.082 128.082-128.082 128.08 57.346 128.08 128.082z m351.32 94.5c-16.708-309.2-264.37-557.174-573.9-573.9C79.31155 351.53 63.99955 366.21 63.99955 384.506v96.138c0 16.83 12.98 30.944 29.774 32.036 223.664 14.568 402.946 193.404 417.544 417.544 1.094 16.794 15.208 29.774 32.036 29.774h96.138c18.298 0.002 32.978-15.31 31.99-33.58z m288.498 0.576C943.19155 459.354 566.92955 80.89 97.00555 64.02 78.94555 63.372 63.99955 77.962 63.99955 96.032v96.136c0 17.25 13.67 31.29 30.906 31.998 382.358 15.678 689.254 322.632 704.93 704.93 0.706 17.236 14.746 30.906 31.998 30.906h96.136c18.068-0.002 32.658-14.948 32.01-33.008z"
                ],
            ),
        }
        return icon_content

    @classmethod
    def __get_historys_statistic_content(
        cls, title: str, value: str, icon_name: Icons
    ) -> dict[str, Any]:
        icon_content = cls.__get_icon_content().get(icon_name, "")
        total_elements = {
            "component": "VCol",
            "props": {"cols": 6, "md": 3},
            "content": [
                {
                    "component": "VCard",
                    "props": {
                        "variant": "tonal",
                    },
                    "content": [
                        {
                            "component": "VCardText",
                            "props": {
                                "class": "d-flex align-center",
                            },
                            "content": [
                                icon_content,
                                {
                                    "component": "div",
                                    "props": {
                                        "class": "ml-2",
                                    },
                                    "content": [
                                        {
                                            "component": "span",
                                            "props": {"class": "text-caption"},
                                            "text": f"{title}",
                                        },
                                        {
                                            "component": "div",
                                            "props": {
                                                "class": "d-flex align-center flex-wrap"
                                            },
                                            "content": [
                                                {
                                                    "component": "span",
                                                    "props": {
                                                        "class": "text-h6"
                                                    },
                                                    "text": f"{value}",
                                                }
                                            ],
                                        },
                                    ],
                                },
                            ],
                        }
                    ],
                },
            ],
        }
        return total_elements

    def __get_historys_statistics_content(
        self,
        historys_total,
        historys_recognized_total,
        historys_unrecognized_total,
    ):
        addr_list = self._rss_addrs + [
            self._douban_address.get(rank) for rank in self._ranks
        ]

        # 数据统计
        data_statistics = [
            {
                "title": "历史总计数量",
                "value": historys_total,
                "icon_name": Icons.STATISTICS,
            },
            {
                "title": "已识别数量",
                "value": historys_recognized_total,
                "icon_name": Icons.RECOGNIZED,
            },
            {
                "title": "未识别数量",
                "value": historys_unrecognized_total,
                "icon_name": Icons.UNRECOGNIZED,
            },
            {
                "title": "榜单数量",
                "value": len(addr_list),
                "icon_name": Icons.RSS,
            },
        ]

        content = list(
            map(
                lambda s: self.__get_historys_statistic_content(
                    title=s["title"],
                    value=s["value"],
                    icon_name=s["icon_name"],
                ),
                data_statistics,
            )
        )

        component = {"component": "VRow", "content": content}
        return component

    @staticmethod
    def __history_poster(value):
        if not value or not value.startswith(("https://", "http://")):
            return None
        try:
            host = urlsplit(value).hostname or ""
        except ValueError:
            return None
        if host == "doubanio.com" or host.endswith(".doubanio.com"):
            query = urlencode({"imgurl": value, "cache": "true"})
            return f"{settings.API_V1_STR}/system/img/false?{query}"
        return value

    def __get_history_post_content(self, history: HistoryPayload, *, inline_details=False):
        title = history.get("title") or "未知作品"
        mtype = history.get("type")
        unique = history.get("unique")
        status = history.get("status")
        tmdbid = self.__positive_id(history.get("tmdbid"))
        doubanid = self.__positive_id(history.get("doubanid"))
        href = None
        if tmdbid and mtype in (MediaType.MOVIE.value, MediaType.TV.value):
            kind = "movie" if mtype == MediaType.MOVIE.value else "tv"
            href = f"https://www.themoviedb.org/{kind}/{tmdbid}"
        elif doubanid:
            href = f"https://movie.douban.com/subject/{doubanid}"

        results = list((history.get("season_results") or {}).values())
        retry_items = [history] if history.get("retry") or not results else results
        retries = [row for row in retry_items if row.get("retry")]
        waiting = any(row.get("status") == Status.SEASON_UNKNOWN.value for row in retry_items)
        status_text = "等待季信息" if status == Status.SEASON_UNKNOWN.value else status
        details = []
        if history.get("summary") and len(results) > 1:
            details.append(history["summary"])
        if history.get("error"):
            details.append(history["error"].removesuffix("，稍后重试"))
        for result in results:
            season = result.get("season")
            label = f"第 {season} 季" if season is not None else "电影"
            description = "等待季信息" if result["status"] == Status.SEASON_UNKNOWN.value else result["status"]
            reason = result.get("error", "")
            if result["status"] == Status.SUBSCRIPTION_EXISTS.value and reason == "相同媒体和季度已有成功处理记录":
                reason = ""
            details.append(" · ".join(part for part in (label, description, reason) if part))
        schedule = [row["retry"]["next_retry_at"] for row in retries
                    if row["retry"].get("next_retry_at") is not None]
        check_text = None
        if history.get("manual_retry"):
            check_text = "已安排重新处理"
        elif schedule and min(schedule) > time.time():
            when = datetime.datetime.fromtimestamp(min(schedule), tz=pytz.timezone(settings.TZ))
            check_text = f"{when:%m-%d %H:%M} 后复查"
        elif waiting or schedule:
            check_text = "下次榜单任务复查"
        if check_text:
            details.append(check_text)
        if waiting:
            details.append("MP 提供有效季信息和集数后，自动尝试订阅")
        if any(row.get("status") != Status.SEASON_UNKNOWN.value and row["retry"].get("next_retry_at") is None
               for row in retries):
            details.append("部分失败项已达自动重试上限，可重新处理")

        summary = (check_text if waiting else
                   history.get("summary") if len(results) > 1 else None)
        if not summary and history.get("error"):
            summary = history["error"]
        if not summary and len(results) == 1 and results[0].get("season") is not None:
            summary = f"第 {results[0]['season']} 季"
        poster = self.__history_poster(history.get("poster"))
        artwork = [{"component": "VIcon", "props": {"icon": "mdi-movie-open-outline", "size": 26}}]
        if poster:
            artwork.append({"component": "VImg", "props": {"src": poster, "cover": True, "alt": "",
                                                           "class": "douban-history-card-image"}})
        title_node = {"component": "a" if href else "span",
                      "props": {"class": "douban-history-card-title", "title": title},
                      "text": title}
        if href:
            title_node["props"].update(href=href, target="_blank", rel="noopener noreferrer")
        metadata = " · ".join(str(value) for value in (mtype, history.get("year")) if value and value != "0")
        if history.get("vote"):
            metadata += f" · {history['vote']:.1f}" if metadata else f"{history['vote']:.1f}"
        component = {
            "component": "VCard", "props": {"variant": "tonal" if inline_details else "text",
                                             "class": "douban-history-card"},
            "content": [
                {"component": "div", "props": {"class": "douban-history-card-head"}, "content": [
                    {"component": "div", "props": {"class": "douban-history-card-art", "aria-hidden": "true"},
                     "content": artwork},
                    {"component": "div", "props": {"class": "douban-history-card-info"}, "content": [
                        title_node,
                        {"component": "div", "props": {"class": "douban-history-card-meta"}, "text": metadata},
                        {"component": "div", "props": {"class": "douban-history-card-meta"},
                         "text": history.get("time") or ""},
                        {"component": "div", "props": {"class": "douban-history-card-status"}, "text": status_text},
                    ]},
                    {"component": "VBtn", "props": {"icon": "mdi-close", "size": "x-small", "variant": "text",
                                                   "class": "douban-history-card-delete", "aria-label": "删除历史记录"},
                     "events": {"click": {"api": f"plugin/{self._plugin_id}/delete_history", "method": "get",
                                          "params": {"key": unique}}}},
                ]},
                {"component": "div", "props": {"class": "douban-history-card-summary", "title": summary or ""},
                 "text": summary},
            ],
        }
        retry = {"api": f"plugin/{self._plugin_id}/retry_history", "method": "post",
                 "params": {"key": unique}} if self.__can_retry(history) else None
        if inline_details:
            component["content"].extend({"component": "VCardText", "text": detail} for detail in details)
            if retry:
                component["content"].append({
                    "component": "VBtn", "props": {"variant": "text", "size": "small"}, "text": "重新处理",
                    "events": {"click": retry},
                })
        return {"card": component, "title": title, "details": details, "retry_action": retry}

    def get_page(self) -> List[Dict[str, Any]]:
        if self.get_render_mode()[0] == "vue":
            return []
        data = self.__history_page(1, HISTORY_PAGE_SIZES[0], None, None, inline_details=True).data
        return [data["statistics"], {
            "component": "div",
            "props": {"class": "grid gap-3 grid-info-card pt-4"},
            "content": [record["card"] for record in data["records"]] or [
                {"component": "p", "text": "暂无历史记录"},
            ],
        }]

    def get_history_page(
        self, page: int = 1, page_size: int = HISTORY_PAGE_SIZES[0],
        start: Optional[datetime.date] = None, end: Optional[datetime.date] = None,
    ) -> Response[Dict[str, Any]]:
        return self.__history_page(page, page_size, start, end)

    def __history_page(self, page, page_size, start, end, *, inline_details=False):
        if page < 1 or page_size not in HISTORY_PAGE_SIZES:
            return Response(success=False, message="页码或每页条数无效")
        start, end = start or end, end or start
        if start and end and start > end:
            return Response(success=False, message="结束日期不能早于开始日期")
        since, until = (start.isoformat(), end.isoformat()) if start else ("", "")

        history = self.get_data("history") or []
        unrecognized = Status.UNRECOGNIZED.value
        unknown_count = sum(row.get("status") == unrecognized for row in history)
        if self._history_type == HistoryDataType.RECOGNIZED.value:
            history_view = [row for row in history if row.get("status") != unrecognized]
        elif self._history_type == HistoryDataType.UNRECOGNIZED.value:
            history_view = [row for row in history if row.get("status") == unrecognized]
        else:
            history_view = history
        if since:
            history_view = [row for row in history_view if since <= (row.get("time_full") or "")[:10] <= until]

        total = len(history_view)
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages)
        offset = (page - 1) * page_size
        rows = sorted(history_view, key=lambda row: row.get("time_full") or "", reverse=True)
        return Response(success=True, data={
            "statistics": self.__get_historys_statistics_content(len(history), len(history) - unknown_count, unknown_count),
            "records": [{"key": row.get("unique") or f"legacy-{offset + index}",
                         **self.__get_history_post_content(row, inline_details=inline_details)}
                        for index, row in enumerate(rows[offset:offset + page_size])],
            "total": total,
            "page": page,
            "pages": pages,
            "page_sizes": list(HISTORY_PAGE_SIZES),
            "title": self._history_type if self._history_type in (HistoryDataType.RECOGNIZED.value,
                                                                  HistoryDataType.UNRECOGNIZED.value) else "历史记录",
        })

    def stop_service(self):
        """
        停止服务
        """
        self._event.set()
        with self._media_cache_lock:
            self._media_cache.clear()
        with self._remake_probe_lock:
            self._remake_probe_cache.clear()
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    self._scheduler.shutdown(wait=False)
                self._scheduler = None
        except Exception as e:
            logger.error(f"停止插件服务失败：{type(e).__name__}")

    def __validate_token(self, api_token: str) -> Any:
        """
        验证 API 密钥
        """
        if api_token != settings.API_TOKEN:
            return Response(success=False, message="API密钥错误")
        return None

    def delete_history(self, key: str):
        """
        删除同步历史记录
        """
        logger.debug(f"删除同步历史记录:::{key}")
        # 身份认证由 get_api() 声明的宿主 bear 依赖执行。
        if not self._task_lock.acquire(blocking=False):
            return Response(success=False, message="榜单任务正在运行，请结束后再操作")
        try:
            historys = self.get_data("history")
            if not historys:
                return Response(success=False, message="未找到历史记录")
            historys = [h for h in historys if h.get("unique") != key]
            self.save_data("history", historys)
            return Response(success=True, message="删除成功")
        finally:
            self._task_lock.release()

    @classmethod
    def __can_retry(cls, history):
        return history.get("status") in cls._retryable_statuses | {
            Status.PARTIAL_SUCCESS.value,
            Status.YEAR_NOT_MATCH.value,
            Status.RATING_NOT_MATCH.value,
            Status.MEDIA_EXISTS.value,
        }

    def retry_history(self, payload: Dict[str, str]):
        # MP PageRender 通过登录态调用，POST 参数是 JSON，请勿在页面下发 API Token。
        key = payload.get("key", "")
        if not self._task_lock.acquire(blocking=False):
            return Response(success=False, message="榜单任务正在运行，请结束后再操作")
        try:
            history = self.get_data("history") or []
            record = next((item for item in history if item.get("unique") == key), None)
            if record is None or not self.__can_retry(record):
                return Response(success=False, message="未找到可重试的失败或跳过记录")
            sources = self._rss_addrs + [self._douban_address.get(rank) for rank in self._ranks]
            if not sources or record.get("source") and record["source"] not in sources:
                return Response(success=False, message="请先恢复该条目所属的榜单来源")
            record["manual_retry"] = True
            if record.get("retry") is not None:
                record["retry"] = {"attempts": 0, "next_retry_at": 0}
            for result in record.get("season_results", {}).values():
                if result.get("status") in self._retryable_statuses:
                    result["retry"] = {"attempts": 0, "next_retry_at": 0}
            self.save_data("history", history)
            try:
                if self._scheduler is None:
                    self._scheduler = BackgroundScheduler(timezone=settings.TZ)
                self._event.clear()
                self._scheduler.add_job(
                    self.__start_task, trigger="date", id="retry_history", replace_existing=True,
                    kwargs={"retry_only": True},
                    run_date=datetime.datetime.now(tz=pytz.timezone(settings.TZ)) + datetime.timedelta(seconds=1),
                )
                if not self._scheduler.running:
                    self._scheduler.start()
            except Exception as error:
                logger.error(f"安排榜单重试失败: {error}")
                return Response(success=True, message="重试标记已保存，请使用立即运行一次或等待下次定时任务")
            return Response(success=True, message="已安排重新处理；成功季度会保留，旧版记录需再次出现在榜单中")
        finally:
            self._task_lock.release()

    def get_migrate_history(self, migrate_api_token: str):
        """
        获取迁移历史记录（V3 envelope；旧 MP 调用方在边界解包）
        """
        logger.debug("获取迁移历史记录")
        validation_response = self.__validate_token(migrate_api_token)
        if validation_response:
            return validation_response

        return Response(success=True, data=self.get_data("history") or [])

    def get_migrate_config(self, migrate_api_token: str):
        """
        获取迁移配置（V3 envelope；旧 MP 调用方在边界解包）
        """
        validation_response = self.__validate_token(migrate_api_token)
        if validation_response:
            return validation_response

        __config = self.__get_config()
        # 删除不需要的键
        for key in ["migrate_api_token", "migrate_from_url", "migrate_once"]:
            __config.pop(key, None)
        return Response(success=True, data=__config)

    def __get_config(self):
        """
        获取配置
        """
        return {
            "enabled": self._enabled,
            **self._subscription_days,
            **self._wash_days,
            "proxy": self._proxy,
            "cron": self._cron,
            "onlyonce": self._onlyonce,
            "vote": self._vote,
            "ranks": self._ranks,
            "rss_addrs": "\n".join(map(str, self._rss_addrs)),
            "clear": self._clear,
            "clear_unrecognized": self._clear_unrecognized,
            "is_seasons_all": self._is_seasons_all,
            "is_only_movies": self._is_only_movies,
            "release_year": str(self._release_year),
            "movie_recent_years": str(self._movie_recent_years),
            "movie_skip_future": self._movie_skip_future,
            "require_tmdb": self._require_tmdb,
            "sleep_time": f"{self._min_sleep_time},{self._max_sleep_time}",
            "history_type": self._history_type,
            "is_exit_ip_rate_limit": self._is_exit_ip_rate_limit,
            "seed_library_baseline": self._seed_library_baseline,
            "smart_pool_routing": self._smart_pool_routing,
            "same_group_affinity": self._same_group_affinity,
            "guard_tv_remake_mismatch": self._guard_tv_remake_mismatch,
            "manage_unowned_wash": self._manage_unowned_wash,
            "strm_roots": self._strm_roots,
            "main_tv_save_path": self._main_tv_save_path,
            "updating_tv_save_path": self._updating_tv_save_path,
            "migrate_from_url": self._migrate_from_url.rstrip("/"),
            "migrate_api_token": self._migrate_api_token,
            "migrate_once": self._migrate_once,
        }

    def __update_config(self):
        """
        更新配置
        """
        __config = self.__get_config()
        logger.debug("保存豆瓣榜单插件配置")
        self.update_config(__config)

    def __start_task(self, retry_only=False):
        if not self._task_lock.acquire(blocking=False):
            logger.info("榜单任务正在运行，本次触发跳过")
            return
        try:
            if self._event.is_set():
                return
            self.__run_task(retry_only=retry_only)
        finally:
            self._task_lock.release()

    def __run_task(self, retry_only=False):
        """
        运行任务
        """
        if self._migrate_once:
            if self._migrate_from_url and self._migrate_api_token:
                logger.info("开始从原MP迁移配置...")
                __original_config = self.__get_migrate_config()
                if __original_config and isinstance(__original_config, dict):
                    self._enabled = __original_config.get(
                        "enabled", self._enabled
                    )
                    self._cron = __original_config.get("cron", self._cron)
                    self._onlyonce = __original_config.get(
                        "onlyonce", self._onlyonce
                    )
                    self._vote = __original_config.get("vote", self._vote)
                    self._ranks = __original_config.get("ranks", self._ranks)
                    self._rss_addrs = __original_config.get(
                        "rss_addrs", self._rss_addrs
                    ).split("\n")
                    self._clear = __original_config.get("clear", self._clear)
                    self._clear_unrecognized = __original_config.get(
                        "clear_unrecognized", self._clear_unrecognized
                    )
                    self._is_seasons_all = __original_config.get(
                        "is_seasons_all", self._is_seasons_all
                    )
                    self._is_only_movies = __original_config.get(
                        "_is_only_movies", self._is_only_movies
                    )

                    self._release_year = __original_config.get(
                        "release_year", self._release_year
                    )
                    self._movie_recent_years = self.__non_negative_int(
                        __original_config.get("movie_recent_years"), self._movie_recent_years
                    )
                    self._movie_skip_future = bool(
                        __original_config.get("movie_skip_future", self._movie_skip_future)
                    )
                    self._require_tmdb = bool(
                        __original_config.get("require_tmdb", self._require_tmdb)
                    )
                    self._min_sleep_time, self._max_sleep_time = self.__sleep_range(
                        __original_config.get("sleep_time", "3,10")
                    )
                    self._history_type = __original_config.get(
                        "history_type", self._history_type
                    )
                    self._is_exit_ip_rate_limit = __original_config.get(
                        "is_exit_ip_rate_limit", self._is_exit_ip_rate_limit
                    )
                else:
                    logger.warn("未获取到原MP配置，结束程序")
                    return

                __original_history = self.__get_migrate_history()
                if __original_history:
                    self.save_data("history", __original_history)
                else:
                    logger.warn("未获取到历史记录，结束程序")
                    return

                # 关闭一次性开关
                self._migrate_once = False
                self.__update_config()
                logger.info("迁移配置和历史完成")
            else:
                logger.error(
                    "迁移配置错误，请检查是否填写了原MP地址和原MP API Token"
                )
                return

        logger.info("开始刷新豆瓣榜单Plus ...")
        addr_list = self._rss_addrs + [
            self._douban_address.get(rank) for rank in self._ranks
        ]
        if not addr_list:
            logger.info("未设置榜单RSS地址")
            return
        else:
            logger.info(f"共 {len(addr_list)} 个榜单RSS地址需要刷新")

        # 读取历史记录
        if self._clearflag:
            history = []  # type: ignore
            self.save_data("history", history)
            # 历史只清理一次
            self._clearflag = False
            logger.info(f"已清理所有 {self.plugin_name} 的历史记录")
        else:
            history = self.get_data("history") or []
            if history and self._clearflag_unrecognized:
                original_length = len(history)
                history = [
                    h
                    for h in history
                    if h.get("status") != Status.UNRECOGNIZED.value
                ]
                deleted_count = original_length - len(history)
                self.save_data("history", history)
                # 未识别历史只清理一次
                self._clearflag_unrecognized = False
                logger.info(
                    f"已清理 {deleted_count} 条 {self.plugin_name} 未识别的历史记录"
                )

        history_by_key = {}
        self._successful_targets = set()
        self._subscribed_targets = set()
        self._media_exists_targets = set()
        self._next_item_at = 0
        roots_for_task = parse_strm_roots(self._strm_roots, allow_default=bool(self._enabled))
        self._task_work_index = (
            build_strm_work_index(roots_for_task, self._event)
            if (self._seed_library_baseline or self._smart_pool_routing) and roots_for_task
            else None
        )
        try:
            for record in history:
                if not isinstance(record, dict):
                    continue
                self.__remember_successes(record)
                for key in self.__history_keys(record):
                    incumbent = history_by_key.get(key)
                    if incumbent is None or self.__history_priority(record) > self.__history_priority(incumbent):
                        history_by_key[key] = record
            requested = {h["unique"] for h in history if isinstance(h, dict) and h.get("manual_retry")}
            # 新版历史已有原条目，单条重试直接复用；旧历史才需要从榜单重新查找。
            fetch_rss = not retry_only or any(not history_by_key[key].get("rss_info") for key in requested)
            processed = set()
            contexts = {}
            for addr_index, source in enumerate(addr_list):
                if not source or self._event.is_set():
                    continue
                try:
                    rss_url, type_hint = self.__parse_rss_config(source)
                    if not rss_url:
                        continue
                    rss_type = {"movie": MediaType.MOVIE, "tv": MediaType.TV}.get(
                        (type_hint or "").lower()
                    )
                    addr_info = self.__get_info_addr(rss_url)
                    context = dict(addr_info, source=source, rss_type=rss_type)
                    contexts[source] = context
                    rss_infos = self.__get_rss_info(addr_info.get("addr")) if fetch_rss else []
                    logger.info(f"榜单 {addr_index + 1}/{len(addr_list)} 获取到 {len(rss_infos)} 条数据")
                    for rss_info in rss_infos:
                        if self._event.is_set():
                            return
                        rss_info = self.__apply_type_hint(rss_info, rss_type)
                        if retry_only:
                            record = self.__find_history(history_by_key, rss_info) if isinstance(rss_info, dict) else {}
                            if not record or record.get("unique") not in requested:
                                continue
                        self.__dispatch_item(rss_info, context, history, history_by_key, processed)
                except Exception as error:
                    logger.error(f"处理RSS地址 {source} 失败: {error}")

            # 失败条目即使退出榜单仍可重试；来源移除后不再自动处理。
            for previous in list(history):
                if self._event.is_set():
                    return
                if not isinstance(previous, dict):
                    continue
                context = contexts.get(previous.get("source"))
                if context and previous.get("rss_info") and (not retry_only or previous.get("unique") in requested):
                    self.__dispatch_item(
                        previous["rss_info"], context, history, history_by_key, processed, from_rss=False
                    )
            logger.info("所有榜单RSS刷新完成")
        finally:
            self._task_work_index = None

    @classmethod
    def __legacy_unique(cls, rss_info):
        return (f"{cls.plugin_config_prefix}{rss_info.get('title')}_"
                f"{rss_info.get('year')}_(DB:{rss_info.get('doubanid')})")

    @staticmethod
    def __positive_id(value):
        value = str(value or "")
        return str(int(value)) if re.fullmatch(r"[0-9]+", value) and int(value) > 0 else None

    @classmethod
    def __unique(cls, rss_info):
        season_key = f"|season:{rss_info['season']}" if "season" in rss_info else ""
        doubanid = cls.__positive_id(rss_info.get("doubanid"))
        if doubanid:
            return f"{cls.plugin_config_prefix}douban:{doubanid}{season_key}"
        title = " ".join(str(rss_info.get("title") or "").split()).casefold()
        kind = {"movie": "movie", "电影": "movie", "tv": "tv", "电视剧": "tv"}.get(
            str(rss_info.get("mtype") or rss_info.get("type") or "").strip().lower(), "unknown"
        )
        return f"{cls.plugin_config_prefix}title:{title}|year:{rss_info.get('year') or ''}|type:{kind}{season_key}"

    @staticmethod
    def __apply_type_hint(rss_info, type_hint):
        if isinstance(rss_info, dict) and type_hint in (MediaType.MOVIE, MediaType.TV):
            return dict(rss_info, mtype="movie" if type_hint == MediaType.MOVIE else "tv")
        return rss_info

    @classmethod
    def __history_keys(cls, record):
        # 原 unique 保留给历史卡片/API；别名仅用于索引，不重写旧历史。
        keys = {record.get("unique")}
        info = record.get("rss_info") or record
        keys.add(cls.__unique(info))
        match = re.search(r"\(DB:([0-9]+)\)$", str(record.get("unique") or ""))
        if match and cls.__positive_id(match[1]):
            keys.add(cls.__unique({"doubanid": match[1]}))
        return keys - {None, ""}

    @classmethod
    def __history_priority(cls, record):
        return (record.get("status") in cls._successful_statuses,
                bool(record.get("manual_retry")), bool(record.get("season_results")))

    @classmethod
    def __find_history(cls, index, rss_info):
        record = index.get(cls.__unique(rss_info))
        if record is None and "season" not in rss_info:
            return index.get(cls.__legacy_unique(rss_info))
        return record

    @classmethod
    def __target_key(cls, identity, season):
        """Build a source-aware dedup target; legacy fields are migration fallback only."""
        if not isinstance(identity, dict):
            return None
        nested = identity.get("identity") if isinstance(identity.get("identity"), dict) else identity
        source, media_id, _ = cls.__history_identity(identity)
        mtype = nested.get("type") or identity.get("type")
        if isinstance(mtype, MediaType):
            mtype = mtype.value
        if source and media_id and mtype in (MediaType.MOVIE.value, MediaType.TV.value):
            return mtype, build_media_key(source, media_id), season if mtype == MediaType.TV.value else None
        return None

    def __remember_successes(self, record):
        identity = record.get("identity") or record
        results = record.get("season_results", {}).values()
        # 旧电影记录可安全还原目标；旧电视剧未保存季号，不猜测已完成的季度。
        if not results and identity.get("type") == MediaType.MOVIE.value:
            results = [{"season": None, "status": record.get("status")}]
        for result in results:
            target = self.__target_key(record, result.get("season"))
            status_val = result.get("status")
            if target and status_val in self._successful_statuses:
                self._successful_targets.add(target)
                if status_val == Status.MEDIA_EXISTS.value:
                    self._media_exists_targets.add(target)
                else:
                    self._subscribed_targets.add(target)

    @classmethod
    def __retry_due(cls, result, now):
        if result.get("status") not in cls._retryable_statuses:
            return False
        # 旧版失败记录没有重试信息，允许在再次遇到时补做一次。
        retry = result.get("retry")
        if retry is None:
            return True
        next_at = retry.get("next_retry_at")
        if next_at is None:
            # 已耗尽快速重试的历史季记录在升级后重新进入检查。
            return result.get("status") == Status.SEASON_UNKNOWN.value
        return next_at <= now

    @classmethod
    def __history_due(cls, record, now, *, from_rss=True):
        if not record or record.get("manual_retry"):
            return True
        if (from_rss and record.get("status") == Status.YEAR_NOT_MATCH.value
                and record.get("future_year") and str(record.get("future_year")).isdigit()
                and current_local_now().year >= int(record["future_year"])):
            return True
        if record.get("awaiting_tmdb") and not from_rss:
            attempts = (record.get("retry") or {}).get("attempts", 0)
            if attempts >= len(cls._retry_delays):
                return False
        if record.get("retry") is not None:
            return cls.__retry_due(record, now)
        if record.get("season_results"):
            return any(cls.__retry_due(result, now) for result in record["season_results"].values())
        return cls.__retry_due(record, now)

    @classmethod
    def __failure_retry(cls, previous, status, *, awaiting_tmdb=False):
        waiting = status == Status.SEASON_UNKNOWN
        was_waiting = previous.get("status") == Status.SEASON_UNKNOWN.value
        was_awaiting_tmdb = bool(previous.get("awaiting_tmdb"))
        previous_retry = (
            previous.get("retry")
            if waiting == was_waiting and awaiting_tmdb == was_awaiting_tmdb
            else None
        )
        attempts = (previous_retry or {}).get("attempts", 0) + 1
        delay = cls._retry_delays[attempts - 1] if attempts <= len(cls._retry_delays) else None
        if waiting and delay is None:
            delay = cls._season_retry_delay
        elif awaiting_tmdb and delay is None and attempts < cls._tmdb_wait_max_attempts:
            delay = cls._season_retry_delay
        return {"attempts": attempts, "next_retry_at": time.time() + delay if delay is not None else None}

    def __save_history_item(self, history, history_by_key, payload):
        key = payload["unique"]
        previous = history_by_key.get(key)
        if previous is None:
            saved = deepcopy(payload)
            history.append(saved)
        else:
            previous.clear()
            previous.update(deepcopy(payload))
            saved = previous
        for alias in self.__history_keys(saved):
            history_by_key[alias] = saved
        self.save_data("history", history)
        self.__remember_successes(saved)

    def __dispatch_item(self, rss_info, context, history, history_by_key, processed, *, from_rss=True):
        rss_info = self.__apply_type_hint(rss_info, context.get("rss_type"))
        if not isinstance(rss_info, dict) or not isinstance(rss_info.get("title"), str) or not rss_info["title"].strip():
            logger.warn("RSS条目缺少标题，跳过")
            return
        key = self.__unique(rss_info)
        if key in processed:
            return
        previous = deepcopy(self.__find_history(history_by_key, rss_info) or {})
        if not self.__history_due(previous, time.time(), from_rss=from_rss):
            return
        delay = max(0, self._next_item_at - time.monotonic())
        if self._event.is_set() or (delay and self._event.wait(delay)):
            return
        processed.add(key)
        future_unlocked = bool(
            from_rss and previous.get("status") == Status.YEAR_NOT_MATCH.value
            and previous.get("future_year") and str(previous.get("future_year")).isdigit()
            and current_local_now().year >= int(previous["future_year"])
        )
        payload = deepcopy(previous)
        if future_unlocked:
            payload.pop("season_results", None)
            payload.pop("future_year", None)
        payload.update(self.__get_history_unrecognized_payload(
            rss_info["title"], previous.get("unique") or key, rss_info.get("year"), rss_info.get("doubanid")
        ))
        # 识别暂时失败时，保留上次的作品身份、展示信息与各季成功记录。
        for field in ("type", "year", "poster", "overview", "tmdbid", "vote"):
            if field in previous:
                payload[field] = previous[field]
        payload.update(rss_info=deepcopy(rss_info), source=context["source"])
        try:
            self.__process_item(rss_info, context, previous, payload, history, history_by_key)
        except Exception as error:
            logger.error(f"处理 {rss_info['title']} 失败: {error}")
            payload.update(status=Status.PROCESS_FAILED.value,
                           error=f"处理异常：{type(error).__name__}",
                           retry=self.__failure_retry(previous, Status.PROCESS_FAILED))
        payload.pop("manual_retry", None)
        self.__save_history_item(history, history_by_key, payload)
        self._next_item_at = time.monotonic() + random.uniform(self._min_sleep_time, self._max_sleep_time)

    def __process_item(self, rss_info, context, previous, payload, history, history_by_key):
        type_str = str(rss_info.get("mtype") or "").strip().lower()
        inferred_type = context.get("rss_type") or {
            "movie": MediaType.MOVIE, "电影": MediaType.MOVIE,
            "tv": MediaType.TV, "电视剧": MediaType.TV,
        }.get(type_str)
        title = self.__clean_title(rss_info["title"], inferred_type)
        meta = MetaInfo(title, mtype=inferred_type)
        if "season" in rss_info:
            meta.begin_season = rss_info["season"]
        meta.year = rss_info.get("year")
        if inferred_type:
            meta.type = inferred_type
        elif meta.begin_season is not None:
            meta.type = inferred_type = MediaType.TV
        if meta.begin_season is None:
            # Release-name parsing can drop punctuation and numbers from a literal RSS title.
            meta.name = title
        now = time.time()
        old_results = previous.get("season_results", {})
        retry_items = [(None, previous)] if previous.get("retry") or not old_results else old_results.items()
        pending_items = {key: item for key, item in retry_items if item.get("status") == Status.SEASON_UNKNOWN.value}
        waiting = {key: item for key, item in pending_items.items()
                   if previous.get("manual_retry") or self.__retry_due(item, now)}
        old_identity = previous.get("identity")
        known_source, known_id, _ = self.__history_identity(previous)
        try:
            if (
                waiting
                and old_identity
                and known_source
                and known_id
                and (not self._require_tmdb or known_source == MediaSource.TMDB)
            ):
                target_season = meta.begin_season
                single_target = target_season is not None and len(old_results) == 1
                if single_target:
                    target_season = next(iter(old_results.values()))["season"]
                meta.begin_season = target_season
                mediainfo = self.mediachain.recognize_media(
                    meta=meta, mtype=MediaType(old_identity["type"]), media_source=known_source,
                    media_id=known_id, cache=False,
                )
                if mediainfo:
                    problem = self.__recognition_problem(
                        rss_info, meta, inferred_type, mediainfo, self.__season_catalog(mediainfo),
                    )
                else:
                    problem = None
            else:
                mediainfo, target_season, single_target, problem = self.__identify_rss_media(
                    rss_info, meta, inferred_type, cache=not waiting and not previous.get("manual_retry"),
                )
        except Exception:
            if not pending_items:
                raise
            logger.warning(f"{title} 季信息复查暂不可用，下次继续")
            mediainfo = None
        if not mediainfo:
            if pending_items:
                payload["status"] = previous["status"]
                for key, item in waiting.items():
                    target = payload if key is None else payload["season_results"][key]
                    target["retry"] = self.__failure_retry(item, Status.SEASON_UNKNOWN)
                return
            payload.update(status=Status.UNRECOGNIZED.value, error="MP暂未识别到媒体信息",
                           retry=self.__failure_retry(previous, Status.UNRECOGNIZED))
            return
        meta.begin_season = target_season
        seasons_info = self.__season_catalog(mediainfo)
        if problem:
            status, message = problem
            awaiting_tmdb = (status == Status.IDENTITY_MISMATCH and message == self._tmdb_wait_message)
            payload.update(
                status=status.value,
                error=message,
                retry=self.__failure_retry(previous, status, awaiting_tmdb=awaiting_tmdb),
            )
            if awaiting_tmdb:
                payload["awaiting_tmdb"] = True
                has_succeeded_season = (
                    previous.get("status") in self._successful_statuses
                    or any(
                        isinstance(item, dict) and item.get("status") in self._successful_statuses
                        for item in (old_results.values() if isinstance(old_results, dict) else ())
                    )
                )
                if not has_succeeded_season:
                    payload.pop("season_results", None)
            else:
                payload.pop("awaiting_tmdb", None)
            return
        payload.pop("awaiting_tmdb", None)
        source, media_id = resolve_media_identity(media=mediainfo)
        identity = {
            "type": mediainfo.type.value,
            "media_source": source.value if source else None,
            "media_id": str(media_id) if media_id else None,
        }
        if old_identity and self.__target_key({"identity": old_identity}, None) != self.__target_key({"identity": identity}, None):
            has_succeeded_season = (
                previous.get("status") in self._successful_statuses
                or any(
                    isinstance(item, dict) and item.get("status") in self._successful_statuses
                    for item in (old_results.values() if isinstance(old_results, dict) else ())
                )
            )
            allow_douban_upgrade = (
                self._require_tmdb
                and known_source == MediaSource.Douban
                and source == MediaSource.TMDB
                and old_identity.get("type") == identity.get("type")
                and not has_succeeded_season
            )
            if allow_douban_upgrade:
                # 历史豆瓣未成功记录平滑升级至 TMDB（如续季映射 S01 -> S03），清理旧豆瓣季集槽位以免冻结错季。
                payload.pop("season_results", None)
            else:
                payload.update(status=Status.PROCESS_FAILED.value, error="识别结果与历史作品不一致，请检查标题和历史记录",
                               retry=self.__failure_retry(previous, Status.PROCESS_FAILED))
                return
        rating = mediainfo.vote_average
        display_rating = rating if isinstance(rating, (int, float)) and math.isfinite(rating) else None
        payload.update(identity=identity, media_source=identity["media_source"], media_id=identity["media_id"],
                       type=mediainfo.type.value, year=mediainfo.year,
                       poster=mediainfo.get_poster_image() or payload.get("poster"), overview=mediainfo.overview,
                       tmdbid=str(mediainfo.tmdb_id or "0"), vote=display_rating)
        payload.pop("retry", None)
        payload.pop("error", None)
        subscription_type = context.get("subscription_type")
        if ((self._is_only_movies or subscription_type == "movies") and mediainfo.type == MediaType.TV
                or subscription_type == "tv" and mediainfo.type == MediaType.MOVIE):
            payload.update(status="类型不符合", summary="按当前类型设置跳过")
            return
        paths = context.get("customize_save_paths") or {}
        is_tv = mediainfo.type == MediaType.TV
        save_path = paths.get("tv" if is_tv else "movie")
        if is_tv and 16 in (mediainfo.genre_ids or []):
            save_path = paths.get("anime") or save_path
        if self._is_seasons_all and is_tv and not single_target and "season" not in rss_info:
            seasons = sorted(season for season in seasons_info if season > 0)
        else:
            seasons = [(meta.begin_season if meta.begin_season is not None else 1) if is_tv else None]
        # 有结果后冻结已尝试的季度集合，重试不会扩大本次订阅范围。
        results = payload.setdefault("season_results", {})
        if results:
            seasons = [result["season"] for result in results.values()]
        else:
            if not seasons:
                payload.update(status=Status.SEASON_UNKNOWN.value, error="MP 尚未提供正式季信息",
                               retry=self.__failure_retry(previous, Status.SEASON_UNKNOWN))
                return
            for season in seasons:
                results[str(season) if season is not None else "movie"] = {
                    "season": season, "status": Status.SUBSCRIPTION_FAILED.value,
                    "error": "尚未处理", "retry": {"attempts": 0, "next_retry_at": 0},
                }
        for season in seasons:
            if self._event.is_set():
                break
            key = str(season) if season is not None else "movie"
            old_result = deepcopy(results[key])
            manual_retry_media = (
                bool(previous.get("manual_retry"))
                and old_result.get("status") == Status.MEDIA_EXISTS.value
            )
            if old_result.get("status") in self._successful_statuses and not manual_retry_media:
                continue
            if not previous.get("manual_retry") and not self.__retry_due(old_result, time.time()):
                continue
            try:
                target = self.__target_key(identity, season)
                if target in self._successful_targets and not manual_retry_media:
                    if target in self._media_exists_targets and target not in self._subscribed_targets:
                        status, message = Status.MEDIA_EXISTS, "媒体库已存在完整版本"
                    else:
                        status, message = Status.SUBSCRIPTION_EXISTS, "相同媒体和季度已有成功处理记录"
                elif is_tv and not seasons_info.get(season, {}).get("episodes"):
                    status, message = Status.SEASON_UNKNOWN, "MP 尚未提供有效集数"
                else:
                    allow_aged_wash = (
                        manual_retry_media
                        and previous.get("status") == Status.MEDIA_EXISTS.value
                    )
                    status, message = self.__checke_and_add_subscribe(
                        meta, mediainfo, season, save_path, allow_aged_wash=allow_aged_wash,
                    )
                    if target:
                        if status in (Status.SUBSCRIPTION_ADDED, Status.SUBSCRIPTION_EXISTS):
                            self._successful_targets.add(target)
                            self._subscribed_targets.add(target)
                            self._media_exists_targets.discard(target)
                        elif status == Status.MEDIA_EXISTS:
                            self._successful_targets.add(target)
                            self._media_exists_targets.add(target)
                        elif manual_retry_media:
                            self._successful_targets.discard(target)
                            self._media_exists_targets.discard(target)
            except Exception as error:
                logger.error(f"{mediainfo.title_year} 季度 {season} 添加订阅异常: {error}")
                status, message = Status.SUBSCRIPTION_FAILED, f"添加订阅异常：{type(error).__name__}"
            result = {"season": season, "status": status.value, "error": message}
            if status.value in self._retryable_statuses:
                season_awaiting_tmdb = (status == Status.IDENTITY_MISMATCH and message == self._tmdb_wait_message)
                result["retry"] = self.__failure_retry(old_result, status, awaiting_tmdb=season_awaiting_tmdb)
                if season_awaiting_tmdb:
                    payload["awaiting_tmdb"] = True
            results[key] = result
            if (not is_tv and status == Status.YEAR_NOT_MATCH and self._movie_skip_future
                    and re.fullmatch(r"\d{4}", str(mediainfo.year or ""))
                    and int(mediainfo.year) > current_local_now().year):
                payload["future_year"] = int(mediainfo.year)
            else:
                payload.pop("future_year", None)
            self.__summarize(payload)
            self.__save_history_item(history, history_by_key, payload)
        self.__summarize(payload)

    @staticmethod
    def __title_key(title):
        stripped = "".join(ch for ch in (title or "") if unicodedata.category(ch) != "Cf")
        return "".join(unicodedata.normalize("NFKC", stripped).casefold().split())

    @classmethod
    def __tv_sequel_candidates(cls, title: str) -> List[Tuple[str, int | None, bool]]:
        """从豆瓣剧集续季/副标题词条拆解 (主剧名, 明确季号提示, 是否副标题拆解)。"""
        cleaned = cls.__clean_title(title, MediaType.TV)
        if not cleaned:
            return []
        candidates: List[Tuple[str, int | None, bool]] = []
        seen = set()

        def add(base: str, hint: int | None, is_sub: bool):
            base = base.strip(" ·・:：-_")
            if len(base) < 2 or base == cleaned:
                return
            item = (base, hint, is_sub)
            if item not in seen:
                seen.add(item)
                candidates.append(item)

        # 1. 末尾纯数字季号：好搭档2 / 恋爱兄妹2 / 忙忙碌碌寻宝藏2（仅 2..20，且前缀不以数字结尾防 2026 误拆）
        m_num = re.fullmatch(r"(.+?)\s*([2-9]|1[0-9]|20)", cleaned)
        if m_num and not re.search(r"[0-9]$", m_num.group(1)):
            add(m_num.group(1), int(m_num.group(2)), False)

        # 2. 末尾 4 位年份：披荆斩棘2026 / 歌手 2026
        m_yr = re.fullmatch(r"(.+?)\s*(19\d{2}|20\d{2})", cleaned)
        if m_yr:
            add(m_yr.group(1), None, False)

        # 3. 末尾 年番N / 第X季
        m_nf = re.fullmatch(r"(.+?)\s*(?:年番\s*\d+|第\s*[一二三四五六七八九十\d]+\s*季)", cleaned)
        if m_nf:
            add(m_nf.group(1), None, False)

        # 4. 副标题分隔符：魔鬼的计谋：死亡重启 / 声生不息·天涯共此时
        m_sub = re.match(r"^([^：:·・]{2,}?)[：:·・].+$", cleaned)
        if m_sub:
            add(m_sub.group(1), None, True)

        return candidates

    def __match_projected_tv_sequel(self, cleaned_title, rss_info, projected):
        """校验 MP 豆瓣→TMDB 投影结果是否精确匹配豆瓣续季词条的唯一年份季。"""
        rss_year = str(rss_info.get("year") or "")
        if not projected or projected.type != MediaType.TV or not re.fullmatch(r"\d{4}", rss_year):
            return None
        proj_keys = {self.__title_key(name) for name in (projected.title, projected.original_title) if name}
        catalog = self.__season_catalog(projected)
        for base_title, season_hint, _ in self.__tv_sequel_candidates(cleaned_title):
            if self.__title_key(base_title) not in proj_keys:
                continue
            matched_seasons = [
                s for s, info in catalog.items()
                if s > 0 and info.get("episodes", 0) > 0 and info.get("year") == rss_year
                and (season_hint is None or s == season_hint)
            ]
            if len(matched_seasons) == 1:
                return matched_seasons[0]
        return None

    def __resolve_tv_sequel_tmdb(self, cleaned_title, rss_info, douban_media, *, cache=True):
        """当常规识别与投影未命中 TMDB 时，按续季/副标题拆解并严格校验唯一年份季。"""
        rss_year = str(rss_info.get("year") or "")
        if not re.fullmatch(r"\d{4}", rss_year):
            return None
        douban_ep_count = None
        if douban_media is not None:
            db_catalog = self.__season_catalog(douban_media)
            pos_eps = [info["episodes"] for s, info in db_catalog.items() if s > 0 and info.get("episodes", 0) > 0]
            if len(pos_eps) == 1:
                douban_ep_count = pos_eps[0]

        for base_title, season_hint, is_subtitle_split in self.__tv_sequel_candidates(cleaned_title):
            base_key = self.__title_key(base_title)
            query = MetaInfo(base_title, mtype=MediaType.TV)
            query.name = base_title
            query.begin_season = None
            query.year = None
            query.type = MediaType.TV
            raw_hits = self.mediachain.search_medias(meta=query, media_source=(MediaSource.TMDB,)) or []
            exact_ids = []
            sibling_ids = []
            seen_ids = set()
            for item in raw_hits:
                if item.type != MediaType.TV:
                    continue
                src, mid = resolve_media_identity(media=item)
                if src != MediaSource.TMDB or not mid or mid in seen_ids:
                    continue
                seen_ids.add(mid)
                item_keys = {self.__title_key(n) for n in (item.title, item.original_title) if n}
                if base_key in item_keys:
                    exact_ids.append(mid)
                elif is_subtitle_split and any(k.startswith(base_key) and len(k) > len(base_key) for k in item_keys):
                    sibling_ids.append(mid)

            matched = []
            for mid in exact_ids[:5]:
                detail = self.mediachain.recognize_media(
                    mtype=MediaType.TV, media_source=MediaSource.TMDB, media_id=mid, cache=cache,
                )
                if not detail or resolve_media_identity(media=detail) != (MediaSource.TMDB, mid):
                    continue
                if detail.type != MediaType.TV:
                    continue
                detail_keys = {self.__title_key(n) for n in (detail.title, detail.original_title) if n}
                if base_key not in detail_keys:
                    continue
                catalog = self.__season_catalog(detail)
                for s, info in catalog.items():
                    if s > 0 and info.get("episodes", 0) > 0 and info.get("year") == rss_year:
                        if season_hint is None or s == season_hint:
                            matched.append((detail, s, info["episodes"]))

            if len(matched) != 1:
                continue

            winner_detail, winner_season, winner_eps = matched[0]
            if is_subtitle_split and sibling_ids:
                sibling_year_eps = []
                for sib_id in sibling_ids[:3]:
                    sib = self.mediachain.recognize_media(
                        mtype=MediaType.TV, media_source=MediaSource.TMDB, media_id=sib_id, cache=cache,
                    )
                    if not sib or resolve_media_identity(media=sib) != (MediaSource.TMDB, sib_id):
                        continue
                    sib_cat = self.__season_catalog(sib)
                    for s, info in sib_cat.items():
                        if s > 0 and info.get("episodes", 0) > 0 and info.get("year") == rss_year:
                            sibling_year_eps.append(info["episodes"])
                if sibling_year_eps:
                    # 存在同年衍生季（如 奔跑吧 vs 奔跑吧·特别篇、魔鬼的计谋 vs B计划）时，必须由豆瓣集数唯一佐证。
                    if douban_ep_count is None or winner_eps != douban_ep_count or douban_ep_count in sibling_year_eps:
                        continue
            logger.info(
                f"豆瓣续季词条 {cleaned_title} ({rss_year}) 已精准映射至 TMDB:{winner_detail.media_id} "
                f"{winner_detail.title} 第 {winner_season} 季"
            )
            return winner_detail, winner_season
        return None

    def __identify_rss_media(self, rss_info, meta, inferred_type, *, cache=True):
        title = self.__clean_title(rss_info["title"], inferred_type)
        season = meta.begin_season
        # BBC's Blue Planet III is a separate TMDB series, with six episodes in S01.
        if (inferred_type == MediaType.TV and season == 3 and str(rss_info.get("year")) == "2026"
                and self.__title_key(meta.name) == "蓝色星球"):
            target = self.mediachain.recognize_media(
                mtype=MediaType.TV, media_source=MediaSource.TMDB, media_id="208929", cache=cache,
            )
            if (target and resolve_media_identity(media=target) == (MediaSource.TMDB, "208929")
                    and self.__title_key(target.original_title) == "blueplanetiii"
                    and self.__season_catalog(target).get(1, {}).get("episodes")):
                remapped = copy(meta)
                remapped.begin_season = 1
                problem = self.__recognition_problem(
                    rss_info, remapped, inferred_type, target, self.__season_catalog(target)
                )
                if problem is None:
                    return target, 1, True, None

        recognized = self.mediachain.recognize_media(meta=meta, mtype=inferred_type, cache=cache)
        problem = None
        if recognized:
            problem = self.__recognition_problem(
                rss_info, meta, inferred_type, recognized, self.__season_catalog(recognized)
            )
            if problem is None and resolve_media_identity(media=recognized)[0] == MediaSource.TMDB:
                return recognized, season, False, None

        # The catalog adds the requested season to every displayed search result.
        # Search with a literal name and no season, then verify the chosen ID's detail.
        query = copy(meta)
        query.begin_season = None
        query.year = None
        query.name = meta.name if season is not None else title
        title_keys = {self.__title_key(title)}
        if season is not None:
            title_keys.add(self.__title_key(meta.name))
        expected_douban_id = self.__positive_id(rss_info.get("doubanid"))
        matches = {}
        for candidate in self.mediachain.search_medias(
            meta=query, media_source=(MediaSource.TMDB, MediaSource.Douban)
        ) or []:
            if inferred_type and candidate.type != inferred_type:
                continue
            source, media_id = resolve_media_identity(media=candidate)
            if not source or not media_id:
                continue
            if source == MediaSource.Douban and expected_douban_id and media_id != expected_douban_id:
                continue
            if not title_keys.intersection(self.__title_key(name) for name in
                                           (candidate.title, candidate.original_title)):
                continue
            matches[(source, media_id)] = candidate.type
        if expected_douban_id and inferred_type:
            matches[(MediaSource.Douban, expected_douban_id)] = inferred_type

        for source in (MediaSource.TMDB, MediaSource.Douban):
            verified = []
            for (candidate_source, media_id), mtype in matches.items():
                if candidate_source != source:
                    continue
                candidate = self.mediachain.recognize_media(
                    mtype=mtype, media_source=source, media_id=media_id, cache=cache,
                )
                if not candidate or resolve_media_identity(media=candidate) != (source, media_id):
                    continue
                if not title_keys.intersection(self.__title_key(name) for name in
                                               (candidate.title, candidate.original_title)):
                    continue
                if self.__recognition_problem(rss_info, meta, inferred_type, candidate,
                                              self.__season_catalog(candidate)) is None:
                    verified.append(candidate)
            if len(verified) == 1:
                candidate = verified[0]
                if (source == MediaSource.Douban and
                        getattr(settings, "RECOGNIZE_SOURCE", None) == MediaSource.TMDB.value):
                    _, douban_id = resolve_media_identity(media=candidate)
                    projection = self.mediachain.convert_media_identity(
                        target_source=MediaSource.TMDB, media_source=source, media_id=douban_id,
                        mtype=candidate.type, season=season,
                    )
                    if projection and projection.get("id"):
                        projected = self.mediachain.recognize_media(
                            mtype=candidate.type, media_source=MediaSource.TMDB,
                            media_id=str(projection["id"]), cache=cache,
                        )
                        if projected and (
                            title_keys.intersection(
                                self.__title_key(name) for name in (projected.title, projected.original_title)
                            )
                            and self.__recognition_problem(
                                rss_info, meta, inferred_type, projected, self.__season_catalog(projected)
                            ) is None
                        ):
                            return projected, season, False, None
                        if projected and candidate.type == MediaType.TV:
                            matched_season = self.__match_projected_tv_sequel(title, rss_info, projected)
                            if matched_season is not None:
                                return projected, matched_season, True, None
                        if candidate.type == MediaType.TV:
                            sequel_match = self.__resolve_tv_sequel_tmdb(title, rss_info, candidate, cache=cache)
                            if sequel_match is not None:
                                return sequel_match[0], sequel_match[1], True, None
                        if self._require_tmdb:
                            return candidate, season, False, (Status.IDENTITY_MISMATCH, self._tmdb_wait_message)
                        return candidate, season, False, (
                            Status.IDENTITY_MISMATCH, "豆瓣条目与 MP 换算出的 TMDB 作品不一致，暂缓订阅"
                        )
                if source == MediaSource.Douban and candidate.type == MediaType.TV:
                    sequel_match = self.__resolve_tv_sequel_tmdb(title, rss_info, candidate, cache=cache)
                    if sequel_match is not None:
                        return sequel_match[0], sequel_match[1], True, None
                if source == MediaSource.Douban and self._require_tmdb:
                    return candidate, season, False, (Status.IDENTITY_MISMATCH, self._tmdb_wait_message)
                return candidate, season, False, None
            if len(verified) > 1:
                return verified[0], season, False, (
                    Status.IDENTITY_MISMATCH, "有多个标题、年份和季度均匹配的条目，暂缓订阅"
                )
        if inferred_type == MediaType.TV:
            sequel_match = self.__resolve_tv_sequel_tmdb(title, rss_info, None, cache=cache)
            if sequel_match is not None:
                return sequel_match[0], sequel_match[1], True, None
        if recognized and problem is None:
            if self._require_tmdb and resolve_media_identity(media=recognized)[0] != MediaSource.TMDB:
                problem = (Status.IDENTITY_MISMATCH, self._tmdb_wait_message)
            else:
                problem = (Status.IDENTITY_MISMATCH, "未核实 RSS 与媒体目录的作品身份，暂缓订阅")
        return recognized, season, False, problem

    @classmethod
    def __verified_episode_total(cls, mediainfo, season):
        # WeTV lists the main programme as two parts, alongside separate trailers.
        if (season == 1 and resolve_media_identity(media=mediainfo) == (MediaSource.Douban, "39004014")
                and cls.__title_key(mediainfo.title) == "兰香如故·花胜秋宴"
                and str(mediainfo.year) == "2026" and mediainfo.type == MediaType.TV):
            return 2
        return None

    @classmethod
    def __season_catalog(cls, mediainfo):
        """采用 MP 的实际季度元数据，保留零集季度以便后续单独重试。"""
        catalog = {}
        for item in getattr(mediainfo, "season_info", None) or []:
            season = item.get("season_number")
            if isinstance(season, bool) or not str(season).isdigit():
                continue
            count = item.get("episode_count")
            catalog[int(season)] = {
                "episodes": count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 0,
                "year": str(item.get("air_date") or "")[:4],
            }
        for season, episodes in (getattr(mediainfo, "seasons", None) or {}).items():
            if isinstance(season, bool) or not str(season).isdigit():
                continue
            entry = catalog.setdefault(int(season), {"episodes": 0, "year": ""})
            if isinstance(episodes, (list, tuple)) and episodes:
                entry["episodes"] = len(episodes)
        for season, year in (getattr(mediainfo, "season_years", None) or {}).items():
            if not isinstance(season, bool) and str(season).isdigit() and int(season) in catalog:
                catalog[int(season)]["year"] = str(year or "")
        if not catalog.get(1, {}).get("episodes"):
            episodes = cls.__verified_episode_total(mediainfo, 1)
            if episodes:
                catalog[1] = {"episodes": episodes, "year": str(mediainfo.year)}
        return catalog

    @classmethod
    def __recognition_problem(cls, rss_info, meta, inferred_type, mediainfo, seasons_info):
        if mediainfo.type not in (MediaType.MOVIE, MediaType.TV):
            return Status.IDENTITY_MISMATCH, "MP未返回明确的电影或电视剧类型"
        source, media_id = resolve_media_identity(media=mediainfo)
        if source not in (MediaSource.TMDB, MediaSource.Douban) or not cls.__positive_id(media_id):
            return Status.IDENTITY_MISMATCH, "MP 未返回有效的 TMDB 或豆瓣作品身份，暂缓订阅"
        if inferred_type and inferred_type != mediainfo.type:
            return Status.IDENTITY_MISMATCH, f"RSS指定{inferred_type.value}，MP识别为{mediainfo.type.value}，请检查来源类型或标题"
        if meta.begin_season is not None:
            if mediainfo.type != MediaType.TV:
                return Status.IDENTITY_MISMATCH, "标题包含明确季号，但MP识别为电影"
            if meta.begin_season not in seasons_info:
                return Status.SEASON_UNKNOWN, f"MP元数据中尚无第 {meta.begin_season} 季，暂缓订阅"
        rss_year = str(rss_info.get("year") or "")
        media_year = str(mediainfo.year or "")
        if re.fullmatch(r"\d{4}", rss_year) and re.fullmatch(r"\d{4}", media_year):
            years = {media_year}
            if mediainfo.type == MediaType.TV:
                season = meta.begin_season if meta.begin_season is not None else 1
                if seasons_info.get(season, {}).get("year"):
                    years.add(seasons_info[season]["year"])
            if rss_year not in years:
                return Status.IDENTITY_MISMATCH, f"RSS年份 {rss_year} 与MP作品/目标季度年份 {'、'.join(sorted(years))} 不一致，请核对后重新处理"
        return None

    @classmethod
    def __summarize(cls, payload):
        results = list(payload.get("season_results", {}).values())
        if not results:
            return
        statuses = [result["status"] for result in results]
        success = sum(status in cls._successful_statuses for status in statuses)
        failed = sum(status in cls._retryable_statuses for status in statuses)
        skipped = len(results) - success - failed
        if success == len(results):
            if Status.SUBSCRIPTION_ADDED.value in statuses:
                status = Status.SUBSCRIPTION_ADDED.value
            elif Status.SUBSCRIPTION_EXISTS.value in statuses:
                status = Status.SUBSCRIPTION_EXISTS.value
            else:
                status = Status.MEDIA_EXISTS.value
        elif success:
            status = Status.PARTIAL_SUCCESS.value
        elif len(set(statuses)) == 1:
            status = statuses[0]
        else:
            status = Status.SUBSCRIPTION_FAILED.value
        unit = "季" if payload.get("type") == MediaType.TV.value else "项"
        payload.update(status=status, summary=f"成功 {success} {unit}，失败 {failed} {unit}，跳过 {skipped} {unit}")

    def __checke_and_add_subscribe(
        self,
        meta: MetaBase,
        mediainfo: MediaInfo,
        season: int | None,
        save_path,
        *,
        allow_aged_wash: bool = False,
    ) -> Tuple[Status, str]:
        if save_path:
            logger.info(
                f"{mediainfo.title_year} 的自定义保存路径为: {save_path}"
            )

        # 判断上映年份是否符合要求
        is_movie = mediainfo.type == MediaType.MOVIE
        need_year = bool(self._release_year) or (
            is_movie and (self._movie_recent_years > 0 or self._movie_skip_future)
        )
        if need_year and not re.fullmatch(r"\d{4}", str(mediainfo.year or "")):
            return Status.YEAR_UNKNOWN, "MP识别结果缺少有效年份，暂不判断年份条件"
        if need_year:
            media_year = int(mediainfo.year)
            if self._release_year and media_year < int(self._release_year):
                logger.info(
                    f"{mediainfo.title_year} 上映年份: {mediainfo.year}, 不符合要求"
                )
                return Status.YEAR_NOT_MATCH, "上映年份低于设定值"
            if is_movie:
                current_year = current_local_now().year
                if self._movie_recent_years > 0:
                    min_movie_year = current_year - self._movie_recent_years
                    if media_year < min_movie_year:
                        logger.info(
                            f"{mediainfo.title_year} 电影年份 {media_year} 早于近 {self._movie_recent_years} 年窗口（>= {min_movie_year}），跳过"
                        )
                        return Status.YEAR_NOT_MATCH, f"电影年份早于近 {self._movie_recent_years} 年窗口（需 >= {min_movie_year}）"
                if self._movie_skip_future and media_year > current_year:
                    logger.info(
                        f"{mediainfo.title_year} 电影年份 {media_year} 晚于当前年份 {current_year}（未来画饼片），暂不订阅"
                    )
                    return Status.YEAR_NOT_MATCH, f"未来年份电影（{media_year} > {current_year}），暂不订阅"
        # 判断评分是否符合要求
        rating = mediainfo.vote_average
        if self._vote and (isinstance(rating, bool) or not isinstance(rating, (int, float))
                           or not math.isfinite(rating) or not 0 < rating <= 10):
            return Status.RATING_UNKNOWN, "MP识别结果缺少有效评分，暂不判断评分条件"
        if self._vote and rating < self._vote:
            logger.info(
                f"{mediainfo.title_year} 评分: {mediainfo.vote_average}, 不符合要求"
            )
            return Status.RATING_NOT_MATCH, "评分低于设定值"

        # 与 MP V3 add() 的默认季度保持一致，并按本次目标季去重。
        # 全季循环不能复用 RSS 原始季度，也不能修改后续历史所用的 meta。
        if mediainfo.type == MediaType.TV:
            season = season if season is not None else 1
        else:
            season = None
        subscribe_meta = copy(meta)
        subscribe_meta.type = mediainfo.type
        subscribe_meta.begin_season = season
        if self.subscribechain.exists(mediainfo=mediainfo, meta=subscribe_meta):
            logger.info(f"{mediainfo.title_year} 订阅已存在")
            return Status.SUBSCRIPTION_EXISTS, ""

        # V3 通用订阅入口必须携带显式且完整的来源身份对。
        media_source, media_id = resolve_media_identity(media=mediainfo)
        if not media_source or not media_id:
            return Status.SUBSCRIPTION_FAILED, "缺少有效媒体来源身份，未创建订阅"
        if self._require_tmdb and media_source != MediaSource.TMDB:
            return Status.IDENTITY_MISMATCH, self._tmdb_wait_message

        # MP V3：best_version=1 开启洗版，best_version_full=0 使用分集洗版。
        # 两个字段显式传整数，避免继承全集洗版默认值及数据库布尔类型问题。
        # The Douban detail title may itself carry a season suffix.
        title_meta = MetaInfo(mediainfo.title, mtype=mediainfo.type)
        subscription_title = (title_meta.name if mediainfo.type == MediaType.TV and
                              title_meta.begin_season is not None else mediainfo.title)
        episode_total = self.__verified_episode_total(mediainfo, season)
        episode_options = {"total_episode": episode_total} if episode_total and not (
            getattr(mediainfo, "seasons", None) or {}
        ).get(season) and not any(
            row.get("season_number") == season and row.get("episode_count")
            for row in getattr(mediainfo, "season_info", None) or []
        ) else {}
        strm_roots = parse_strm_roots(self._strm_roots, allow_default=bool(self._enabled))
        baseline = None
        verified_missing = None
        today = current_local_now().date()
        if self._seed_library_baseline and (strm_roots or self._task_work_index is not None):
            inferred_total = episode_total
            if mediainfo.type == MediaType.TV and not inferred_total:
                inferred_total = self.__season_catalog(mediainfo).get(season, {}).get("episodes")
            pseudo_sub = SimpleNamespace(
                type=mediainfo.type.value,
                media_source=media_source.value,
                media_id=str(media_id),
                season=season,
                total_episode=inferred_total,
                start_episode=1,
                episode_group=None,
            )
            try:
                library = MediaServerChain()
                verified_missing = library_missing(pseudo_sub, mediainfo, library, self.mediachain)
                if verified_missing is not None:
                    raw_baseline = infer_library_baseline(
                        self.subscribechain,
                        mediainfo,
                        season=season,
                        total_episode=inferred_total,
                        strm_roots=strm_roots,
                        rule_groups=self._load_default_filter_groups(mediainfo.type),
                        work_index=self._task_work_index,
                    )
                    if raw_baseline:
                        if mediainfo.type == MediaType.MOVIE:
                            if verified_missing == set():
                                baseline = raw_baseline
                        elif raw_baseline.get("episode_priority") is not None:
                            filtered_ep = {
                                ep_k: (0 if int(ep_k) in verified_missing else int(val or 0))
                                for ep_k, val in raw_baseline["episode_priority"].items()
                            }
                            filtered_note = sorted(int(ep_k) for ep_k, val in filtered_ep.items() if val > 0)
                            if filtered_note:
                                filtered_lack = sum(1 for val in filtered_ep.values() if not val)
                                baseline = {
                                    **raw_baseline,
                                    "complete": filtered_lack == 0,
                                    "current_priority": min(filtered_ep.values()) if filtered_lack == 0 else 0,
                                    "episode_priority": filtered_ep,
                                    "note": filtered_note,
                                    "lack_episode": filtered_lack,
                                    "best_score": max(filtered_ep.values()),
                                }
            except Exception as error:
                logger.warning(f"{mediainfo.title_year} 建订前媒体库基线核验失败（{type(error).__name__}），降级继续建订")
                baseline = None
                verified_missing = None
            if (
                baseline
                and verified_missing == set()
                and baseline.get("complete")
            ):
                prio = int(baseline.get("current_priority") or 0)
                wash_mode = "movie_wash_days" if mediainfo.type == MediaType.MOVIE else "episode_wash_days"
                wash_limit = self._wash_days.get(wash_mode, WASH_DAYS[wash_mode])
                can_skip_aged = (not allow_aged_wash) and prio > 1 and wash_limit > 0
                if prio == 100 or can_skip_aged:
                    try:
                        finished_on = release_finished_on(pseudo_sub, mediainfo, self.mediachain, today)
                    except Exception as error:
                        logger.warning(f"{mediainfo.title_year} 建订前完结日期核验失败（{type(error).__name__}），降级继续建订")
                        finished_on = None
                    if finished_on is not None:
                        if prio == 100:
                            logger.info(f"{mediainfo.title_year} 媒体库已存在最高优先级完整版本，跳过洗版订阅")
                            return Status.MEDIA_EXISTS, "媒体库已存在最高优先级版本"
                        if can_skip_aged and library_wash_window_expired(finished_on, wash_limit, today):
                            logger.info(
                                f"{mediainfo.title_year} 媒体库已完整存在合规版本且完结于 {finished_on.isoformat()}（已超 {wash_limit} 天洗版期），跳过重复洗版订阅"
                            )
                            return Status.MEDIA_EXISTS, "媒体库已存在完结版本，超过洗版期跳过"
        target_save_path = save_path
        if self._smart_pool_routing and mediainfo.type == MediaType.TV:
            target_save_path = resolve_optimal_save_path(
                save_path,
                mediainfo,
                self.mediachain,
                season=season,
                today=today,
                strm_roots=strm_roots,
                main_tv_path=self._main_tv_save_path,
                updating_tv_path=self._updating_tv_save_path,
                work_index=self._task_work_index,
                allow_host_discovery=bool(self._enabled),
            )
        baseline_options: Dict[str, Any] = {}
        if baseline:
            baseline_options["current_priority"] = baseline["current_priority"]
            if mediainfo.type == MediaType.TV and baseline.get("episode_priority") is not None:
                baseline_options["episode_priority"] = baseline["episode_priority"]
                baseline_options["note"] = baseline["note"]
                baseline_options["lack_episode"] = baseline["lack_episode"]
        subscribe_id, message = self.subscribechain.add(
            title=subscription_title,
            year=mediainfo.year,
            mtype=mediainfo.type,
            media_source=media_source,
            media_id=str(media_id),
            season=season,
            exist_ok=True,
            username=self._subscription_owner,
            save_path=target_save_path,
            best_version=1,
            best_version_full=0,
            **episode_options,
            **baseline_options,
        )
        if subscribe_id and baseline and message != "订阅已存在":
            try:
                created = None
                repo = getattr(self.subscribechain, "subscription_repository", None)
                if repo is not None and hasattr(repo, "get"):
                    created = repo.get(subscribe_id)
                if created is not None:
                    backfill_subscription_baseline(
                        self.subscribechain,
                        created,
                        baseline,
                        self._subscription_owner,
                        missing=verified_missing,
                        require_library_verified=True,
                    )
            except Exception as error:
                logger.warning(f"豆瓣订阅 {subscribe_id} 建订后基线同步失败（{type(error).__name__}），等待巡检补齐")
        if not subscribe_id:
            if mediainfo.type == MediaType.TV and (
                message == "媒体信息中没有季集信息" or message == f"未获取到第 {season} 季的总集数"
            ):
                return Status.SEASON_UNKNOWN, message
            logger.error(f"{mediainfo.title_year} 添加洗版订阅失败: {message}")
            return Status.SUBSCRIPTION_FAILED, str(message or "MP未返回订阅ID")
        if message == "订阅已存在":
            return Status.SUBSCRIPTION_EXISTS, ""
        if season is not None:
            logger.info(f"已添加分集洗版订阅: {mediainfo.title_year} 第 {season} 季")
        else:
            logger.info(f"已添加洗版订阅: {mediainfo.title_year}")
        return Status.SUBSCRIPTION_ADDED, ""

    def __request_rss(self, addr):
        # RequestUtils 不传 Session 时没有内部重试，最多三次、每次超时 20 秒。
        # V3 宿主用 PROXY_HOST 表达系统代理；仅在插件开启代理时传递。
        proxies = None
        if self._proxy and getattr(settings, "PROXY_HOST", None):
            proxy_url = str(settings.PROXY_HOST)
            proxies = {"http": proxy_url, "https": proxy_url}
        client = RequestUtils(timeout=20, **({"proxies": proxies} if proxies else {}))
        for attempt in range(3):
            if self._event.is_set():
                return None
            retry_after = None
            try:
                response = client.get_res(addr, raise_exception=True)
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError,
                    requests.exceptions.ChunkedEncodingError):
                response = None
            except requests.exceptions.RequestException as error:
                logger.warn(f"RSS请求无法完成：{type(error).__name__}")
                return None
            if response is not None:
                status = response.status_code
                if 200 <= status < 300:
                    return response
                retry_after = response.headers.get("Retry-After")
                response.close()
                if status not in (408, 429) and not 500 <= status < 600:
                    logger.warn(f"RSS返回 HTTP {status}，本轮不重试")
                    return None
                logger.warn(f"RSS返回 HTTP {status}，第 {attempt + 1}/3 次请求失败")
            if attempt == 2:
                break
            delay = (2, 5)[attempt]
            if retry_after:
                # 长限流或日期形式留待下次刷新，避免提前重试和长时间占用任务。
                if not str(retry_after).isdigit() or int(retry_after) > 30:
                    logger.warn("RSS要求稍后再试，结束本轮请求，等待下次刷新")
                    return None
                delay = max(delay, int(retry_after))
            if self._event.wait(delay):
                return None
        logger.warn("RSS连续三次请求失败，等待下次刷新")
        return None

    @classmethod
    def __douban_subject_id(cls, link):
        try:
            url = urlsplit(str(link or ""))
            if url.scheme not in ("http", "https") or url.hostname not in ("movie.douban.com", "www.douban.com", "douban.com"):
                return None
            match = re.fullmatch(r"/(?:subject|doubanapp/dispatch/(?:movie|tv))/([0-9]+)/?", url.path)
            return cls.__positive_id(match[1]) if match else None
        except ValueError:
            return None

    def __get_rss_info(self, addr) -> List[RssInfo]:
        """
        获取RSS
        """
        try:
            ret = self.__request_rss(addr)
            if ret is None:
                return []
            try:
                ret_xml = ret.text
            finally:
                ret.close()
            ret_array: List[RssInfo] = []

            # 解析XML
            dom_tree = xml.dom.minidom.parseString(ret_xml)
            rootNode = dom_tree.documentElement
            if rootNode is None:
                return []
            items = rootNode.getElementsByTagName("item")
            for item in items:
                try:
                    # 标题
                    title = DomUtils.tag_value(item, "title", default="")
                    # 链接
                    link = DomUtils.tag_value(item, "link", default="")
                    if not title and not link:
                        logger.warn("条目标题和链接均为空，无法处理")
                        continue

                    # 豆瓣ID
                    doubanid = self.__douban_subject_id(link)

                    # 年份
                    year = DomUtils.tag_value(item, "year", default="")
                    if not year:
                        # 年份
                        description = DomUtils.tag_value(
                            item, "description", default=""
                        )
                        # 删除 '评价数' 到第一个 '<br>' 之间的字符串
                        description = re.sub(
                            r"评价数.*?<br>", "", str(description) or ""
                        )
                        # 删除所有 <img> 标签及其内容
                        description = re.sub(r"<img.*?>", "", description)
                        # 匹配4位独立数字1900-2099年
                        found_year = re.findall(
                            r"\b(19\d{2}|20\d{2})\b", description
                        )
                        year = found_year[0] if found_year else None

                    # 类型
                    mtype = DomUtils.tag_value(item, "type", default="")

                    rss_info: RssInfo = {
                        "title": str(title),
                        "link": str(link),
                        "mtype": str(mtype),
                        "year": str(year) if year else None,
                        "doubanid": str(doubanid) if doubanid else None,
                    }
                    season = DomUtils.tag_value(item, "season", default="").strip()
                    if re.fullmatch(r"[0-9]{1,3}", season):
                        rss_info["season"] = int(season)
                    # 返回对象
                    ret_array.append(rss_info)

                except Exception as e1:
                    logger.error("解析RSS条目失败：" + str(e1))
                    continue
            return ret_array
        except Exception as e:
            logger.error("获取RSS失败：" + str(e))
            return []


    @staticmethod
    def __parse_rss_config(config_line: str) -> tuple[str, str | None]:
        """
        解析RSS配置行,支持URL@@TYPE格式

        格式:
        - URL@@TV   -> (URL, 'TV')
        - URL@@Movie -> (URL, 'Movie')
        - URL       -> (URL, None)  # 向后兼容

        示例:
        - http://rss@@TV -> ('http://rss', 'TV')
        - http://rss     -> ('http://rss', None)
        """
        if not config_line:
            return '', None

        config_line = config_line.strip()

        # 检查是否包含@@分隔符
        if '@@' in config_line:
            parts = config_line.split('@@', 1)
            url = parts[0].strip()
            rss_type = parts[1].strip() if len(parts) > 1 else None
            return url, rss_type
        else:
            # 向后兼容,无类型标记
            return config_line, None

    @staticmethod
    def __get_info_addr(
        addr: str,
    ) -> Dict[str, Dict[str, str] | str | None]:
        # ) -> Dict[str, Dict[str, str] | str | None]:
        subscription_type = None

        # 提取分号分割的链接和保存地址
        if ";" not in addr:
            return {
                "addr": addr,
                "customize_save_paths": None,
                "subscription_type": None,
            }
        else:
            logger.debug("分割订阅地址")
            str_list: List[str] = addr.split(";")
            addr = str_list[0]
            customize_save_info = str_list[1] if len(str_list) > 1 else ""
            if len(str_list) > 2:
                subscription_type = str_list[2]

            logger.debug(f"addr: {addr}")
            logger.debug(f"customize_save_info: {customize_save_info}")
            logger.debug(f"subscription_type: {subscription_type}")

            if "#" in customize_save_info:
                customize_save_info_list = customize_save_info.split("#")

                logger.debug(
                    f"customize_save_info_list: {customize_save_info_list}"
                )

                customize_save_path_movie = customize_save_info_list[0]
                customize_save_path_tv = customize_save_info_list[1]
                customize_save_path_anime = (
                    customize_save_info_list[2]
                    if len(customize_save_info_list) > 2
                    else customize_save_path_tv
                )

                logger.debug(
                    f"订阅链接 {addr} 的自定义保存路径为: "
                    f"电影:{customize_save_path_movie}, "
                    f"电视剧: {customize_save_path_tv}, "
                    f"动漫: {customize_save_path_anime}"
                )

            else:
                customize_save_path_movie = customize_save_info
                customize_save_path_tv = customize_save_info
                customize_save_path_anime = customize_save_info

                logger.debug(
                    f"订阅链接 {addr} 的自定义保存路径为: {customize_save_info}"
                )

            if (
                subscription_type
                and subscription_type.startswith("@")
                and subscription_type.endswith("@")
            ):
                subscription_type = subscription_type.strip("@")
                logger.info(
                    f"订阅链接 {addr} 的订阅类型为: {subscription_type}"
                )

            customize_save_paths = {
                "movie": customize_save_path_movie,
                "tv": customize_save_path_tv,
                "anime": customize_save_path_anime,
            }
            return {
                "addr": addr,
                "customize_save_paths": customize_save_paths,
                "subscription_type": subscription_type,
            }

    @staticmethod
    def __clean_title(title: str, mtype=None) -> str:
        """清理不可见格式字符与空白；明确季号交给 MP 解析，数字片名不推断成续季。"""
        if not title:
            return title
        cleaned = "".join(ch for ch in title if unicodedata.category(ch) != "Cf")
        return " ".join(cleaned.split())

    @staticmethod
    def __get_history_unrecognized_payload(
        title: str,
        unique: str,
        year: str | None = None,
        doubanid: str | None = None,
    ) -> HistoryPayload:
        """
        获取历史记录
        """
        history_payload: HistoryPayload = {
            "title": title,
            "unique": unique,
            "status": Status.UNRECOGNIZED.value,
            "type": MediaType.UNKNOWN.value,
            "year": year or "0",
            "poster": None,
            "overview": "",
            "tmdbid": "0",
            "doubanid": doubanid or "0",
            "time": datetime.datetime.now(
                tz=pytz.timezone(settings.TZ)
            ).strftime("%m-%d %H:%M"),
            "time_full": datetime.datetime.now(
                tz=pytz.timezone(settings.TZ)
            ).strftime("%Y-%m-%d %H:%M:%S"),
            "vote": 0.0,
        }
        return history_payload

    def __get_migrate_info(self, migrate_url: str):
        """
        从原MP API URL获取信息
        """
        logger.info("开始从原MP获取插件数据")

        try:
            res = RequestUtils(headers={"X-API-KEY": self._migrate_api_token}).request(method="get", url=migrate_url)
            if not res:
                logger.error(
                    "没有获取到原MP信息，检查原MP地址和API Token是否正确，检查浏览器打开【请求URL】查看是能获取到数据"
                )
                if self._migrate_once:
                    logger.error(
                        f"{self._msg_migrate_install}。{self._msg_install}"
                    )
                return None
            res.raise_for_status()  # 检查响应状态码，如果不是 2xx，会抛出 HTTPError 异常
            resData = res.json()

            # V3 plugin migration endpoints use the standard envelope; unwrap only
            # at this HTTP boundary, while still accepting legacy V2 raw payloads.
            if isinstance(resData, dict) and set(resData) == {"success", "message", "data"}:
                if not resData.get("success"):
                    logger.error(f"获取原MP信息失败：{resData.get('message', '')}")
                    return None
                resData = resData.get("data")

            if isinstance(resData, dict):
                if resData.get("success", "") is False:
                    logger.error(
                        f"获取原MP信息失败：{resData.get('message', '')}"
                    )
                    return None

                if resData.get("detail", "") == "Not Found":
                    logger.error("请检查【请求URL】是否能获取到数据")
                    if self._migrate_once:
                        logger.error(
                            f"{self._msg_migrate_install}。{self._msg_install}"
                        )
                    return None

            if isinstance(resData, list) and len(resData) == 0:
                logger.info(f"没有需要添加的迁移信息：{resData}")
                return None

            return resData
        except requests.exceptions.RequestException as err:
            logger.error(f"迁移请求失败：{type(err).__name__}")
        return None

    def __get_migrate_plugin_api_url(self, endpoint: str) -> str:
        """
        获取插件API URL
        """
        # 旧版迁移接口仍校验此参数；宿主认证另外经 X-API-KEY 请求头传递。
        query = urlencode({"migrate_api_token": self._migrate_api_token})
        return f"{self._migrate_from_url.rstrip('/')}/api/v1/plugin/{self._plugin_id}/{endpoint}?{query}"

    def __get_migrate_history(self):
        """
        获取所有迁移历史记录
        """
        url = self.__get_migrate_plugin_api_url("migrate-history")
        return self.__get_migrate_info(url)

    def __get_migrate_config(self):
        """
        获取所有迁移配置
        """
        url = self.__get_migrate_plugin_api_url("migrate-config")
        return self.__get_migrate_info(url)
