"""Monotonic anti-downgrade quality gate against the local STRM media library."""

from collections import deque
import os
from pathlib import Path, PurePosixPath
import re
import time

from . import subtitle_scope
from .media import work_identity
from .ownership import SUBTITLES

DEFAULT_STRM_ROOTS = ("/vol2/1000/strm/115/media",)
_MAX_EPISODE_SPAN = 200
_RECENT_HANDOFF_WINDOW_SECONDS = 7200
_EQUAL_TIER_TIMESTAMP_TOLERANCE = 5.0

_VIDEO_SUFFIXES = (
    ".strm", ".mkv", ".mp4", ".ts", ".m2ts", ".avi", ".mov", ".wmv",
    ".iso", ".flv", ".webm", ".rmvb", ".mpg", ".mpeg", ".m4v", ".vob",
)
_SKIP_EXTRA_DIRS = {
    "extras", "featurettes", "trailers", "backdrops", "shorts", "other",
    "samples", "sample", "behind the scenes", "deleted scenes", "interviews",
}
_GENERIC_PATH_NAMES = {
    "", ".", "电影", "电视剧", "anime", "movies", "movie", "tvshows", "tvshow", "tv",
    "series", "updatingshows", "tupei", "media", "strm", "115",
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
    "国产剧", "欧美剧", "日韩剧", "日剧", "韩剧", "港台剧", "日漫", "国漫", "日番", "欧美漫", "动画剧集", "综艺",
}
_IDENTITY_TAG_RE = re.compile(
    r"[\{\[]\s*(?P<source>tmdbid|tmdb|doubanid|douban)\s*[:=\-]\s*(?P<id>[1-9]\d*)\s*[\}\]]",
    re.IGNORECASE,
)

BLURAY_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:uhd[\s._-]*)?(?:blu-?ray|bdrip|brrip|bdmv)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
REMUX_RE = re.compile(r"(?<![A-Za-z0-9])remux(?![A-Za-z0-9])", re.IGNORECASE)
UHD_4K_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:2160p|4k|ultra[\s._-]*hd|uhd)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
DYNAMIC_RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:hdr(?:10\+?|[\s._-]*vivid)?|hlg|dovi|dolby[\s._-]*vision|dv|sdr)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_H265_RE = re.compile(r"(?<![A-Za-z0-9])(?:H\.?265|HEVC)(?![A-Za-z0-9])", re.IGNORECASE)
_H264_RE = re.compile(r"(?<![A-Za-z0-9])(?:H\.?264|AVC)(?![A-Za-z0-9])", re.IGNORECASE)
KNOWN_SOURCE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:WEB|HDTV|BLU-?RAY|BDRIP|BRRIP|REMUX|DVD(?:RIP)?|HDRIP|CAM|TS|TC|SCR|MINIBD)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
HD_RES_RE = re.compile(r"(?<![A-Za-z0-9])(?:2160p|1080[pi]|4k)(?![A-Za-z0-9])", re.IGNORECASE)
GROUP_TRAILING_RE = re.compile(r"(?<!WEB)[-@]([A-Za-z0-9][A-Za-z0-9_&+]{1,31})$", re.IGNORECASE)
_GROUP_TAIL_COMPOUND_RE = re.compile(
    r"[-@]([A-Za-z0-9][A-Za-z0-9_&+]{1,31})(?:([-.])([A-Za-z0-9][A-Za-z0-9_&+]{0,31}))?$",
    re.IGNORECASE,
)
_EPISODE_TOKEN_RE = re.compile(r"^(?:S\d{1,3})?E\d{1,4}$", re.IGNORECASE)
NON_GROUP_TOKENS = {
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


def _is_non_group_token(token: str) -> bool:
    upper = str(token or "").strip().upper()
    return (
        not upper
        or upper in NON_GROUP_TOKENS
        or upper.isdigit()
        or bool(_EPISODE_TOKEN_RE.fullmatch(upper))
    )


def has_explicit_release_group(norm_stem: str) -> bool:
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
        from app.sdk.media import MetaInfo

        team = str(getattr(MetaInfo(norm_stem), "resource_team", None) or "").strip()
        if team and not _is_non_group_token(team):
            return True
    except Exception:
        pass
    return False


def normalize_media_stem_for_rules(filename: str) -> str:
    """Normalize .strm/video filenames so MP V3 rules score library & incoming media identically."""
    stem = Path(str(filename or "")).name
    if stem.lower().endswith(".strm"):
        stem = stem[:-5]
    lowered = stem.lower()
    for suffix in _VIDEO_SUFFIXES:
        if suffix != ".strm" and lowered.endswith(suffix):
            stem = stem[:-len(suffix)]
            break
    if BLURAY_RE.search(stem) and not REMUX_RE.search(stem):
        stem = _H265_RE.sub("x265", stem)
        stem = _H264_RE.sub("x264", stem)
    elif REMUX_RE.search(stem) and UHD_4K_RE.search(stem) and not DYNAMIC_RANGE_RE.search(stem):
        stem = REMUX_RE.sub(r"\g<0>.HDR", stem, count=1)
    return stem


def is_tupei_route(config, job) -> bool:
    """Isolate dedicated routes (e.g. Tupei) from main/updating STRM pools."""
    inbox = str(getattr(config, "inbox", "") or "").casefold()
    local_root = str(getattr(config, "local_root", "") or "").casefold()
    route_name = str((job or {}).get("route_name") or "")
    return "tupei" in inbox or "tupei" in local_root or "涂佩" in route_name


def _is_tupei_job_record(job) -> bool:
    routing = (job or {}).get("routing") or {}
    inbox = str(routing.get("inbox") or "").casefold()
    local_root = str(routing.get("local_root") or "").casefold()
    route_name = str((job or {}).get("route_name") or "")
    return "tupei" in inbox or "tupei" in local_root or "涂佩" in route_name


def _configured_strm_roots(config, host) -> tuple[Path, ...]:
    raw = getattr(host, "strm_roots", None)
    if raw is None:
        raw = getattr(config, "strm_roots", None)
    if raw is None:
        raw = DEFAULT_STRM_ROOTS
    elif isinstance(raw, (str, Path)):
        raw = (raw,)
    roots = []
    for item in raw:
        path = Path(str(item))
        if path.is_dir() and path not in roots:
            roots.append(path)
    return tuple(roots)


def _canonical_source(source: str) -> str:
    text = str(source or "").strip().casefold()
    if text in ("tmdb", "tmdbid", "themoviedb"):
        return "themoviedb"
    if text in ("douban", "doubanid"):
        return "douban"
    return text


def _extract_identity_tags(text: str) -> list[tuple[str, str]]:
    tags = []
    for match in _IDENTITY_TAG_RE.finditer(str(text or "")):
        src = _canonical_source(match.group("source"))
        ident = str(match.group("id") or "").strip()
        if src and ident:
            tags.append((src, ident))
    return tags


def _relative_parent_parts(work_dir: Path, roots=()) -> tuple[str, ...]:
    for root in roots:
        try:
            rel = work_dir.relative_to(root)
            return rel.parts[:-1]
        except ValueError:
            continue
    return work_dir.parts[:-1]


def _classify_work_dir_media_type(work_dir: Path, roots=()) -> str | None:
    """Classify a `{tmdb-...}` work directory as '电影' or '电视剧' to prevent TMDB ID collisions."""
    for part in reversed(_relative_parent_parts(work_dir, roots)):
        low = part.strip().casefold()
        if low in _MOVIE_DIR_TOKENS:
            return "电影"
        if low in _TV_DIR_TOKENS:
            return "电视剧"
    try:
        strm_count = 0
        with os.scandir(work_dir) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if _SEASON_DIR_RE.fullmatch(entry.name.strip()):
                        return "电视剧"
                elif entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".strm"):
                    stem = Path(entry.name).stem
                    if _SEASON_EP_BLOCK_RE.search(stem) or _FLAT_EP_HINT_RE.search(stem):
                        return "电视剧"
                    try:
                        from app.schemas.types import MediaType
                        from app.sdk.media import MetaInfo

                        if getattr(MetaInfo(stem, mtype=MediaType.TV), "begin_episode", None) is not None:
                            return "电视剧"
                    except Exception:
                        pass
                    if not _SKIP_SAMPLE_RE.search(stem):
                        strm_count += 1
        if strm_count == 1:
            return "电影"
    except OSError:
        pass
    return None


def _matches_work_dir_media_type(work_dir: Path, mtype: str | None, roots=()) -> bool:
    if not mtype:
        return True
    detected = _classify_work_dir_media_type(work_dir, roots=roots)
    return detected is None or detected == mtype


def locate_scoped_work_dirs(roots, media_source: str, media_id: str, *, tupei: bool, mtype: str | None = None) -> list[Path]:
    """Locate matching `{tmdb-...}` work directories inside the route's isolated STRM pools."""
    key = (_canonical_source(media_source), str(media_id or "").strip())
    if not all(key):
        return []
    matched = []
    seen = set()
    for root in roots:
        if not root.exists() or not root.is_dir():
            continue
        if tupei:
            if any(part.casefold() == "tupei" for part in root.parts):
                scan_roots = (root,)
            else:
                sub = root / "tupei"
                scan_roots = (sub,) if sub.is_dir() else ()
        else:
            if any(part.casefold() == "tupei" for part in root.parts):
                continue
            scan_roots = (root,)
        for scan_root in scan_roots:
            queue = deque([(scan_root, 0)])
            while queue:
                current, depth = queue.popleft()
                try:
                    with os.scandir(current) as entries:
                        subdirs = sorted(
                            (Path(e.path) for e in entries if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")),
                            key=lambda p: p.name,
                        )
                except OSError:
                    continue
                for subdir in subdirs:
                    low = subdir.name.casefold()
                    if low.startswith("dedup_backup"):
                        continue
                    if not tupei and low == "tupei":
                        continue
                    tags = _extract_identity_tags(subdir.name)
                    if tags:
                        if key in tags and subdir not in seen and _matches_work_dir_media_type(subdir, mtype, roots=(scan_root, root)):
                            seen.add(subdir)
                            matched.append(subdir)
                        continue
                    if depth < 4:
                        queue.append((subdir, depth + 1))
    return matched


def strm_target_alive(strm_path: Path) -> bool:
    """Verify the .strm target exists when its CloudNAS/media mount root is mounted locally.

    Conservatively returns True on transient FUSE/mount errors or an unmounted empty
    mountpoint directory so CD2 hiccups never allow downgrade overwrites.
    """
    try:
        text = strm_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    target = ""
    for line in text.splitlines():
        line = line.strip()
        if line:
            target = line
            break
    if not target:
        return False
    norm = target.replace("\\", "/")
    if "://" in norm:
        return True
    if "/media/" in norm:
        mount_media_root = Path(norm.rsplit("/media/", 1)[0] + "/media")
        try:
            if not mount_media_root.is_dir():
                return True
            with os.scandir(mount_media_root) as it:
                if next(it, None) is None:
                    return True
            return Path(target).is_file()
        except OSError:
            return True
    return True


def _is_ignored_path(parts, stem: str) -> bool:
    for part in parts:
        low = part.strip().casefold()
        if low in _SKIP_EXTRA_DIRS or low == "specials" or re.fullmatch(r"season\s*0+", low):
            return True
    return bool(_SKIP_SAMPLE_RE.search(stem))


def _parse_int_tokens(text: str, prefix_char: str) -> list[int]:
    cleaned = str(text or "").strip()
    if not cleaned:
        return []
    values = []
    for part in re.split(r"[,，、\s]+", cleaned):
        if not part:
            continue
        if "-" in part or "~" in part:
            bounds = re.split(r"[-~]", part, maxsplit=1)
            m1 = re.fullmatch(rf"{prefix_char}?(\d+)", bounds[0].strip(), re.IGNORECASE)
            m2 = re.fullmatch(rf"{prefix_char}?(\d+)", bounds[1].strip(), re.IGNORECASE)
            if m1 and m2:
                start, end = int(m1.group(1)), int(m2.group(1))
                if 0 <= start <= end <= start + _MAX_EPISODE_SPAN:
                    values.extend(range(start, end + 1))
            continue
        m = re.fullmatch(rf"{prefix_char}?(\d+)", part, re.IGNORECASE)
        if m:
            values.append(int(m.group(1)))
    return values


def _extract_season_episodes(filename: str) -> tuple[list[tuple[int, int]], bool]:
    """Return ([(season, episode), ...], saw_season_zero)."""
    stem = normalize_media_stem_for_rules(filename)
    matches = list(_SEASON_EP_BLOCK_RE.finditer(stem))
    if not matches:
        return [], False
    pairs = []
    saw_zero = False
    for block in matches:
        season = int(block.group(1))
        if season == 0:
            saw_zero = True
        for ep_match in _EPISODE_PAIR_RE.finditer(block.group(2)):
            first = int(ep_match.group(1))
            end_season = ep_match.group(2)
            explicit_last = ep_match.group(3)
            omitted_last = ep_match.group(4)
            if explicit_last is not None and end_season is not None and int(end_season) != season:
                if season != 0:
                    pairs.append((season, first))
                if int(end_season) == 0:
                    saw_zero = True
                else:
                    pairs.append((int(end_season), int(explicit_last)))
                continue
            if season == 0:
                continue
            if explicit_last is not None:
                last = int(explicit_last)
                span = range(first, last + 1) if first <= last <= first + _MAX_EPISODE_SPAN else (first,)
            elif omitted_last is not None:
                last = int(omitted_last)
                span = range(first, last + 1) if first < last <= first + _MAX_EPISODE_SPAN else (first,)
            else:
                span = (first,)
            for ep in span:
                pairs.append((season, ep))
    return list(dict.fromkeys(pairs)), saw_zero


def _infer_units_and_type(name_candidates: list[str], relative: str, media: dict) -> tuple[str, tuple[tuple[int | None, int], ...]] | None:
    rel_parts = PurePosixPath(str(relative or "").replace("\\", "/")).parts[:-1]
    stem = normalize_media_stem_for_rules(name_candidates[0])
    if _is_ignored_path(rel_parts, stem):
        return None
    for name in name_candidates:
        pairs, saw_zero = _extract_season_episodes(name)
        if saw_zero and not pairs:
            return None
        if pairs:
            return "电视剧", tuple(pairs)
    raw_type = str(media.get("type") or "").strip().casefold()
    seasons = _parse_int_tokens(media.get("seasons", ""), "S")
    episodes = _parse_int_tokens(media.get("episodes", ""), "E")
    if 0 in seasons:
        return None
    if raw_type in ("电视剧", "tv") or any(p.casefold() in ("tvshows", "anime", "电视剧") for p in rel_parts):
        if len(seasons) == 1 and episodes:
            return "电视剧", tuple((seasons[0], ep) for ep in episodes)
        return None
    if raw_type in ("电影", "movie") or any(p.casefold() in ("movies", "电影") for p in rel_parts):
        return "电影", ((None, 0),)
    return None


def _category_from_parts(parts) -> str:
    cleaned = [str(p or "").strip() for p in parts if str(p or "").strip()]
    for index, part in enumerate(cleaned):
        if _IDENTITY_TAG_RE.search(part):
            for prev in reversed(cleaned[:index]):
                if prev.casefold() not in _GENERIC_PATH_NAMES:
                    return prev
            return ""
    for part in reversed(cleaned[:-1] if len(cleaned) > 1 else cleaned):
        if part.casefold() not in _GENERIC_PATH_NAMES:
            return part
    return ""


def _category_from_work_dir(work_dir: Path, roots=()) -> str:
    rel_parents = _relative_parent_parts(work_dir, roots)
    for name in reversed(rel_parents[-2:]):
        cleaned = str(name or "").strip()
        if cleaned and cleaned.casefold() not in _GENERIC_PATH_NAMES and not _IDENTITY_TAG_RE.search(cleaned):
            return cleaned
    return ""


def _media_source_id(item_media: dict, job_media: dict, relative: str) -> tuple[str, str]:
    src, ident = work_identity(item_media)
    if src and ident:
        return src, ident
    tags = _extract_identity_tags(relative)
    if tags:
        return tags[0]
    src, ident = work_identity(job_media)
    if src and ident:
        return src, ident
    return "", ""


def _build_entry_for_cleanup(candidate: dict, config, existing_by_local: dict, *, detail: dict | None = None) -> dict:
    from .domain import file_signature

    local = candidate["local"]
    relative = candidate.get("relative") or config.relative(local)
    prior = existing_by_local.get(local)
    if prior:
        entry = {**prior, "superseded": True}
    else:
        config.relative(local)
        sig = candidate.get("accepted_signature") or candidate.get("inventory_signature") or file_signature(Path(local))
        entry = {
            "local": local,
            "relative": relative,
            "size": sig[0],
            "signature": sig,
            "uploaded": False,
            "superseded": True,
        }
        src = candidate.get("source") or candidate.get("cleanup_source")
        if src:
            entry["download_source"] = src
    if detail:
        entry["superseded_detail"] = detail
    return entry


def _resolve_transfer_context(host, history_id, cache: dict) -> dict:
    if not history_id:
        return {}
    if history_id in cache:
        return cache[history_id]
    transfers = getattr(host, "transfers", None)
    getter = getattr(transfers, "get", None)
    ctx = {}
    if callable(getter):
        try:
            row = getter(history_id)
        except Exception:
            row = None
        if row is not None:
            for key in ("type", "category", "media_category_id"):
                val = row.get(key) if isinstance(row, dict) else getattr(row, key, None)
                if val is not None and str(val).strip():
                    ctx[key] = str(val).strip()
    cache[history_id] = ctx
    return ctx


def _collect_work_dir_baselines(work_dir: Path, mtype: str, scorer, default_ctx: dict, roots=()) -> dict[tuple[int | None, int], list[tuple[int, float, str]]]:
    """Return unit -> list of (score, mtime, strm_name) for alive .strm files in work_dir."""
    cat = _category_from_work_dir(work_dir, roots=roots)
    ctx = {**default_ctx}
    if not ctx.get("category") and cat:
        ctx["category"] = cat
    if mtype:
        ctx["type"] = mtype
    units = {}
    try:
        strms = sorted(work_dir.rglob("*.strm"))
    except OSError:
        return units
    for strm in strms:
        try:
            rel_parts = strm.relative_to(work_dir).parts[:-1]
        except ValueError:
            continue
        if _is_ignored_path(rel_parts, strm.stem):
            continue
        if not strm_target_alive(strm):
            continue
        try:
            mtime = float(strm.stat().st_mtime)
        except OSError:
            continue
        if mtype == "电影":
            unit_keys = [(None, 0)]
        else:
            pairs, saw_zero = _extract_season_episodes(strm.name)
            if not pairs and not saw_zero:
                try:
                    from app.schemas.types import MediaType
                    from app.sdk.media import MetaInfo

                    meta = MetaInfo(strm.stem, mtype=MediaType.TV)
                    begin_s = getattr(meta, "begin_season", None)
                    if begin_s == 0:
                        saw_zero = True
                    elif isinstance(begin_s, int) and begin_s > 0:
                        ep_list = list(getattr(meta, "episode_list", None) or ())
                        if ep_list and len(ep_list) <= _MAX_EPISODE_SPAN + 1:
                            pairs = [(begin_s, int(ep)) for ep in ep_list]
                        else:
                            b_ep = getattr(meta, "begin_episode", None)
                            e_ep = getattr(meta, "end_episode", None) or b_ep
                            if b_ep is not None and e_ep is not None and int(b_ep) <= int(e_ep) <= int(b_ep) + _MAX_EPISODE_SPAN:
                                pairs = [(begin_s, ep) for ep in range(int(b_ep), int(e_ep) + 1)]
                except Exception:
                    pass
            if saw_zero and not pairs:
                continue
            if not pairs:
                continue
            unit_keys = pairs
        score = scorer(strm.name, ctx)
        if not isinstance(score, int) or score <= 0:
            continue
        record = (score, mtime, strm.name)
        for uk in unit_keys:
            units.setdefault(uk, []).append(record)
    return units


def _collect_recent_handoff_baselines(store, job, *, tupei: bool, mtype: str, media_source: str, media_id: str, scorer, default_ctx: dict) -> dict[tuple[int | None, int], list[tuple[int, float, str]]]:
    units = {}
    recent_fn = getattr(store, "recent_handed_off", None)
    if not callable(recent_fn):
        return units
    try:
        siblings = recent_fn(time.time() - _RECENT_HANDOFF_WINDOW_SECONDS) or ()
    except Exception:
        return units
    for other in siblings:
        if not isinstance(other, dict) or other.get("id") == job.get("id"):
            continue
        if _is_tupei_job_record(other) != tupei:
            continue
        other_ts = float(other.get("handed_off_at") or other.get("updated") or 0)
        if other_ts <= 0:
            continue
        other_media = other.get("media") or {}
        files_meta = {m.get("file"): m for m in other.get("media_files", []) if isinstance(m, dict) and m.get("file")}
        for entry in other.get("files", []):
            rel = str(entry.get("relative") or entry.get("local") or "")
            if not rel or PurePosixPath(rel).suffix.casefold() in SUBTITLES:
                continue
            item_meta = files_meta.get(rel, {})
            src, ident = _media_source_id(item_meta, other_media, rel)
            if (_canonical_source(src), ident) != (_canonical_source(media_source), str(media_id)):
                continue
            info = _infer_units_and_type([Path(rel).name], rel, {**other_media, **item_meta})
            if not info or info[0] != mtype:
                continue
            ctx = {**default_ctx, **other_media, **item_meta, "type": mtype}
            if not ctx.get("category"):
                inferred_cat = _category_from_parts(PurePosixPath(rel.replace("\\", "/")).parts)
                if inferred_cat:
                    ctx["category"] = inferred_cat
            cand_names = [Path(rel).name]
            dl_src = entry.get("download_source")
            if dl_src and Path(str(dl_src)).name not in cand_names:
                cand_names.append(Path(str(dl_src)).name)
            cand_scores = [s for s in (scorer(name, ctx) for name in cand_names) if isinstance(s, int) and s > 0]
            if not cand_scores:
                continue
            record = (max(cand_scores), other_ts, Path(rel).name)
            for uk in info[1]:
                units.setdefault(uk, []).append(record)
    return units


def evaluate_candidates(job, candidates, config, host, store, *, defer_locals=()) -> dict:
    """Evaluate incoming video candidates against alive STRM library & recent handoffs."""
    scorer = getattr(host, "score_media_candidate", None)
    if not callable(scorer) or not candidates:
        return {"mode": "allow", "details": [], "excluded_locals": set(), "excluded_entries": [], "message": "", "partial_message": ""}
    roots = _configured_strm_roots(config, host)
    tupei = is_tupei_route(config, job)
    recent_available = callable(getattr(store, "recent_handed_off", None))
    if not roots and not recent_available:
        return {"mode": "allow", "details": [], "excluded_locals": set(), "excluded_entries": [], "message": "", "partial_message": ""}

    origin_fn = getattr(host, "download_origin_timestamp", None)
    origin_ts = float(origin_fn(job)) if callable(origin_fn) else float(job.get("created") or time.time())
    existing_by_local = {e["local"]: e for e in job.get("files", []) if e.get("local")}
    job_media = job.get("media") or {}
    transfer_cache = {}
    dir_cache = {}
    recent_cache = {}

    video_items = []
    subtitle_items = []
    for candidate in candidates:
        local = str(candidate.get("local") or "")
        if not local:
            continue
        if Path(local).suffix.casefold() in SUBTITLES:
            subtitle_items.append(candidate)
            continue
        video_items.append(candidate)

    if not video_items:
        return {"mode": "allow", "details": [], "excluded_locals": set(), "excluded_entries": [], "message": "", "partial_message": ""}

    superseded_videos = []
    kept_videos = []
    details = []
    for candidate in video_items:
        local = candidate["local"]
        relative = candidate.get("relative") or config.relative(local)
        source_path = str(candidate.get("source") or "")
        item_media = dict(candidate.get("media") or {})
        t_ctx = _resolve_transfer_context(host, candidate.get("history_id"), transfer_cache)
        merged_media = {**job_media, **t_ctx, **item_media}
        name_candidates = [Path(local).name]
        if source_path and Path(source_path).name not in name_candidates:
            name_candidates.append(Path(source_path).name)
        inferred = _infer_units_and_type(name_candidates, relative, merged_media)
        if not inferred:
            kept_videos.append(candidate)
            continue
        mtype, unit_keys = inferred
        media_source, media_id = _media_source_id(item_media, job_media, relative)
        if not (media_source and media_id):
            kept_videos.append(candidate)
            continue
        if not merged_media.get("category"):
            rel_cat = _category_from_parts(PurePosixPath(relative.replace("\\", "/")).parts)
            if rel_cat:
                merged_media["category"] = rel_cat
        merged_media["type"] = mtype

        work_dirs = locate_scoped_work_dirs(roots, media_source, media_id, tupei=tupei, mtype=mtype) if roots else []
        if not merged_media.get("category") and not merged_media.get("media_category_id"):
            for work_dir in work_dirs:
                work_cat = _category_from_work_dir(work_dir, roots=roots)
                if work_cat:
                    merged_media["category"] = work_cat
                    break
        baseline_map = {}
        for work_dir in work_dirs:
            cache_key = (work_dir, mtype, merged_media.get("category") or "", merged_media.get("media_category_id") or "")
            if cache_key not in dir_cache:
                dir_cache[cache_key] = _collect_work_dir_baselines(work_dir, mtype, scorer, merged_media, roots=roots)
            for uk, rows in dir_cache[cache_key].items():
                baseline_map.setdefault(uk, []).extend(rows)

        recent_key = (
            _canonical_source(media_source),
            str(media_id),
            mtype,
            tupei,
            merged_media.get("category") or "",
            merged_media.get("media_category_id") or "",
        )
        if recent_key not in recent_cache:
            recent_cache[recent_key] = _collect_recent_handoff_baselines(
                store, job, tupei=tupei, mtype=mtype, media_source=media_source,
                media_id=media_id, scorer=scorer, default_ctx=merged_media,
            )
        for uk, rows in recent_cache[recent_key].items():
            baseline_map.setdefault(uk, []).extend(rows)

        if not all(uk in baseline_map and baseline_map[uk] for uk in unit_keys):
            kept_videos.append(candidate)
            continue

        scores = [s for s in (scorer(name, merged_media) for name in name_candidates) if isinstance(s, int) and s > 0]
        if not scores:
            kept_videos.append(candidate)
            continue
        incoming_score = max(scores)

        unit_decisions = []
        all_superseded = True
        for uk in unit_keys:
            best_score, best_ts, best_label = max(baseline_map[uk], key=lambda item: (item[0], item[1]))
            if incoming_score < best_score:
                unit_decisions.append(("lower_priority", best_score, best_ts, best_label, uk))
            elif incoming_score == best_score and origin_ts + _EQUAL_TIER_TIMESTAMP_TOLERANCE < best_ts:
                unit_decisions.append(("stale_equal_priority", best_score, best_ts, best_label, uk))
            else:
                all_superseded = False
                break

        if not all_superseded or not unit_decisions:
            kept_videos.append(candidate)
            continue

        reason, best_score, best_ts, best_label, _ = unit_decisions[0]
        detail = {
            "local": local,
            "relative": relative,
            "media_source": _canonical_source(media_source),
            "media_id": str(media_id),
            "type": mtype,
            "incoming_score": incoming_score,
            "library_score": best_score,
            "origin_ts": origin_ts,
            "library_ts": best_ts,
            "library_file": best_label,
            "reason": reason,
        }
        details.append(detail)
        superseded_videos.append((candidate, detail))

    if not superseded_videos:
        return {"mode": "allow", "details": [], "excluded_locals": set(), "excluded_entries": [], "message": "", "partial_message": ""}

    first_detail = details[0]
    first_name = Path(first_detail["local"]).name
    if first_detail["reason"] == "lower_priority":
        summary_msg = (
            f"媒体库已有更优版本（库内 {first_detail['library_score']} > 本批 {first_detail['incoming_score']}），"
            f"已跳过交付防止降级覆盖：{first_name}"
        )
    else:
        summary_msg = (
            f"媒体库已有较新入库的同规格版本（优先级 {first_detail['library_score']}），"
            f"已跳过旧慢种重复覆盖：{first_name}"
        )

    if not kept_videos:
        excluded_entries = [_build_entry_for_cleanup(c, config, existing_by_local, detail=d) for c, d in superseded_videos]
        excluded_entries.extend(_build_entry_for_cleanup(s, config, existing_by_local) for s in subtitle_items)
        excluded_locals = {e["local"] for e in excluded_entries}
        return {
            "mode": "full",
            "details": details,
            "excluded_locals": excluded_locals,
            "excluded_entries": excluded_entries,
            "message": summary_msg,
            "partial_message": summary_msg,
        }

    defer_set = set(defer_locals)
    # Only keep a video unpruned right now if it already touched cloud; deferred subtitles
    # belonging strictly to pruned videos are excluded too (cloud quarantine runs before sync).
    prunable_videos = [(c, d) for c, d in superseded_videos if c["local"] not in defer_set]
    prunable_details = [d for (c, _), d in zip(superseded_videos, details) if c["local"] not in defer_set]
    if not prunable_videos:
        return {"mode": "allow", "details": [], "excluded_locals": set(), "excluded_entries": [], "message": "", "partial_message": ""}
    deferred_videos = [c for c, _ in superseded_videos if c["local"] in defer_set]
    kept_video_cands = [
        {"local": c["local"], "source": c.get("source") or c["local"], "history_id": c.get("history_id"), "media": c.get("media") or {}}
        for c in (kept_videos + deferred_videos)
    ]
    excluded_entries = [_build_entry_for_cleanup(c, config, existing_by_local, detail=d) for c, d in prunable_videos]
    for sub in subtitle_items:
        sub_cand = {
            "local": sub["local"],
            "source": sub.get("source") or sub["local"],
            "history_id": sub.get("history_id"),
            "media": sub.get("media") or {},
        }
        if not subtitle_scope.matches(sub_cand, kept_video_cands):
            excluded_entries.append(_build_entry_for_cleanup(sub, config, existing_by_local, detail={"reason": "superseded_video_attachment"}))
    excluded_locals = {e["local"] for e in excluded_entries}
    partial_msg = (
        f"已防降级剔除 {len(prunable_videos)} 个低于媒体库或过期乱序剧集（共 {len(excluded_entries)} 个文件），"
        f"继续交付其余 {len(kept_videos) + len(deferred_videos)} 个剧集"
    )
    return {
        "mode": "partial",
        "details": prunable_details,
        "excluded_locals": excluded_locals,
        "excluded_entries": excluded_entries,
        "kept_videos": kept_videos,
        "message": summary_msg,
        "partial_message": partial_msg,
    }
