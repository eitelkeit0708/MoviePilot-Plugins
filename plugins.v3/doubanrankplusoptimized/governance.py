"""Subscription governance helpers for library baselines, pool routing, and group affinity."""

from collections import Counter, deque
from dataclasses import is_dataclass, replace
import datetime
from email.utils import parsedate_to_datetime
import os
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from app.application.subscription.delete import SubscribeDeletionActor
from app.application.subscription.mutation import SubscriptionActor
from app.application.subscription.priority import (
    get_best_version_target_episodes,
    get_episode_priority,
    prepare_subscribe_progress_fields,
)
from app.schemas.types import MediaSource, MediaType, SystemConfigKey
from app.sdk.logging import logger
from app.sdk.media import MetaInfo, resolve_media_identity
from app.sdk.queries import list_download_history

from .wash import library_missing, release_finished


DEFAULT_STRM_ROOTS = ("/vol2/1000/strm/115/media",)
_MAX_EPISODE_SPAN = 200
_VIDEO_SUFFIXES = (
    ".strm", ".mkv", ".mp4", ".ts", ".m2ts", ".avi", ".mov", ".wmv",
    ".iso", ".flv", ".webm", ".rmvb", ".mpg", ".mpeg", ".m4v", ".vob",
)
_SKIP_EXTRA_DIRS = {
    "extras",
    "featurettes",
    "trailers",
    "backdrops",
    "shorts",
    "other",
    "samples",
    "sample",
    "behind the scenes",
    "deleted scenes",
    "interviews",
}
_SKIP_SAMPLE_RE = re.compile(r"(?<![A-Za-z0-9])(?:sample|trailer)(?![A-Za-z0-9])", re.IGNORECASE)
_SEASON_DIR_RE = re.compile(r"^(?:season\s*\d+|specials)$", re.IGNORECASE)
_FLAT_EP_HINT_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])(?:EP?\d{1,4}|OVA\d*|SP\d*)(?![A-Za-z0-9])|第\s*\d{1,4}\s*[集话話]|\s-\s*\d{2,3}(?![A-Za-z0-9]))",
    re.IGNORECASE,
)
_OMITTED_EP_STOP = r"(?![A-Za-z0-9%]|\.\d{1,2}(?![A-Za-z0-9])|[-~]\d|-(?:bit|fps)(?![A-Za-z0-9])|\.(?:bit|fps)(?![A-Za-z0-9]))"
_SEASON_EP_BLOCK_RE = re.compile(
    rf"(?<![A-Za-z0-9])S(\d{{1,3}})"
    rf"((?:E\d{{1,4}}(?:\s*[-~]\s*(?:S\d{{1,3}})?E\d{{1,4}}|[-~]\d{{1,4}}{_OMITTED_EP_STOP})?)+)"
    rf"(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_EPISODE_PAIR_RE = re.compile(
    rf"E(\d{{1,4}})(?:\s*[-~]\s*(?:S(\d{{1,3}}))?E(\d{{1,4}})|[-~](\d{{1,4}}){_OMITTED_EP_STOP})?",
    re.IGNORECASE,
)
_MOVIE_DIR_TOKENS = {
    "movies", "movie", "电影", "欧美电影", "华语电影", "外语电影", "动画电影", "日韩电影",
}
_TV_DIR_TOKENS = {
    "tvshows", "tvshow", "tv", "updatingshows", "series", "电视剧", "剧集",
    "国产剧", "欧美剧", "日韩剧", "日剧", "韩剧", "港台剧", "日漫", "国漫", "日番", "欧美漫", "动画剧集",
    "综艺", "国产综艺", "外语综艺",
}
_IDENTITY_TAG_RE = re.compile(
    r"[\{\[]\s*(?P<source>tmdbid|tmdb|doubanid|douban)\s*[:=\-]\s*(?P<id>\d+)\s*[\}\]]",
    re.IGNORECASE,
)
_BLURAY_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:uhd[\s._-]*)?(?:blu-?ray|bdrip|brrip|bdmv)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_REMUX_RE = re.compile(r"(?<![A-Za-z0-9])remux(?![A-Za-z0-9])", re.IGNORECASE)
_UHD_4K_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:2160p|4k|ultra[\s._-]*hd|uhd)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_DYNAMIC_RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:hdr(?:10\+?|[\s._-]*vivid)?|hlg|dovi|dolby[\s._-]*vision|dv|sdr)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_H265_RE = re.compile(r"(?<![A-Za-z0-9])(?:H\.?265|HEVC)(?![A-Za-z0-9])", re.IGNORECASE)
_H264_RE = re.compile(r"(?<![A-Za-z0-9])(?:H\.?264|AVC)(?![A-Za-z0-9])", re.IGNORECASE)
_GROUP_TRAILING_RE = re.compile(r"(?<!WEB)[-@]([A-Za-z0-9][A-Za-z0-9_&+]{1,31})$", re.IGNORECASE)
_GROUP_TAIL_COMPOUND_RE = re.compile(
    r"[-@]([A-Za-z0-9][A-Za-z0-9_&+]{1,31})(?:([-.])([A-Za-z0-9][A-Za-z0-9_&+]{0,31}))?$",
    re.IGNORECASE,
)
_EPISODE_TOKEN_RE = re.compile(r"^(?:S\d{1,3})?E\d{1,4}$", re.IGNORECASE)
_GROUP_LEADING_BRACKET_RE = re.compile(r"^\s*\[([^\[\]]{2,32})\]")
_NON_GROUP_TOKENS = {
    "H264", "H265", "X264", "X265", "HEVC", "AVC", "AV1", "VP9",
    "10BIT", "8BIT", "12BIT", "BIT",
    "480P", "576P", "720P", "1080P", "1080I", "2160P", "4K", "UHD",
    "HDR", "HDR10", "HDR10+", "HDR10PLUS", "PLUS", "DOVI", "DV", "SDR", "HLG", "VIVID",
    "ATMOS", "TRUEHD", "DDP", "DDP+", "DDP5", "DD", "DD+", "DD5", "AC3", "EAC3",
    "AAC", "FLAC", "DTS", "MA", "HD", "ES", "HR", "EX", "LPCM", "PCM", "OPUS", "MP3",
    "BLURAY", "BLU", "REMUX", "WEBDL", "WEBRIP", "WEB", "HDTV", "DVDRIP", "RIP",
    "HQ", "EDR", "FPS", "24FPS", "25FPS", "30FPS", "50FPS", "60FPS", "120FPS",
    "NF", "AMZN", "DSNP", "PROPER", "REPACK", "INTERNAL", "EXTENDED", "UNRATED", "IMAX",
    "SUB", "MULTI", "DUAL", "AUDIO", "2AUDIO", "3AUDIO",
    "CHS", "CHT", "SC", "TC", "MP4", "MKV", "STRM", "DL", "RAY", "264", "265",
}


def mutation_actor(subscribe: Any, fallback_owner: str = "DoubanRankPlusOptimized"):
    """Build a scoped mutation actor, escalating only for unowned rows."""
    owner = str(getattr(subscribe, "username", None) or "").strip()
    return SubscriptionActor(owner, False) if owner else SubscriptionActor(fallback_owner, True)


def deletion_actor(subscribe: Any, fallback_owner: str = "DoubanRankPlusOptimized"):
    """Build a deletion actor, escalating only for unowned rows."""
    owner = str(getattr(subscribe, "username", None) or "").strip()
    return SubscribeDeletionActor(owner, False) if owner else SubscribeDeletionActor(fallback_owner, True)


def is_unowned_wash_subscription(subscribe: Any) -> bool:
    """Return True for active standard-season wash subscriptions with empty/null owner."""
    if not subscribe:
        return False
    owner = str(getattr(subscribe, "username", None) or "").strip()
    if owner or not getattr(subscribe, "best_version", False):
        return False
    if getattr(subscribe, "state", None) not in ("N", "R", "P"):
        return False
    mtype = getattr(subscribe, "type", None)
    if mtype not in (MediaType.MOVIE.value, MediaType.TV.value):
        return False
    if getattr(subscribe, "episode_group", None):
        return False
    if (getattr(subscribe, "start_episode", None) or 1) != 1:
        return False
    if mtype == MediaType.TV.value:
        if getattr(subscribe, "season", None) is None or (getattr(subscribe, "total_episode", None) or 0) <= 0:
            return False
        source, _ = resolve_media_identity(
            media_source=getattr(subscribe, "media_source", None),
            media_id=getattr(subscribe, "media_id", None),
        )
        if source != MediaSource.TMDB:
            return False
    return True


def normalize_strm_stem_for_rules(filename: str) -> str:
    """Normalize Symedia BluRay H.265/H.264 and untagged 4K UHD Remux labels so MP rules score archives accurately."""
    stem = Path(filename).name
    if stem.lower().endswith(".strm"):
        stem = stem[:-5]
    lowered = stem.lower()
    for suffix in _VIDEO_SUFFIXES:
        if suffix != ".strm" and lowered.endswith(suffix):
            stem = stem[:-len(suffix)]
            break
    if _BLURAY_RE.search(stem) and not _REMUX_RE.search(stem):
        stem = _H265_RE.sub("x265", stem)
        stem = _H264_RE.sub("x264", stem)
    elif _REMUX_RE.search(stem) and _UHD_4K_RE.search(stem) and not _DYNAMIC_RANGE_RE.search(stem):
        stem = _REMUX_RE.sub(r"\g<0>.HDR", stem, count=1)
    return stem


def parse_strm_roots(configured: Optional[str] = None, *, allow_default: bool = True) -> Tuple[Path, ...]:
    """Resolve existing STRM roots from plugin config or default runtime layout."""
    candidates: List[str] = []
    if configured:
        for raw in re.split(r"[\r\n,;]+", str(configured)):
            item = raw.strip()
            if item and item not in candidates:
                candidates.append(item)
    if not candidates and allow_default:
        candidates.extend(DEFAULT_STRM_ROOTS)
    return tuple(Path(path) for path in candidates if Path(path).exists())


def _extract_identity_tags(dirname: str) -> List[Tuple[MediaSource, str]]:
    tags: List[Tuple[MediaSource, str]] = []
    for match in _IDENTITY_TAG_RE.finditer(dirname):
        src = match.group("source").lower()
        source = (
            MediaSource.TMDB
            if src in ("tmdb", "tmdbid")
            else MediaSource.Douban
            if src in ("douban", "doubanid")
            else None
        )
        if source is not None:
            tags.append((source, match.group("id")))
    return tags


def _is_updating_pool_path(path: Path) -> bool:
    parts = {part.lower() for part in path.parts}
    return "updatingshows" in parts


def _relative_parent_parts(work_dir: Path, roots: Iterable[Path] = ()) -> Tuple[str, ...]:
    for root in roots:
        try:
            rel = work_dir.relative_to(root)
            return rel.parts[:-1]
        except ValueError:
            continue
    return work_dir.parts[:-1]


def _classify_work_dir_media_type(work_dir: Path, roots: Iterable[Path] = ()) -> Optional[MediaType]:
    """Classify a `{tmdb-...}` work directory as MOVIE or TV to prevent TMDB namespace collisions."""
    for part in reversed(_relative_parent_parts(work_dir, roots)):
        low = part.strip().casefold()
        if low in _MOVIE_DIR_TOKENS:
            return MediaType.MOVIE
        if low in _TV_DIR_TOKENS:
            return MediaType.TV
    try:
        strm_count = 0
        with os.scandir(work_dir) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if _SEASON_DIR_RE.fullmatch(entry.name.strip()):
                        return MediaType.TV
                elif entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".strm"):
                    stem = Path(entry.name).stem
                    if _SEASON_EP_BLOCK_RE.search(stem) or _FLAT_EP_HINT_RE.search(stem):
                        return MediaType.TV
                    try:
                        if getattr(MetaInfo(stem, mtype=MediaType.TV), "begin_episode", None) is not None:
                            return MediaType.TV
                    except Exception:
                        pass
                    if not _SKIP_SAMPLE_RE.search(stem):
                        strm_count += 1
        if strm_count == 1:
            return MediaType.MOVIE
    except OSError:
        pass
    return None


def _matches_work_dir_media_type(work_dir: Path, mtype: Optional[MediaType], roots: Iterable[Path] = ()) -> bool:
    if mtype is None:
        return True
    detected = _classify_work_dir_media_type(work_dir, roots=roots)
    return detected is None or detected == mtype


def build_strm_work_index(
    strm_roots: Iterable[Path],
    stop_event: Any = None,
) -> Dict[Tuple[MediaSource, str], List[Path]]:
    """Walk pool/category hierarchy once to index `(media_source, media_id) -> [work_dirs]`."""
    index: Dict[Tuple[MediaSource, str], List[Path]] = {}
    for root in strm_roots:
        if stop_event is not None and stop_event.is_set():
            break
        if not root.exists() or not root.is_dir():
            continue
        root_is_tupei = any(part.casefold() == "tupei" for part in root.parts)
        queue: deque[Tuple[Path, int]] = deque([(root, 0)])
        while queue:
            if stop_event is not None and stop_event.is_set():
                return index
            current, depth = queue.popleft()
            try:
                with os.scandir(current) as entries:
                    subdirs = sorted(
                        (
                            Path(entry.path)
                            for entry in entries
                            if entry.is_dir(follow_symlinks=False) and not entry.name.startswith(".")
                        ),
                        key=lambda p: p.name,
                    )
            except OSError:
                continue
            for subdir in subdirs:
                low = subdir.name.casefold()
                if low.startswith("dedup_backup") or (not root_is_tupei and low == "tupei"):
                    continue
                tags = _extract_identity_tags(subdir.name)
                if tags:
                    for key in tags:
                        index.setdefault(key, []).append(subdir)
                    # Do not descend inside a work folder once it is identified.
                    continue
                if depth < 3:
                    queue.append((subdir, depth + 1))
    return index


def locate_library_work_dirs(
    strm_roots: Iterable[Path],
    media_source: Optional[MediaSource],
    media_id: Optional[str],
    work_index: Optional[Dict[Tuple[MediaSource, str], List[Path]]] = None,
    *,
    mtype: Optional[MediaType] = None,
) -> List[Path]:
    """Find STRM work directories matching the source-aware identity tag (and optional media type)."""
    if not media_source or not media_id:
        return []
    roots = tuple(strm_roots)
    key = (media_source, str(media_id))
    if work_index is not None:
        return [d for d in work_index.get(key, ()) if _matches_work_dir_media_type(d, mtype, roots=roots)]
    matched: List[Path] = []
    for root in roots:
        if not root.exists() or not root.is_dir():
            continue
        root_is_tupei = any(part.casefold() == "tupei" for part in root.parts)
        queue: deque[Tuple[Path, int]] = deque([(root, 0)])
        while queue:
            current, depth = queue.popleft()
            try:
                with os.scandir(current) as entries:
                    subdirs = sorted(
                        (
                            Path(entry.path)
                            for entry in entries
                            if entry.is_dir(follow_symlinks=False) and not entry.name.startswith(".")
                        ),
                        key=lambda p: p.name,
                    )
            except OSError:
                continue
            for subdir in subdirs:
                low = subdir.name.casefold()
                if low.startswith("dedup_backup") or (not root_is_tupei and low == "tupei"):
                    continue
                tags = _extract_identity_tags(subdir.name)
                if tags:
                    if key in tags and _matches_work_dir_media_type(subdir, mtype, roots=(root,)):
                        matched.append(subdir)
                    # Prune search below any tagged work directory.
                    continue
                if depth < 3:
                    queue.append((subdir, depth + 1))
    return matched


def _is_ignored_strm_path(work_dir: Path, path: Path, mtype: MediaType, target_season: Optional[int]) -> bool:
    rel_parts = path.relative_to(work_dir).parts[:-1]
    for part in rel_parts:
        low = part.strip().lower()
        if low in _SKIP_EXTRA_DIRS:
            return True
        if mtype == MediaType.TV and target_season != 0 and (low == "specials" or re.fullmatch(r"season\s*0+", low)):
            return True
    return bool(_SKIP_SAMPLE_RE.search(path.stem))


def _collect_strm_files(work_dir: Path, mtype: MediaType, season: Optional[int]) -> Dict[int, List[Path]]:
    """Map episode number (0 for movie) -> list of matching .strm file paths."""
    result: Dict[int, List[Path]] = {}
    target_season = (1 if season is None else int(season)) if mtype == MediaType.TV else None
    try:
        files = [
            path
            for path in sorted(work_dir.rglob("*.strm"))
            if not _is_ignored_strm_path(work_dir, path, mtype, target_season)
        ]
    except OSError:
        return result
    if mtype == MediaType.MOVIE:
        if files:
            result[0] = files
        return result
    for path in files:
        matches = list(_SEASON_EP_BLOCK_RE.finditer(path.stem))
        if matches:
            for block in matches:
                block_season = int(block.group(1))
                for ep_match in _EPISODE_PAIR_RE.finditer(block.group(2)):
                    first = int(ep_match.group(1))
                    end_season = ep_match.group(2)
                    explicit_last = ep_match.group(3)
                    omitted_last = ep_match.group(4)
                    if explicit_last is not None and end_season is not None and int(end_season) != block_season:
                        if block_season == target_season:
                            result.setdefault(first, []).append(path)
                        if int(end_season) == target_season:
                            result.setdefault(int(explicit_last), []).append(path)
                        continue
                    if block_season != target_season:
                        continue
                    if explicit_last is not None:
                        last = int(explicit_last)
                        span = range(first, last + 1) if first <= last <= first + _MAX_EPISODE_SPAN else (first,)
                    elif omitted_last is not None:
                        last = int(omitted_last)
                        span = range(first, last + 1) if first < last <= first + _MAX_EPISODE_SPAN else (first,)
                    else:
                        span = (first,)
                    for episode in span:
                        result.setdefault(episode, []).append(path)
            continue
        meta = MetaInfo(path.stem, mtype=MediaType.TV)
        if meta.begin_season != target_season:
            continue
        episodes = list(getattr(meta, "episode_list", None) or ())
        if episodes and len(episodes) <= _MAX_EPISODE_SPAN + 1:
            for episode in episodes:
                result.setdefault(int(episode), []).append(path)
        else:
            start_ep = getattr(meta, "begin_episode", None)
            end_ep = getattr(meta, "end_episode", None) or start_ep
            if start_ep is not None and end_ep is not None and int(start_ep) <= int(end_ep) <= int(start_ep) + _MAX_EPISODE_SPAN:
                for episode in range(int(start_ep), int(end_ep) + 1):
                    result.setdefault(episode, []).append(path)
    return result


def _load_best_version_rule_groups(subscribe_chain: Any) -> List[str]:
    cfg = getattr(subscribe_chain, "systemconfig", None)
    key = getattr(SystemConfigKey, "BestVersionFilterRuleGroups", "BestVersionFilterRuleGroups")
    fallback_key = getattr(SystemConfigKey, "SubscribeFilterRuleGroups", "SubscribeFilterRuleGroups")
    value = None
    if cfg is not None and hasattr(cfg, "get"):
        value = cfg.get(key) or cfg.get(fallback_key)
    else:
        for loader in ("app.application.configuration", "app.db.oper.systemconfig"):
            try:
                if loader == "app.application.configuration":
                    from app.application.configuration import get_configured_system_config

                    cfg = get_configured_system_config()
                else:
                    from app.db.oper.systemconfig import SystemConfigOper

                    cfg = SystemConfigOper()
                value = cfg.get(key) or cfg.get(fallback_key)
                if value:
                    break
            except Exception:
                continue
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item]
    return []


def _make_torrent_candidate(title: str) -> Any:
    norm_title = normalize_strm_stem_for_rules(title)
    try:
        from app.sdk.media import TorrentInfo

        return TorrentInfo(title=norm_title, seeders=100)
    except Exception:
        return SimpleNamespace(
            title=norm_title,
            description="",
            pri_order=0,
            size=0,
            seeders=100,
            site_name="",
            labels=[],
        )


def _has_applicable_ranking_group(mediainfo: Any, ranking_groups: List[str]) -> bool:
    try:
        from app.application.rules import RuleHelper

        helper = RuleHelper()
        applicable = helper.get_rule_group_by_media(media=mediainfo, group_names=ranking_groups)
        if isinstance(applicable, list):
            return len(applicable) > 0
    except Exception:
        pass
    return True


def _is_non_group_token(token: str) -> bool:
    upper = str(token or "").strip().upper()
    return (
        not upper
        or upper in _NON_GROUP_TOKENS
        or upper.isdigit()
        or bool(_EPISODE_TOKEN_RE.fullmatch(upper))
    )


def _has_explicit_release_group(norm_stem: str) -> bool:
    """Return True when the filename already carries a real release group tag."""
    tail_match = _GROUP_TAIL_COMPOUND_RE.search(norm_stem)
    if tail_match:
        p1, sep, p2 = tail_match.group(1), tail_match.group(2), tail_match.group(3)
        if sep is None:
            if not _is_non_group_token(p1):
                return True
        elif sep == "-":
            if not _is_non_group_token(p1) or not _is_non_group_token(p2):
                return True
        else:
            if not _is_non_group_token(p1):
                return True
    try:
        team = str(getattr(MetaInfo(norm_stem), "resource_team", None) or "").strip()
        if team and not _is_non_group_token(team):
            return True
    except Exception:
        pass
    return False


def score_media_filename(
    subscribe_chain: Any,
    mediainfo: Any,
    filename: str,
    rule_groups: Optional[List[str]] = None,
) -> Optional[int]:
    """Score a filename using MP V3 ranking rule groups; probe only group-less STRMs to pri-1/1."""
    if not subscribe_chain or not hasattr(subscribe_chain, "filter_torrents"):
        return None
    groups = list(rule_groups) if rule_groups is not None else _load_best_version_rule_groups(subscribe_chain)
    ranking_groups = [group for group in groups if "前置" not in str(group)]
    if not ranking_groups or not _has_applicable_ranking_group(mediainfo, ranking_groups):
        return None

    candidate = _make_torrent_candidate(filename)
    kept = subscribe_chain.filter_torrents(ranking_groups, [candidate], mediainfo=mediainfo)
    if kept:
        prio = getattr(kept[0], "pri_order", None)
        return int(prio) if isinstance(prio, int) and prio > 0 else None

    norm_stem = normalize_strm_stem_for_rules(filename)
    # Never strip a real rejected release group and substitute an official group.
    if _has_explicit_release_group(norm_stem):
        return 1
    base_stem = norm_stem.strip()
    is_anime = 16 in (getattr(mediainfo, "genre_ids", None) or [])
    _KNOWN_SOURCE_RE = re.compile(
        r"(?<![A-Za-z0-9])(?:WEB|HDTV|BLU-?RAY|BDRIP|BRRIP|REMUX|DVD(?:RIP)?|HDRIP|CAM|TS|TC|SCR|MINIBD)(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    _HD_RES_RE = re.compile(r"(?<![A-Za-z0-9])(?:2160p|1080[pi]|4k)(?![A-Za-z0-9])", re.IGNORECASE)
    if "WEB" in norm_stem.upper():
        probe_titles = (f"{base_stem}-ADWeb", f"{base_stem}-HHWEB")
    elif is_anime:
        probe_titles = (f"{base_stem}-VCB-Studio", f"{base_stem}-ADWeb", f"{base_stem}-HHWEB")
    elif _BLURAY_RE.search(norm_stem) or _REMUX_RE.search(norm_stem):
        probe_titles = (f"{base_stem}-CHDBits", f"{base_stem}-HHWEB")
    elif _HD_RES_RE.search(norm_stem) and not _KNOWN_SOURCE_RE.search(norm_stem):
        probe_titles = (f"{base_stem}-ADWeb", f"{base_stem}-CHDBits", f"{base_stem}.WEB-DL-HHWEB")
    else:
        probe_titles = (f"{base_stem}-ADWeb", f"{base_stem}-CHDBits")
    best_probe_prio = 0
    for probe_title in probe_titles:
        probe_candidate = _make_torrent_candidate(probe_title)
        kept_probe = subscribe_chain.filter_torrents(ranking_groups, [probe_candidate], mediainfo=mediainfo)
        if kept_probe:
            prio = getattr(kept_probe[0], "pri_order", None)
            if isinstance(prio, int) and prio > best_probe_prio:
                best_probe_prio = prio
    if best_probe_prio > 1:
        return best_probe_prio - 1
    return 1


def infer_library_baseline(
    subscribe_chain: Any,
    mediainfo: Any,
    *,
    season: Optional[int] = None,
    total_episode: Optional[int] = None,
    strm_roots: Iterable[Path] = (),
    rule_groups: Optional[List[str]] = None,
    work_index: Optional[Dict[Tuple[MediaSource, str], List[Path]]] = None,
) -> Optional[Dict[str, Any]]:
    """Inspect local STRM files for this media and compute MP priority baseline."""
    source, media_id = resolve_media_identity(media=mediainfo)
    roots = tuple(strm_roots) if strm_roots else parse_strm_roots()
    if work_index is None and not roots:
        return None
    if not source or not media_id:
        return None
    mtype = getattr(mediainfo, "type", None)
    if mtype not in (MediaType.MOVIE, MediaType.TV):
        return None
    work_dirs = locate_library_work_dirs(roots, source, media_id, work_index=work_index, mtype=mtype)
    if not work_dirs:
        return None
    groups = list(rule_groups) if rule_groups is not None else _load_best_version_rule_groups(subscribe_chain)
    ranking_groups = [group for group in groups if "前置" not in str(group)]
    if not ranking_groups or not _has_applicable_ranking_group(mediainfo, ranking_groups):
        return None

    episode_files: Dict[int, List[Path]] = {}
    matched_pools: List[str] = []
    for work_dir in work_dirs:
        found = _collect_strm_files(work_dir, mtype, season)
        if found:
            matched_pools.append("updating" if _is_updating_pool_path(work_dir) else "main")
            for ep, paths in found.items():
                episode_files.setdefault(ep, []).extend(paths)
    if not episode_files:
        return None

    if mtype == MediaType.MOVIE:
        scores = [
            score_media_filename(subscribe_chain, mediainfo, path.name, rule_groups=groups)
            for path in episode_files.get(0, ())
        ]
        valid = [score for score in scores if score is not None]
        if not valid:
            return None
        best_score = max(valid)
        return {
            "in_library": True,
            "complete": True,
            "current_priority": best_score,
            "episode_priority": None,
            "note": None,
            "lack_episode": 0,
            "best_score": best_score,
            "pool_dirs": matched_pools,
        }

    total = int(total_episode or 0)
    if total <= 0:
        seasons_map = getattr(mediainfo, "seasons", None) or {}
        if season in seasons_map and seasons_map[season]:
            total = len(seasons_map[season])
        else:
            for item in getattr(mediainfo, "season_info", None) or []:
                if item.get("season_number") == season and item.get("episode_count"):
                    total = int(item["episode_count"])
                    break
    if total <= 0:
        return None

    ep_priority: Dict[str, int] = {}
    note: List[int] = []
    for ep in range(1, total + 1):
        paths = episode_files.get(ep) or []
        if not paths:
            ep_priority[str(ep)] = 0
            continue
        scores = [score_media_filename(subscribe_chain, mediainfo, path.name, rule_groups=groups) for path in paths]
        valid = [score for score in scores if score is not None]
        ep_score = max(valid) if valid else 0
        ep_priority[str(ep)] = ep_score
        if ep_score > 0:
            note.append(ep)
    if not note:
        return None
    lack = sum(1 for val in ep_priority.values() if not val)
    return {
        "in_library": True,
        "complete": lack == 0,
        "current_priority": min(ep_priority.values()) if lack == 0 else 0,
        "episode_priority": ep_priority,
        "note": note,
        "lack_episode": lack,
        "best_score": max(ep_priority.values()),
        "pool_dirs": matched_pools,
    }


def _load_directory_helper():
    for module_name in ("app.application.directory", "app.helper.directory"):
        try:
            mod = __import__(module_name, fromlist=["DirectoryHelper"])
            return mod.DirectoryHelper()
        except Exception:
            continue
    return None


def _discover_pool_paths_from_host(mediainfo: Any) -> Tuple[Optional[str], Optional[str]]:
    """Discover distinct main/complete vs updating download paths from MP V3 Directories."""
    helper = _load_directory_helper()
    if helper is None:
        return None, None
    try:
        dirs = helper.get_dirs() or []
    except Exception:
        return None, None
    if not dirs:
        return None, None
    is_anime = 16 in (getattr(mediainfo, "genre_ids", None) or [])
    main_path = None
    updating_path = None
    for item in dirs:
        if getattr(item, "transfer_type", None) != "link":
            continue
        download_path = str(getattr(item, "download_path", "") or "").strip()
        if not download_path:
            continue
        media_type = str(getattr(item, "media_type", "") or "")
        if media_type not in ("", MediaType.TV.value):
            continue
        if hasattr(helper, "matches_media") and not helper.matches_media(item, mediainfo):
            continue
        name = str(getattr(item, "name", "") or "")
        library_path = str(getattr(item, "library_path", "") or "").lower()
        media_category = str(getattr(item, "media_category", "") or "")
        dir_is_anime = "动漫" in (name + media_category) or "anime" in library_path
        if dir_is_anime and not is_anime:
            continue
        if "updatingshows" in library_path or "追更" in name or "updating" in download_path.lower():
            if updating_path is None or (is_anime and dir_is_anime):
                updating_path = download_path
        elif "入库" in name or "complete" in download_path.lower() or "main" in download_path.lower():
            if main_path is None or (is_anime and dir_is_anime):
                main_path = download_path
    return main_path, updating_path


def resolve_optimal_save_path(
    base_save_path: Optional[str],
    mediainfo: Any,
    media_chain: Any,
    *,
    season: Optional[int],
    today: Any,
    strm_roots: Iterable[Path] = (),
    main_tv_path: Optional[str] = None,
    updating_tv_path: Optional[str] = None,
    work_index: Optional[Dict[Tuple[MediaSource, str], List[Path]]] = None,
    allow_host_discovery: bool = True,
) -> Optional[str]:
    """Route finished/main-pool seasons to main pool and airing new seasons to updating pool."""
    if not mediainfo or getattr(mediainfo, "type", None) != MediaType.TV or season is None:
        return base_save_path
    host_main, host_updating = _discover_pool_paths_from_host(mediainfo) if allow_host_discovery else (None, None)
    main_path = (main_tv_path or "").strip() or host_main
    updating_path = (updating_tv_path or "").strip() or host_updating
    if not main_path or not updating_path or main_path == updating_path:
        return base_save_path
    helper = _load_directory_helper() if allow_host_discovery else None
    if helper is not None and hasattr(helper, "get_download_dir_by_save_path"):
        try:
            if helper.get_dirs():
                if (
                    helper.get_download_dir_by_save_path(mediainfo, main_path) is None
                    or helper.get_download_dir_by_save_path(mediainfo, updating_path) is None
                ):
                    return base_save_path
        except Exception:
            pass
    # Only intervene when the subscription target matches one of the managed pools, or base is empty.
    norm_base = (base_save_path or "").strip().rstrip("/")
    if norm_base and norm_base not in (main_path.rstrip("/"), updating_path.rstrip("/")):
        return base_save_path

    roots = tuple(strm_roots)
    source, media_id = resolve_media_identity(media=mediainfo)
    season_in_main = False
    season_in_updating = False
    if (roots or work_index is not None) and source and media_id:
        for work_dir in locate_library_work_dirs(roots, source, media_id, work_index=work_index, mtype=MediaType.TV):
            if _collect_strm_files(work_dir, MediaType.TV, season):
                if _is_updating_pool_path(work_dir):
                    season_in_updating = True
                else:
                    season_in_main = True
    if season_in_main and not season_in_updating:
        return main_path
    if season_in_updating and not season_in_main:
        return updating_path
    total = None
    seasons_map = getattr(mediainfo, "seasons", None) or {}
    if season in seasons_map and seasons_map[season]:
        total = len(seasons_map[season])
    else:
        for item in getattr(mediainfo, "season_info", None) or []:
            if item.get("season_number") == season and item.get("episode_count"):
                total = int(item["episode_count"])
                break
    pseudo_sub = SimpleNamespace(
        type=MediaType.TV.value,
        media_source=source.value if source else None,
        media_id=str(media_id) if media_id else None,
        season=season,
        total_episode=total,
    )
    if release_finished(pseudo_sub, mediainfo, media_chain, today):
        return main_path
    return updating_path


def _clone_subscribe_snapshot(subscribe: Any, **updates: Any) -> Any:
    if is_dataclass(subscribe):
        return replace(subscribe, **updates)
    if hasattr(subscribe, "model_copy"):
        return subscribe.model_copy(update=updates)
    base = {
        "id": getattr(subscribe, "id", None),
        "type": getattr(subscribe, "type", MediaType.TV.value),
        "best_version": getattr(subscribe, "best_version", 1),
        "best_version_full": getattr(subscribe, "best_version_full", 0),
        "current_priority": getattr(subscribe, "current_priority", 0),
        "episode_priority": getattr(subscribe, "episode_priority", None),
        "note": getattr(subscribe, "note", None),
        "start_episode": getattr(subscribe, "start_episode", 1),
        "total_episode": getattr(subscribe, "total_episode", None),
        "lack_episode": getattr(subscribe, "lack_episode", None),
    }
    base.update(updates)
    return SimpleNamespace(**base)


def backfill_subscription_baseline(
    subscribe_chain: Any,
    subscribe: Any,
    baseline: Optional[Dict[str, Any]],
    fallback_owner: str = "DoubanRankPlusOptimized",
    *,
    missing: Optional[Set[int]] = None,
    require_library_verified: bool = True,
) -> bool:
    """Monotonically raise active wash priorities from verified library STRM scores."""
    if not baseline or not subscribe or not getattr(subscribe, "best_version", False):
        return False
    is_movie = getattr(subscribe, "type", None) == MediaType.MOVIE.value
    payload: Dict[str, Any] = {}
    if is_movie:
        existing_prio = int(getattr(subscribe, "current_priority", None) or 0)
        new_prio = int(baseline.get("current_priority") or 0)
        if require_library_verified and missing != set():
            return False
        if not require_library_verified and missing not in (None, set()):
            return False
        if new_prio <= existing_prio:
            return False
        payload = {"current_priority": new_prio}
    elif not getattr(subscribe, "best_version_full", False):
        target_eps = list(get_best_version_target_episodes(subscribe))
        if not target_eps:
            return False
        old_ep_map = get_episode_priority(subscribe)
        new_ep_map = baseline.get("episode_priority") or {}
        merged: Dict[str, int] = {}
        prio_raised = False
        for ep in target_eps:
            key = str(ep)
            old_val = int(old_ep_map.get(key) or 0)
            cand_val = int(new_ep_map.get(key) or 0)
            if require_library_verified and (missing is None or ep in missing):
                cand_val = 0
            elif not require_library_verified and missing is not None and ep in missing:
                cand_val = 0
            best_val = max(old_val, cand_val)
            merged[key] = best_val
            if best_val > old_val:
                prio_raised = True
        existing_note = [int(item) for item in (getattr(subscribe, "note", None) or ()) if str(item).isdigit()]
        merged_note = sorted(set(existing_note) | {int(ep) for ep, val in merged.items() if val > 0})
        updated_sub = _clone_subscribe_snapshot(subscribe, episode_priority=merged, note=merged_note)
        progress = prepare_subscribe_progress_fields(updated_sub)
        progress_drift = (
            getattr(subscribe, "lack_episode", None) != progress.get("lack_episode")
            or getattr(subscribe, "current_priority", None) != progress.get("current_priority")
            or merged_note != sorted(existing_note)
        )
        if not prio_raised and not progress_drift:
            return False
        payload = {
            "episode_priority": merged,
            "note": merged_note,
            **progress,
        }
    else:
        return False

    if subscribe_chain.subscription_repository.get(subscribe.id) != subscribe:
        return False
    with subscribe_chain.sync_subscription_mutation_scope() as command:
        result = command.update(
            subscribe.id,
            payload,
            mutation_actor(subscribe, fallback_owner),
            existing=subscribe,
            scene="豆瓣订阅库内基线回填",
        )
    if result:
        logger.info(f"豆瓣订阅 {subscribe.id} 已依据媒体库现有质量回填洗版基线: {payload.get('current_priority')}")
        return True
    return False


def extract_release_group(title: Optional[str]) -> Optional[str]:
    """Extract normalized release group from torrent title."""
    if not title:
        return None
    text = str(title).strip()
    meta = MetaInfo(text)
    team = str(getattr(meta, "resource_team", None) or "").strip()
    if team:
        normalized = team.upper()
        if normalized not in _NON_GROUP_TOKENS:
            return normalized
    stem = re.sub(r"\.(mkv|mp4|ts|avi|strm)$", "", text, flags=re.IGNORECASE).strip()
    tail = _GROUP_TRAILING_RE.search(stem)
    if tail:
        candidate = tail.group(1).upper()
        if candidate not in _NON_GROUP_TOKENS and not candidate.isdigit():
            return candidate
    head = _GROUP_LEADING_BRACKET_RE.match(stem)
    if head:
        candidate = head.group(1).strip().upper()
        if candidate not in _NON_GROUP_TOKENS and not candidate.isdigit():
            return candidate
    return None


def preferred_season_group(
    media_source: Optional[str],
    media_id: Optional[str],
    season: Optional[int],
) -> Optional[str]:
    """Determine dominant release group already downloaded for a TV season."""
    if not media_source or not media_id or season is None:
        return None
    season_pattern = re.compile(rf"(?<![0-9])S0*{int(season)}(?![0-9])", re.IGNORECASE)
    counts: Counter[str] = Counter()
    latest_rank: Dict[str, int] = {}
    try:
        page = list_download_history(
            {
                "media_source": str(media_source),
                "media_id": str(media_id),
                "media_types": (MediaType.TV,),
            },
            {"page": 1, "count": 100},
        )
    except Exception:
        return None
    for index, row in enumerate(getattr(page, "items", None) or ()):
        seasons_str = str(getattr(row, "seasons", "") or "")
        if not seasons_str or not season_pattern.search(seasons_str):
            continue
        title = getattr(row, "torrent_name", None) or getattr(row, "title", None)
        group = extract_release_group(title)
        if not group:
            continue
        counts[group] += 1
        if group not in latest_rank:
            latest_rank[group] = -index
    if not counts:
        return None
    return max(counts, key=lambda g: (counts[g], latest_rank.get(g, 0)))


def _context_episodes(ctx: Any) -> Tuple[Any, ...]:
    meta = getattr(ctx, "meta_info", None)
    episodes = getattr(meta, "episode_list", None) or ()
    if episodes:
        return tuple(sorted(int(ep) for ep in episodes))
    begin = getattr(meta, "begin_episode", None)
    end = getattr(meta, "end_episode", None) or begin
    if begin is not None and end is not None:
        return tuple(range(int(begin), int(end) + 1))
    return (None,)


def apply_same_group_affinity(contexts: List[Any], preferred_group: Optional[str]) -> Optional[List[Any]]:
    """Filter non-preferred contexts only when a single healthy preferred candidate covers all episodes at >= pri_order."""
    if not preferred_group or len(contexts) <= 1:
        return None
    preferred_norm = preferred_group.strip().upper()
    target_identity: Optional[Tuple[Any, Any]] = None
    target_season: Optional[int] = None
    entries: List[Tuple[Any, int, Tuple[Any, ...], Optional[str]]] = []
    healthy_preferred: List[Tuple[int, Set[Any]]] = []
    for ctx in contexts:
        media = getattr(ctx, "media_info", None)
        meta = getattr(ctx, "meta_info", None)
        if not media or not meta or getattr(media, "type", None) != MediaType.TV:
            return None
        identity = resolve_media_identity(media=media)
        if not all(identity):
            return None
        ctx_season = getattr(meta, "begin_season", None)
        ctx_end_season = getattr(meta, "end_season", None)
        if ctx_season is None or ctx_end_season not in (None, ctx_season):
            return None
        if target_identity is None:
            target_identity = identity
            target_season = ctx_season
        elif identity != target_identity or ctx_season != target_season:
            return None

        torrent = getattr(ctx, "torrent_info", None)
        title = getattr(torrent, "title", None)
        prio = int(getattr(torrent, "pri_order", None) or 0)
        seeders = getattr(torrent, "seeders", None)
        eps = _context_episodes(ctx)
        group = extract_release_group(title)
        entries.append((ctx, prio, eps, group))
        is_healthy = seeders is None or int(seeders) > 0
        if group == preferred_norm and is_healthy:
            healthy_preferred.append((prio, set(eps)))
    if not healthy_preferred:
        return None

    filtered: List[Any] = []
    for ctx, prio, eps, group in entries:
        if group == preferred_norm:
            filtered.append(ctx)
            continue
        ep_set = set(eps)
        covered_by_single_preferred = any(
            pref_prio >= prio and ep_set.issubset(pref_eps)
            for pref_prio, pref_eps in healthy_preferred
        )
        if not covered_by_single_preferred:
            filtered.append(ctx)

    if filtered and len(filtered) < len(contexts):
        return filtered
    return None


_EDITION_YEAR_RE = re.compile(r"(?<!\d)(19[5-9]\d|20[0-3]\d)(?![A-Za-z0-9])")
_SUBTITLE_YEAR_RANGE_RE = re.compile(r"(?<!\d)(?:18|19|20)\d{2}\s*[-~～—–]\s*(?:19|20)\d{2}(?!\d)")
_SUBTITLE_NON_EDITION_YEAR_CUE_RE = re.compile(
    r"(?:修复|重映|重制|复刻|重发|蓝光|4K|UHD|纪念|典藏|收藏|奥斯卡|戛纳|威尼斯|柏林|金像|金马|金球|获奖|入围|百强|TOP|致敬|周年)",
    re.IGNORECASE,
)
_SUBTITLE_SYNOPSIS_CUT_RE = re.compile(
    r"(?:简介|剧情|故事|导演|主演|编剧|类型|类别|原著|改编|又名\s*[:：])"
)
_TITLE_NORM_RE = re.compile(r"[\W_]+")
_TITLE_STRONG_SPLIT_RE = re.compile(r"[/\\【】\[\]|｜]+")
_TITLE_LEADING_TAG_RE = re.compile(
    r"^(?:美剧|韩剧|日剧|国产剧|港台剧|泰剧|英剧|陆剧|台剧|动漫|动画|番剧|综艺|纪录片|剧集|电视剧)\s*[:：]\s*"
)
_TITLE_TRAILING_SCOPE_RE = re.compile(
    r"(?:\s*(?:第[0-9一二三四五六七八九十百]+[季集话話]|全\s*\d+\s*[集话話]|S\d{1,3}(?:E\d{1,4})?).*)$",
    re.IGNORECASE,
)
_INLINE_TITLE_BRACKET_RE = re.compile(r"[\[【]([^\[\]【】]{2,200})[\]】]\s*$")
_MIN_VALID_PUBDATE = datetime.date(2000, 1, 1)
_PREMIERE_GRACE_DAYS = 21
_PREMIERE_EXACT_YEAR_GRACE_DAYS = 120
_SEASON_YEAR_GRACE_DAYS = 45
_MOVIE_RELEASE_GRACE_DAYS = 180
_MOVIE_EXACT_YEAR_GRACE_DAYS = 365
_REMAKE_PROBE_CACHE_TTL = 900.0
_REMAKE_PROBE_CACHE_MAX = 256


def _norm_title(value: Any) -> str:
    return _TITLE_NORM_RE.sub("", str(value or "")).upper()


def _parse_date_only(value: Any) -> Optional[datetime.date]:
    if value is None:
        return None
    parsed: Optional[datetime.date] = None
    if isinstance(value, datetime.datetime):
        parsed = value.date()
    elif isinstance(value, datetime.date):
        parsed = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", raw)
        if m:
            try:
                parsed = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                return None
        if parsed is None:
            try:
                iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
                parsed = datetime.datetime.fromisoformat(iso).date()
            except ValueError:
                pass
        if parsed is None:
            try:
                parsed = parsedate_to_datetime(raw).date()
            except (TypeError, ValueError, IndexError):
                return None
    # Ignore Epoch-0 (1970-01-01) and placeholder timestamps emitted by broken indexers.
    if parsed is None or parsed < _MIN_VALID_PUBDATE:
        return None
    return parsed


def _collect_media_valid_years(media: Any) -> Set[int]:
    years: Set[int] = set()
    raw_candidates: List[Any] = [
        getattr(media, "year", None),
        getattr(media, "first_air_date", None),
        getattr(media, "release_date", None),
        getattr(media, "last_air_date", None),
    ]
    season_years = getattr(media, "season_years", None)
    if isinstance(season_years, dict):
        raw_candidates.extend(season_years.values())
    for raw in raw_candidates:
        text = str(raw or "").strip()[:4]
        if len(text) == 4 and text.isdigit():
            y = int(text)
            if 1900 <= y <= 2099:
                years.add(y)
    return years


def _build_valid_year_window(valid_years: Set[int]) -> Set[int]:
    return {y + delta for y in valid_years for delta in (-1, 0, 1)}


def _effective_subtitle_text(torrent: Any) -> str:
    """Return torrent description, supplemented by trailing inline [subtitle] from torrent.title when present."""
    desc = str(getattr(torrent, "description", None) or "").strip()
    title = str(getattr(torrent, "title", None) or "").strip()
    if desc:
        return desc
    m = _INLINE_TITLE_BRACKET_RE.search(title)
    return m.group(1).strip() if m else ""


def _extract_subtitle_edition_years(description: str, primary_titles_raw: Iterable[Any]) -> List[int]:
    """Extract explicit edition/release years from subtitle headers and year slots, ignoring synopsis, bitrates, restoration/award/memorial years, and title years."""
    if not description:
        return []
    title_years: Set[int] = set()
    for title in primary_titles_raw:
        for match in _EDITION_YEAR_RE.finditer(str(title or "")):
            title_years.add(int(match.group(1)))
    parts = re.split(r"[|｜]", str(description))
    found: List[int] = []
    if parts:
        hdr_clean = _SUBTITLE_SYNOPSIS_CUT_RE.split(parts[0], maxsplit=1)[0]
        hdr_clean = _SUBTITLE_YEAR_RANGE_RE.sub(" ", hdr_clean)
        for match in _EDITION_YEAR_RE.finditer(hdr_clean):
            after = hdr_clean[match.end():match.end() + 2]
            if after.startswith("年代"):
                continue
            ctx_slice = hdr_clean[max(0, match.start() - 16):min(len(hdr_clean), match.end() + 16)]
            if _SUBTITLE_NON_EDITION_YEAR_CUE_RE.search(ctx_slice):
                continue
            y = int(match.group(1))
            if y not in title_years:
                found.append(y)
    for idx in range(1, min(4, len(parts))):
        s = parts[idx].strip()
        if re.fullmatch(r"(?:19[5-9]\d|20[0-3]\d)", s):
            prev_seg = parts[idx - 1].strip() if idx - 1 >= 0 else ""
            next_seg = parts[idx + 1].strip() if idx + 1 < len(parts) else ""
            if _SUBTITLE_NON_EDITION_YEAR_CUE_RE.search(prev_seg) or _SUBTITLE_NON_EDITION_YEAR_CUE_RE.search(next_seg):
                continue
            y = int(s)
            if y not in title_years:
                found.append(y)
    return found


def _has_exact_primary_title_evidence(
    primary_titles_raw: Iterable[Any],
    meta: Any,
    torrent: Any,
) -> bool:
    """Return True only when torrent title or subtitle header contains an exact structural segment of target's primary title."""
    prim_norms = {_norm_title(t) for t in primary_titles_raw if _norm_title(t)}
    if not prim_norms:
        return False
    meta_norms = {
        _norm_title(getattr(meta, "cn_name", None)),
        _norm_title(getattr(meta, "en_name", None)),
    } - {""}
    if meta_norms & prim_norms:
        return True
    sources: List[str] = []
    title = str(getattr(torrent, "title", None) or "").strip()
    if title:
        sources.append(title)
    sub_text = _effective_subtitle_text(torrent)
    if sub_text:
        sources.append(re.split(r"[|｜]", sub_text, maxsplit=1)[0])
    for text in sources:
        for chunk in _TITLE_STRONG_SPLIT_RE.split(text):
            cleaned = chunk.strip()
            if not cleaned:
                continue
            variants = {cleaned}
            no_tag = _TITLE_LEADING_TAG_RE.sub("", cleaned).strip()
            if no_tag:
                variants.add(no_tag)
            for v in list(variants):
                no_scope = _TITLE_TRAILING_SCOPE_RE.sub("", v).strip()
                if no_scope:
                    variants.add(no_scope)
                for tok in re.split(r"\s+", v):
                    if tok:
                        variants.add(tok)
                        tok_no_scope = _TITLE_TRAILING_SCOPE_RE.sub("", tok).strip()
                        if tok_no_scope:
                            variants.add(tok_no_scope)
            for v in variants:
                n = _norm_title(v)
                if n and n in prim_norms:
                    return True
    return False


def _match_source_is_imdb(ctx: Any) -> bool:
    ms = getattr(ctx, "match_source", None)
    if ms is None:
        return False
    imdb_enum = getattr(MediaSource, "IMDb", None) or getattr(MediaSource, "IMDB", None)
    if imdb_enum is not None and ms == imdb_enum:
        return True
    val = getattr(ms, "value", ms)
    return str(val or "").strip().lower() in ("imdb", "mediasource.imdb")


def _has_explicit_identity_binding(
    meta: Any,
    target_identity: Tuple[Any, Any],
    *,
    mtype: Optional[MediaType] = None,
) -> bool:
    if not all(target_identity):
        return False
    if mtype is not None:
        meta_type = getattr(meta, "type", None)
        if meta_type not in (None, MediaType.UNKNOWN, mtype):
            return False
    meta_identity = resolve_media_identity(media=meta)
    if all(meta_identity) and meta_identity == target_identity:
        return True
    if target_identity[0] == MediaSource.TMDB:
        tmdbid = getattr(meta, "tmdbid", None)
        if tmdbid is not None and str(tmdbid).strip() == str(target_identity[1]):
            return True
    return False


def _tv_premiere_floor(
    media: Any,
    meta: Any,
    valid_years: Set[int],
    *,
    has_matching_meta_year: bool = False,
) -> Optional[Tuple[datetime.date, str]]:
    """Compute the earliest plausible publication date for a TV candidate (returns None if unknown or Season 0)."""
    begin_season = getattr(meta, "begin_season", None)
    end_season = getattr(meta, "end_season", None)
    if begin_season == 0:
        return None
    premiere_grace = _PREMIERE_EXACT_YEAR_GRACE_DAYS if has_matching_meta_year else _PREMIERE_GRACE_DAYS
    season_grace = _PREMIERE_EXACT_YEAR_GRACE_DAYS if has_matching_meta_year else _SEASON_YEAR_GRACE_DAYS
    floors: List[Tuple[datetime.date, str]] = []
    first_air = _parse_date_only(getattr(media, "first_air_date", None) or getattr(media, "release_date", None))
    if first_air is not None:
        floors.append((first_air - datetime.timedelta(days=premiere_grace), f"首播日 {first_air.isoformat()}"))
    elif valid_years:
        min_y = min(valid_years)
        floors.append((datetime.date(min_y, 1, 1) - datetime.timedelta(days=season_grace), f"首播年 {min_y}"))

    if isinstance(begin_season, int) and begin_season > 1 and end_season in (None, begin_season):
        season_years = getattr(media, "season_years", None)
        if isinstance(season_years, dict):
            raw_sy = season_years.get(begin_season) or season_years.get(str(begin_season))
            sy_text = str(raw_sy or "").strip()[:4]
            if len(sy_text) == 4 and sy_text.isdigit():
                sy = int(sy_text)
                if 1900 <= sy <= 2099:
                    floors.append((
                        datetime.date(sy, 1, 1) - datetime.timedelta(days=season_grace),
                        f"第 {begin_season} 季年份 {sy}",
                    ))
    if not floors:
        return None
    return max(floors, key=lambda item: item[0])


def _movie_release_floor(
    media: Any,
    valid_years: Set[int],
    *,
    has_matching_meta_year: bool = False,
) -> Optional[Tuple[datetime.date, str]]:
    """Compute the earliest plausible publication date for a Movie candidate."""
    grace = _MOVIE_EXACT_YEAR_GRACE_DAYS if has_matching_meta_year else _MOVIE_RELEASE_GRACE_DAYS
    rel_date = _parse_date_only(getattr(media, "release_date", None) or getattr(media, "first_air_date", None))
    if rel_date is not None:
        return (rel_date - datetime.timedelta(days=grace), f"上映日 {rel_date.isoformat()}")
    if valid_years:
        min_y = min(valid_years)
        return (datetime.date(min_y, 1, 1) - datetime.timedelta(days=grace), f"上映年 {min_y}")
    return None


def _probe_media_candidate(
    meta: Any,
    mtype: MediaType,
    target_source: Any,
    recognizer: Callable[..., Any],
    cache: Dict[Any, Any],
    *,
    now_mono: Optional[float] = None,
    ttl_seconds: float = _REMAKE_PROBE_CACHE_TTL,
    max_cache_size: int = _REMAKE_PROBE_CACHE_MAX,
) -> Any:
    """Resolve clean Movie/TV identity via native cached recognize_media (zero subtitle pollution, zero LLM NameRecognize)."""
    cn_name = str(getattr(meta, "cn_name", None) or "").strip()
    en_name = str(getattr(meta, "en_name", None) or "").strip()
    if not cn_name and not en_name:
        return None
    begin_season = getattr(meta, "begin_season", None) if mtype == MediaType.TV else None
    end_season = getattr(meta, "end_season", None) if mtype == MediaType.TV else None
    source_tag = getattr(target_source, "value", str(target_source or ""))
    key = (mtype.value, source_tag, cn_name, en_name, begin_season, end_season)
    if key in cache:
        entry = cache[key]
        if now_mono is not None and isinstance(entry, tuple) and len(entry) == 2:
            exp, cached_val = entry
            if exp > now_mono:
                cache[key] = cache.pop(key)
                return cached_val
            cache.pop(key, None)
        elif now_mono is None:
            cache[key] = cache.pop(key)
            return entry

    probe_title = " ".join(part for part in (cn_name, en_name) if part)
    try:
        probe = MetaInfo(title=probe_title, mtype=mtype)
    except Exception:
        probe = SimpleNamespace()
    probe.cn_name = cn_name or None
    probe.en_name = en_name or None
    probe.year = None
    probe.begin_season = begin_season
    probe.end_season = end_season
    probe.type = mtype
    probe.subtitle = None
    probe.media_source = None
    probe.media_id = None
    probe.tmdbid = None

    candidate = None
    try:
        if target_source == MediaSource.TMDB:
            try:
                candidate = recognizer(meta=probe, mtype=mtype, media_source=MediaSource.TMDB, cache=True)
            except TypeError:
                try:
                    candidate = recognizer(meta=probe, mtype=mtype, cache=True)
                except TypeError:
                    candidate = recognizer(probe)
        else:
            try:
                candidate = recognizer(meta=probe, mtype=mtype, cache=True)
            except TypeError:
                candidate = recognizer(probe)
    except Exception:
        candidate = None

    if now_mono is not None:
        if len(cache) >= max_cache_size and key not in cache:
            oldest = next(iter(cache))
            cache.pop(oldest, None)
        cache[key] = (now_mono + ttl_seconds, candidate)
    else:
        cache[key] = candidate
    return candidate


def _probe_tv_candidate(
    meta: Any,
    recognizer: Callable[..., Any],
    cache: Dict[Any, Any],
    *,
    now_mono: Optional[float] = None,
    ttl_seconds: float = _REMAKE_PROBE_CACHE_TTL,
    max_cache_size: int = _REMAKE_PROBE_CACHE_MAX,
) -> Any:
    """Backward-compatible wrapper for TV candidate probing."""
    return _probe_media_candidate(
        meta,
        MediaType.TV,
        MediaSource.TMDB,
        recognizer,
        cache,
        now_mono=now_mono,
        ttl_seconds=ttl_seconds,
        max_cache_size=max_cache_size,
    )


def filter_mismatched_candidates(
    contexts: List[Any],
    *,
    recognizer: Optional[Callable[..., Any]] = None,
    probe_cache: Optional[Dict[Any, Any]] = None,
    now_mono: Optional[float] = None,
) -> Tuple[List[Any], List[Tuple[Any, str]]]:
    """Filter out old/remake TV & Movie torrents mismatched via broad TMDB aliases, subtitles, or missing-year disambiguation gaps."""
    if not contexts:
        return [], []
    kept: List[Any] = []
    rejected: List[Tuple[Any, str]] = []
    rec_cache = probe_cache if probe_cache is not None else {}

    for ctx in contexts:
        media = getattr(ctx, "media_info", None)
        meta = getattr(ctx, "meta_info", None)
        torrent = getattr(ctx, "torrent_info", None)
        mtype = getattr(media, "type", None) if media else None
        if not media or not meta or not torrent or mtype not in (MediaType.TV, MediaType.MOVIE):
            kept.append(ctx)
            continue

        # Explicit cross-type guard runs BEFORE explicit ID binding so Movie/TV same-numeric TMDB IDs cannot bypass.
        if mtype == MediaType.TV and getattr(meta, "type", None) == MediaType.MOVIE:
            rejected.append((ctx, "种子显式标记为电影，与目标剧集类型冲突"))
            continue

        target_identity = resolve_media_identity(media=media)
        if _match_source_is_imdb(ctx) or _has_explicit_identity_binding(meta, target_identity, mtype=mtype):
            kept.append(ctx)
            continue

        valid_years = _collect_media_valid_years(media)
        if not valid_years:
            kept.append(ctx)
            continue
        min_y = min(valid_years)
        valid_year_window = _build_valid_year_window(valid_years)

        meta_year = str(getattr(meta, "year", None) or "").strip()
        meta_year_int = int(meta_year[:4]) if len(meta_year) >= 4 and meta_year[:4].isdigit() else None
        has_matching_meta_year = meta_year_int is not None and meta_year_int in valid_year_window

        # Layer 1: Physical causality — torrent pubdate cannot be far earlier than target premiere/release date.
        pub_date = _parse_date_only(getattr(torrent, "pubdate", None))
        if pub_date is not None:
            if mtype == MediaType.TV:
                floor_info = _tv_premiere_floor(
                    media, meta, valid_years, has_matching_meta_year=has_matching_meta_year
                )
            else:
                floor_info = _movie_release_floor(
                    media, valid_years, has_matching_meta_year=has_matching_meta_year
                )
            if floor_info is not None and pub_date < floor_info[0]:
                rejected.append((ctx, f"发布时间 {pub_date.isoformat()} 早于目标{floor_info[1]}"))
                continue

        if meta_year:
            kept.append(ctx)
            continue

        primary_titles_raw = (
            getattr(media, "title", None),
            getattr(media, "original_title", None),
        )
        effective_sub = _effective_subtitle_text(torrent)

        # Layer 2: Explicit conflicting edition year inside subtitle header / year slot (e.g. "聊斋1986", "夜王1995").
        # For TV, only reject editions strictly older than target's earliest year (or newer on an Ended S01 show),
        # so returning seasons whose TMDB season_years lags behind premiere are NEVER false-positived.
        # For Movie, a film has a single release year, so both older and newer explicit edition years conflict.
        sub_years = _extract_subtitle_edition_years(effective_sub, primary_titles_raw)
        if sub_years and not any(y in valid_year_window for y in sub_years):
            if mtype == MediaType.MOVIE:
                rejected.append((ctx, f"副标题标注版本年份 {sub_years} 与目标电影年份 {sorted(valid_years)} 冲突"))
                continue
            all_older = all(y < min_y - 1 for y in sub_years)
            begin_season = getattr(meta, "begin_season", None)
            is_ended_s1 = (
                begin_season in (None, 1)
                and str(getattr(media, "status", None) or "").strip().lower() == "ended"
            )
            if all_older or is_ended_s1:
                rejected.append((ctx, f"副标题标注版本年份 {sub_years} 与目标年份 {sorted(valid_years)} 冲突"))
                continue

        # Layer 3: Strict independent disambiguation for year-less candidates matched only via subtitle or broad alias.
        rss_self_recognized = bool(getattr(ctx, "candidate_recognized", False)) and not bool(
            getattr(ctx, "media_info_is_target", True)
        )
        if (
            not rss_self_recognized
            and callable(recognizer)
            and all(target_identity)
            and not (sub_years and any(y in valid_year_window for y in sub_years))
            and not _has_exact_primary_title_evidence(primary_titles_raw, meta, torrent)
        ):
            candidate = _probe_media_candidate(
                meta,
                mtype,
                target_identity[0],
                recognizer,
                rec_cache,
                now_mono=now_mono,
            )
            if candidate is not None and getattr(candidate, "type", None) == mtype:
                cand_identity = resolve_media_identity(media=candidate)
                shared_id = (all(cand_identity) and cand_identity == target_identity) or any(
                    getattr(media, f, None)
                    and getattr(candidate, f, None)
                    and str(getattr(media, f)) == str(getattr(candidate, f))
                    for f in ("tmdb_id", "imdb_id", "tvdb_id", "douban_id", "bangumi_id")
                )
                if not shared_id:
                    same_source = all(cand_identity) and cand_identity[0] == target_identity[0]
                    comparable_ids = any(
                        getattr(media, f, None) and getattr(candidate, f, None)
                        for f in ("tmdb_id", "imdb_id", "tvdb_id", "douban_id", "bangumi_id")
                    )
                    cand_years = _collect_media_valid_years(candidate)
                    cand_title = getattr(candidate, "title", None) or getattr(candidate, "original_title", None) or cand_identity[1]
                    if cand_years:
                        if (same_source or comparable_ids) and not (cand_years & valid_year_window):
                            rejected.append((
                                ctx,
                                f"无年份副标题/别名命中独立识别为《{cand_title}》（{sorted(cand_years)}），与目标年份 {sorted(valid_years)} 冲突",
                            ))
                            continue
                    elif same_source and all(cand_identity):
                        rejected.append((
                            ctx,
                            f"无年份别名命中独立识别为同源异号无年份条目《{cand_title}》（{cand_identity[1]} != {target_identity[1]}）",
                        ))
                        continue

        kept.append(ctx)

    return kept, rejected


filter_mismatched_tv_candidates = filter_mismatched_candidates
